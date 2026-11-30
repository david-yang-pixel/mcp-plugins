"""Catalog (columns / indexes) lookups shared by the gateway and scripts.

Standard library only: ``scripts/dump_db_schema.py`` imports this module with
``src/`` on ``sys.path`` and no third-party packages installed.

All SQL here is read-only and takes table names as bind parameters (``%s``
placeholders for psycopg); no caller-provided text is ever spliced into SQL.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, NamedTuple, Sequence

# Abbreviations for common PostgreSQL type names (also used by dump_db_schema.py).
TYPE_ABBREV = {
    "character varying": "varchar",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
    "double precision": "double",
}

MAX_SCHEMA_TABLES = 20
_MAX_IDENTIFIER_LENGTH = 63
_SYSTEM_SCHEMAS = ("pg_catalog", "information_schema")

# Columns of the requested tables (unqualified names: every non-system schema).
COLUMNS_SQL = """
SELECT c.table_schema::text, c.table_name::text, c.column_name::text,
       c.data_type::text, c.udt_name::text,
       c.character_maximum_length::text, c.is_nullable::text, c.column_default::text,
       NULLIF(rel.reltuples::bigint, -1) AS approx_rows
FROM information_schema.columns c
JOIN pg_namespace ns ON ns.nspname = c.table_schema
JOIN pg_class rel ON rel.relnamespace = ns.oid AND rel.relname = c.table_name
WHERE c.table_schema NOT IN ('pg_catalog', 'information_schema')
  AND c.table_name = ANY(%s::text[])
ORDER BY c.table_schema, c.table_name, c.ordinal_position
""".strip()

# Indexes of the requested tables.
INDEXES_SQL = """
SELECT schemaname::text, tablename::text, indexname::text, indexdef::text
FROM pg_indexes
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
  AND tablename = ANY(%s::text[])
ORDER BY schemaname, tablename, indexname
""".strip()

# Both queries use the same bounded candidate list. The extra match lets the
# caller distinguish exactly MAX_SCHEMA_TABLES tables from a broader pattern.
_PATTERN_TABLES = f"""
WITH matched AS (
    SELECT table_schema, table_name
    FROM information_schema.tables
    WHERE table_schema NOT IN ('pg_catalog', 'information_schema') AND table_name LIKE %s
    ORDER BY table_name, table_schema
    LIMIT {MAX_SCHEMA_TABLES + 1}
)
"""
PATTERN_COLUMNS_SQL = _PATTERN_TABLES + COLUMNS_SQL.replace(
    "c.table_name = ANY(%s::text[])", "(c.table_schema, c.table_name) IN (SELECT * FROM matched)",
)
PATTERN_INDEXES_SQL = _PATTERN_TABLES + INDEXES_SQL.replace(
    "tablename = ANY(%s::text[])", "(schemaname, tablename) IN (SELECT * FROM matched)",
)

# Every user index of the database (cached for timeout hints).
ALL_INDEXES_SQL = """
SELECT schemaname::text, tablename::text, indexname::text, indexdef::text
FROM pg_indexes
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY schemaname, tablename, indexname
""".strip()


def shorten_type(t: str) -> str:
    return TYPE_ABBREV.get(t, t)


def display_type(data_type: str | None, udt_name: str | None, max_length: str | None = None) -> str:
    """Readable column type from information_schema.columns fields."""
    data_type = data_type or ""
    udt_name = udt_name or ""
    if data_type == "ARRAY":
        base = udt_name[1:] if udt_name.startswith("_") else udt_name
        return f"{shorten_type(base)}[]"
    if data_type == "USER-DEFINED":
        return udt_name or data_type
    text = shorten_type(data_type)
    if max_length and str(max_length).isdigit() and data_type in ("character varying", "character"):
        text = f"{text}({max_length})"
    return text


_NAME_PART = r'(?:"(?:[^"]|"")+"|[^".\s]+)'
_TABLE_REF_RE = re.compile(rf"^({_NAME_PART})(?:\.({_NAME_PART}))?$")


class TableRef(NamedTuple):
    """A requested table. A quoted part must match exactly; an unquoted one may also
    match its lower-cased form (PostgreSQL folds unquoted identifiers)."""

    schema: str | None
    table: str
    quoted: bool
    schema_quoted: bool = False


def _unquote(part: str) -> tuple[str, bool]:
    if part.startswith('"') and part.endswith('"') and len(part) >= 2:
        return part[1:-1].replace('""', '"'), True
    return part, False


def parse_table_refs(value: Any) -> list[TableRef]:
    """Validate the ``tables`` argument: ``"t"``, ``"schema.t"`` or ``'"Quoted"'``.

    Accepts a list of strings or one string (comma-separated allowed). Returns
    ``TableRef(schema, table, quoted, schema_quoted)``; a quoted part must match
    exactly.
    Raises ValueError with a message for the caller.
    """
    if isinstance(value, str):
        items: list[Any] = [v for v in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError("tables 必须是表名字符串数组，例如 [\"workflow_runs\"]")
    refs: list[TableRef] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError("tables 中的每一项都必须是字符串")
        text = item.strip()
        if not text:
            continue
        m = _TABLE_REF_RE.match(text)
        if not m:
            raise ValueError(f"无效的表名: {text[:80]!r}（格式：table 或 schema.table）")
        if m.group(2) is None:
            schema, schema_quoted = None, False
            table, quoted = _unquote(m.group(1))
        else:
            schema, schema_quoted = _unquote(m.group(1))
            table, quoted = _unquote(m.group(2))
        for part in (schema, table):
            if part is not None and len(part) > _MAX_IDENTIFIER_LENGTH:
                raise ValueError(f"表名过长（超过 {_MAX_IDENTIFIER_LENGTH} 字符）: {text[:80]!r}")
        ref = TableRef(schema, table, quoted, schema_quoted)
        if ref not in refs:
            refs.append(ref)
    if not refs:
        raise ValueError("tables 不能为空，请至少提供一个表名")
    if len(refs) > MAX_SCHEMA_TABLES:
        raise ValueError(f"一次最多查询 {MAX_SCHEMA_TABLES} 张表，收到 {len(refs)} 张")
    return refs


def lookup_names(refs: Iterable[TableRef]) -> list[str]:
    """Table names to bind into COLUMNS_SQL / INDEXES_SQL (exact + folded case)."""
    names: list[str] = []
    for ref in refs:
        table = ref.table
        for name in (table,) if ref.quoted else (table, table.lower()):
            if name not in names:
                names.append(name)
    return names


def _name_matches(actual: str, wanted: str, quoted: bool) -> bool:
    return actual == wanted or (not quoted and actual == wanted.lower())


def _matches(ref: TableRef, schema: str, table: str) -> bool:
    if ref.schema is not None and not _name_matches(schema, ref.schema, ref.schema_quoted):
        return False
    return _name_matches(table, ref.table, ref.quoted)


def build_schema_tables(
    refs: Sequence[TableRef],
    column_rows: Sequence[Sequence[Any]],
    index_rows: Sequence[Sequence[Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Group catalog rows per table. Returns (tables, names not found)."""
    tables: dict[tuple[str, str], dict[str, Any]] = {}
    for row in column_rows:
        schema, table, column, data_type, udt_name, max_len, nullable, default, approx = (
            list(row) + [None] * 9
        )[:9]
        entry = tables.setdefault(
            (schema, table), {"schema": schema, "table": table, "columns": [], "indexes": [],
                              "approx_rows": int(approx) if approx is not None else None},
        )
        col: dict[str, Any] = {
            "name": column,
            "type": display_type(data_type, udt_name, max_len),
            "nullable": str(nullable).upper() == "YES",
        }
        if default is not None:
            col["default"] = default
        entry["columns"].append(col)
    for row in index_rows:
        schema, table, index_name, index_def = (list(row) + [None] * 4)[:4]
        entry = tables.setdefault(
            (schema, table), {"schema": schema, "table": table, "columns": [], "indexes": [],
                              "approx_rows": None},
        )
        entry["indexes"].append({"name": index_name, "definition": index_def})

    result: list[dict[str, Any]] = []
    missing: list[str] = []
    for ref in refs:
        matched = [
            entry for (schema, table), entry in tables.items()
            if _matches(ref, str(schema), str(table))
        ]
        exact = [e for e in matched if e["table"] == ref.table]
        matched = exact or matched
        if not matched:
            missing.append(f"{ref.schema}.{ref.table}" if ref.schema else ref.table)
        for entry in sorted(matched, key=lambda e: (e["schema"] != "public", e["schema"])):
            if entry not in result:
                result.append(entry)
    return result, missing


def indexes_for_tables(
    refs: Sequence[tuple[str | None, str]],
    index_rows: Sequence[Sequence[Any]],
) -> list[tuple[str, list[str]]]:
    """``[(label, [indexdef, ...])]`` for tables referenced by a query.

    ``refs`` come from ``sql_text.referenced_tables`` (already case-folded).
    Tables without any match in ``index_rows`` are reported with an empty list.
    """
    out: list[tuple[str, list[str]]] = []
    for schema, table in refs:
        by_table: dict[tuple[str, str], list[str]] = {}
        for row in index_rows:
            r_schema, r_table, _name, index_def = (list(row) + [None] * 4)[:4]
            if r_table != table or (schema is not None and r_schema != schema):
                continue
            by_table.setdefault((str(r_schema), str(r_table)), []).append(str(index_def))
        if not by_table:
            out.append((f"{schema}.{table}" if schema else table, []))
            continue
        for (r_schema, r_table), defs in sorted(by_table.items(), key=lambda kv: kv[0][0] != "public"):
            out.append((f"{r_schema}.{r_table}", defs))
    return out
