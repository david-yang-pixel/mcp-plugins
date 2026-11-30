"""DB gateway core behavior."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db_gateway.postgres import PsqlResult, TeleportAuthExpired


@pytest.fixture(autouse=True)
def _isolate_index_hints():
    """No real catalog connection from unit tests; fresh index cache per test."""
    from db_gateway import core

    core._INDEX_CACHE.clear()
    core._INDEX_CACHE_FAILED_AT.clear()
    core._INDEX_CACHE_LOCKS.clear()
    core._SCHEMA_CACHE.clear()
    with patch(
        "db_gateway.core.run_metadata_query",
        AsyncMock(side_effect=RuntimeError("catalog lookups are not mocked in this test")),
    ):
        yield
    core._INDEX_CACHE.clear()
    core._INDEX_CACHE_FAILED_AT.clear()
    core._INDEX_CACHE_LOCKS.clear()


def _cfg(tmp_path):
    cfg = MagicMock()
    cfg.postgres.host = "localhost"
    cfg.postgres.port = 56061
    cfg.postgres.user = "read"
    cfg.postgres.password = "pw"
    cfg.postgres.db_prod = "langgenius"
    cfg.postgres.db_billing = "billing"
    cfg.postgres.db_plugin = "dify_plugin_daemon"
    cfg.postgres.port_prod = 56061
    cfg.postgres.port_billing = 56062
    cfg.postgres.port_plugin = 56063
    cfg.postgres.query_timeout_seconds = 30
    cfg.postgres.max_rows = 1000
    cfg.postgres.max_concurrent_queries = 3
    cfg.postgres.teleport_retry_attempts = 1
    cfg.postgres.teleport_retry_delay_seconds = 0
    cfg.postgres.singleflight_enabled = True
    cfg.resources.base_dir = str(tmp_path)
    cfg.resources.state_dir = ".state"
    return cfg


@pytest.mark.asyncio
async def test_gateway_query_success(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(
        csv="id,name\n1,alice\n",
        row_count=1,
        elapsed_ms=50,
        truncated=False,
    )
    with patch(
        "db_gateway.core.run_psql",
        AsyncMock(return_value=fake_result),
    ):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path),
            database="prod",
            sql="SELECT id, name FROM tenants LIMIT 1",
        )

    assert result.success is True
    assert result.csv == "id,name\n1,alice\n"
    assert result.row_count == 1


@pytest.mark.asyncio
async def test_gateway_rejects_write_without_psql(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path),
            database="prod",
            sql="DELETE FROM tenants WHERE id=1",
        )

    assert result.success is False
    assert result.code == "SQL_SAFETY_ERROR"
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_teleport_expired_has_explicit_code(tmp_path):
    from db_gateway.core import execute_gateway_query

    with patch(
        "db_gateway.core.run_psql",
        AsyncMock(side_effect=TeleportAuthExpired("conn refused")),
    ):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path),
            database="prod",
            sql="SELECT 1",
        )

    assert result.success is False
    assert result.code == "TELEPORT_EXPIRED"
    assert "conn refused" in (result.error or "")


@pytest.mark.asyncio
async def test_gateway_retries_transient_teleport_error(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(
        csv="ok\n1\n",
        row_count=1,
        elapsed_ms=50,
        truncated=False,
    )
    run = AsyncMock(side_effect=[TeleportAuthExpired("conn refused"), fake_result])
    cfg = _cfg(tmp_path)
    cfg.postgres.teleport_retry_attempts = 1

    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=cfg,
            database="prod",
            sql="SELECT 1 AS ok",
        )

    assert result.success is True
    assert result.csv == "ok\n1\n"
    assert run.await_count == 2


@pytest.mark.asyncio
async def test_gateway_singleflights_identical_concurrent_queries(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(
        csv="ok\n1\n",
        row_count=1,
        elapsed_ms=50,
        truncated=False,
    )
    async def fake_run_psql(**kwargs):
        await asyncio.sleep(0.05)
        return fake_result

    run = AsyncMock(side_effect=fake_run_psql)
    cfg = _cfg(tmp_path)
    cfg.postgres.singleflight_enabled = True

    with patch("db_gateway.core.run_psql", run):
        first, second = await asyncio.gather(
            execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1 AS ok"),
            execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1 AS ok"),
        )

    assert first.success is True
    assert second.success is True
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_gateway_singleflight_waiter_cancel_does_not_cancel_shared_query(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(
        csv="ok\n1\n",
        row_count=1,
        elapsed_ms=50,
        truncated=False,
    )

    async def fake_run_psql(**kwargs):
        await asyncio.sleep(0.05)
        return fake_result

    run = AsyncMock(side_effect=fake_run_psql)
    cfg = _cfg(tmp_path)
    cfg.postgres.singleflight_enabled = True

    with patch("db_gateway.core.run_psql", run):
        first = asyncio.create_task(
            execute_gateway_query(
                cfg=cfg,
                database="prod",
                sql="SELECT 1 AS ok",
            )
        )
        await asyncio.sleep(0.01)
        second = asyncio.create_task(
            execute_gateway_query(
                cfg=cfg,
                database="prod",
                sql="SELECT 1 AS ok",
            )
        )
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        result = await second

    assert result.success is True
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_gateway_limits_database_query_concurrency(tmp_path):
    from db_gateway.core import execute_gateway_query

    active = 0
    max_active = 0
    lock = asyncio.Lock()
    fake_result = PsqlResult(
        csv="ok\n1\n",
        row_count=1,
        elapsed_ms=50,
        truncated=False,
    )

    async def fake_run_psql(**kwargs):
        nonlocal active, max_active
        async with lock:
            active += 1
            max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        async with lock:
            active -= 1
        return fake_result

    cfg = _cfg(tmp_path)
    cfg.postgres.max_concurrent_queries = 2
    cfg.postgres.singleflight_enabled = False

    with patch("db_gateway.core.run_psql", AsyncMock(side_effect=fake_run_psql)):
        results = await asyncio.gather(
            *[
                execute_gateway_query(
                    cfg=cfg,
                    database="prod",
                    sql=f"SELECT {i} AS ok",
                )
                for i in range(5)
            ]
        )

    assert all(result.success for result in results)
    assert max_active <= 2


# ---------------------------------------------------------------------------
# Pagination / total_rows / format / explain / timing
# ---------------------------------------------------------------------------

import json  # noqa: E402

from db_gateway import core as core_module  # noqa: E402


def _page_result(**overrides):
    data = dict(
        csv="id\n11\n12\n",
        row_count=2,
        elapsed_ms=40,
        truncated=True,
        columns=["id"],
        rows=[["11"], ["12"]],
        has_more=True,
        total_rows=23,
        offset_skipped=10,
        timing_ms={"psql_process_ms": 40.0, "query_ms": 2.0, "connect_and_overhead_ms": 37.0},
    )
    data.update(overrides)
    return PsqlResult(**data)


def _audit_entries(tmp_path):
    path = tmp_path / ".state" / "logs" / "db_gateway_audit.log"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_gateway_pagination_returns_total_and_next_offset(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_page_result())
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path),
            database="prod",
            sql="SELECT id FROM tenants ORDER BY id;",
            offset=10,
            limit=2,
            count_total=True,
        )

    kwargs = run.await_args.kwargs
    assert kwargs["offset"] == 10
    assert kwargs["limit"] == 2
    assert kwargs["count_timeout"] == 5.0
    assert kwargs["describe"] is False
    assert kwargs["sql"] == "SELECT id FROM tenants ORDER BY id"
    payload = result.to_json()
    assert payload["success"] is True
    assert payload["total_rows"] == 23
    assert payload["has_more"] is True
    assert payload["truncated"] is True
    assert payload["next_offset"] == 12
    assert payload["offset"] == 10 and payload["limit"] == 2
    assert payload["warnings"] == []
    assert payload["timing_ms"]["queue_wait_ms"] >= 0
    assert payload["timing_ms"]["total_ms"] >= 0
    assert payload["timing_ms"]["query_ms"] == 2.0
    entry = _audit_entries(tmp_path)[-1]
    assert entry["status"] == "OK"
    assert entry["offset"] == 10 and entry["limit"] == 2
    assert entry["total_rows"] == 23
    assert entry["count_total"] is True
    assert "ticket_id" not in entry and "ticket_id_missing" not in entry
    assert "queue_wait_ms" in entry["timing_ms"]


@pytest.mark.asyncio
async def test_gateway_does_not_count_unless_asked(tmp_path):
    """Counting costs an extra round trip (and up to count_timeout_seconds): opt-in only."""
    from db_gateway.core import execute_gateway_query

    page = _page_result(total_rows=None, total_rows_note="结果超过一页，未统计总行数；需要总数时传 count_total=true")
    run = AsyncMock(return_value=page)
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id FROM tenants ORDER BY id", limit=2,
        )

    assert run.await_args.kwargs["count_timeout"] == 0
    assert result.total_rows is None and result.has_more is True
    assert any("count_total=true" in w for w in result.warnings)
    assert "count_total" not in _audit_entries(tmp_path)[-1]


@pytest.mark.asyncio
async def test_count_total_is_ignored_when_the_server_disables_counting(tmp_path):
    from db_gateway.core import execute_gateway_query

    cfg = _cfg(tmp_path)
    cfg.postgres.count_timeout_seconds = 0
    run = AsyncMock(return_value=_page_result(total_rows=None, total_rows_note="结果超过一页，未统计总行数"))
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=cfg, database="prod", sql="SELECT id FROM tenants ORDER BY id", limit=2, count_total=True,
        )

    assert run.await_args.kwargs["count_timeout"] == 0
    assert [w for w in result.warnings if "total_rows" in w or "count_total" in w] == [
        "total_rows 为 null：count_total 未生效，服务端已关闭计数（count_timeout_seconds=0）"
    ]


@pytest.mark.asyncio
async def test_disabled_counting_does_not_warn_when_the_page_is_not_full(tmp_path):
    from db_gateway.core import execute_gateway_query

    cfg = _cfg(tmp_path)
    cfg.postgres.count_timeout_seconds = 0
    page = _page_result(has_more=False, truncated=False, total_rows=12, offset_skipped=0)
    with patch("db_gateway.core.run_psql", AsyncMock(return_value=page)):
        result = await execute_gateway_query(
            cfg=cfg, database="prod", sql="SELECT id FROM tenants ORDER BY id", count_total=True,
        )

    assert result.total_rows == 12 and result.warnings == []


@pytest.mark.asyncio
async def test_count_total_with_explain_is_ignored_with_a_warning(tmp_path):
    from db_gateway.core import execute_gateway_query

    plan = _page_result(has_more=False, truncated=False, total_rows=2, offset_skipped=0)
    run = AsyncMock(return_value=plan)
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1", explain=True, count_total=True,
        )

    assert run.await_args.kwargs["count_timeout"] == 0
    assert any("explain=true" in w and "count_total" in w for w in result.warnings)
    assert _audit_entries(tmp_path)[-1]["count_total"] is True


@pytest.mark.asyncio
async def test_timeout_message_names_the_count_budget_when_counting(tmp_path):
    from db_gateway.core import execute_gateway_query

    with patch("db_gateway.core.run_psql", AsyncMock(side_effect=asyncio.TimeoutError())):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1 FROM missing_hint_table", count_total=True,
        )

    assert result.code == "QUERY_TIMEOUT"
    assert result.error.startswith("查询超时：超过 30s（另加 5s 计数预算）仍未完成，已终止")


@pytest.mark.asyncio
async def test_count_total_must_be_a_boolean(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_page_result())
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1", count_total="maybe",
        )

    assert result.success is False and result.code == "INVALID_ARGUMENT"
    assert "count_total" in result.error
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_warns_when_paging_without_order_by(tmp_path):
    from db_gateway.core import execute_gateway_query

    with patch("db_gateway.core.run_psql", AsyncMock(return_value=_page_result())):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path),
            database="prod",
            sql="SELECT id FROM tenants",
            offset=10,
            limit=2,
        )

    assert any("ORDER BY" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_gateway_last_page_has_no_next_offset_and_no_order_warning(tmp_path):
    from db_gateway.core import execute_gateway_query

    last = _page_result(has_more=False, truncated=False, total_rows=12, offset_skipped=0)
    with patch("db_gateway.core.run_psql", AsyncMock(return_value=last)):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id FROM t",
        )

    assert result.has_more is False
    assert result.next_offset is None
    assert result.total_rows == 12
    assert result.warnings == []


@pytest.mark.asyncio
async def test_gateway_null_total_is_explained(tmp_path):
    from db_gateway.core import execute_gateway_query

    page = _page_result(total_rows=None, total_rows_note="计数超时（超过 5s），总行数未知")
    with patch("db_gateway.core.run_psql", AsyncMock(return_value=page)):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id FROM t ORDER BY id", offset=10, limit=2,
        )

    assert result.total_rows is None
    assert any("total_rows 为 null" in w and "超时" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_gateway_limit_is_clamped_to_max_rows(tmp_path):
    from db_gateway.core import execute_gateway_query

    cfg = _cfg(tmp_path)
    cfg.postgres.max_rows = 100
    run = AsyncMock(return_value=_page_result(has_more=False, truncated=False))
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=cfg, database="prod", sql="SELECT 1", limit="5000",
        )

    assert run.await_args.kwargs["limit"] == 100
    assert result.limit == 100
    assert any("max_rows=100" in w for w in result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"offset": -1}, "offset"),
        ({"offset": "abc"}, "offset"),
        ({"offset": True}, "offset"),
        ({"limit": 0}, "limit"),
        ({"limit": 1.5}, "limit"),
        ({"output_format": "xml"}, "format"),
    ],
)
async def test_gateway_rejects_invalid_arguments(tmp_path, kwargs, fragment):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1", **kwargs,
        )

    assert result.success is False
    assert result.code == "INVALID_ARGUMENT"
    assert fragment in (result.error or "")
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_json_format_returns_columns_types_and_rows(tmp_path):
    from db_gateway.core import execute_gateway_query

    page = _page_result(
        columns=["id", "note"],
        rows=[["1", None], ["2", ""]],
        column_types=["integer", "text"],
        row_count=2,
        has_more=False,
        truncated=False,
        total_rows=2,
        offset_skipped=0,
    )
    run = AsyncMock(return_value=page)
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id, note FROM t", output_format="JSON",
        )

    assert run.await_args.kwargs["describe"] is True
    payload = result.to_json()
    assert payload["format"] == "json"
    assert payload["csv"] == ""
    assert payload["columns"] == ["id", "note"]
    assert payload["column_types"] == ["integer", "text"]
    assert payload["rows"] == [["1", None], ["2", ""]]


@pytest.mark.asyncio
async def test_gateway_json_format_falls_back_to_csv_text(tmp_path):
    from db_gateway.core import execute_gateway_query

    plain = PsqlResult(csv='id,name\n1,"a,b"\n', row_count=1, elapsed_ms=5, truncated=False)
    with patch("db_gateway.core.run_psql", AsyncMock(return_value=plain)):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1",
            output_format="json",
        )

    assert result.columns == ["id", "name"]
    assert result.rows == [["1", "a,b"]]


@pytest.mark.asyncio
async def test_gateway_csv_format_is_default_and_has_no_rows_key(tmp_path):
    from db_gateway.core import execute_gateway_query

    with patch("db_gateway.core.run_psql", AsyncMock(return_value=_page_result())):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id FROM t ORDER BY id",
        )

    payload = result.to_json()
    assert payload["format"] == "csv"
    assert payload["csv"] == "id\n11\n12\n"
    assert "rows" not in payload


@pytest.mark.asyncio
async def test_gateway_accepts_parenthesized_union(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_page_result(has_more=False, truncated=False))
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod",
            sql="(SELECT 1) UNION ALL (SELECT 2)",
        )

    assert result.success is True
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_gateway_sql_safety_rejection_has_reason_and_is_audited(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="EXPLAIN SELECT 1",
        )

    assert result.code == "SQL_SAFETY_ERROR"
    assert "SELECT 或 WITH" in (result.error or "") and "EXPLAIN" in (result.error or "")
    run.assert_not_awaited()
    assert _audit_entries(tmp_path)[-1]["status"] == "REJECTED_SQL_SAFETY"


@pytest.mark.asyncio
async def test_gateway_timeout_has_explicit_code(tmp_path):
    from db_gateway.core import execute_gateway_query

    with patch("db_gateway.core.run_psql", AsyncMock(side_effect=asyncio.TimeoutError())):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1",
        )

    assert result.code == "QUERY_TIMEOUT"
    assert "超时" in (result.error or "")
    assert "total_ms" in result.timing_ms
    assert _audit_entries(tmp_path)[-1]["status"] == "TIMEOUT"


@pytest.mark.asyncio
async def test_gateway_retry_time_is_reported(tmp_path):
    from db_gateway.core import execute_gateway_query

    ok = _page_result(has_more=False, truncated=False)
    run = AsyncMock(side_effect=[TeleportAuthExpired("conn refused"), ok])
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 7",
        )

    assert result.success is True
    assert result.timing_ms["attempts"] == 2
    assert "teleport_retry_ms" in result.timing_ms


def _pool_cfg(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.postgres.driver = "pool"
    cfg.postgres.pool_min_size = 1
    cfg.postgres.pool_max_idle_seconds = 240
    cfg.postgres.pool_max_lifetime_seconds = 1800
    cfg.postgres.pool_check_idle_seconds = 60
    cfg.postgres.pool_acquire_timeout_seconds = 15
    cfg.postgres.pool_retry_delay_seconds = 0
    return cfg


@pytest.mark.asyncio
async def test_gateway_pool_driver_uses_pool_not_psql(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(csv="ok\n1\n", row_count=1, elapsed_ms=5, truncated=False)
    pool_run = AsyncMock(return_value=fake_result)
    psql_run = AsyncMock()
    with patch("db_gateway.core.run_pool_query", pool_run), patch("db_gateway.core.run_psql", psql_run):
        result = await execute_gateway_query(
            cfg=_pool_cfg(tmp_path), database="billing", sql="SELECT 1 AS ok",
        )

    assert result.success is True
    psql_run.assert_not_awaited()
    kwargs = pool_run.await_args.kwargs
    assert kwargs["port"] == 56062
    assert kwargs["database"] == "billing"
    # Renewals are handled in the background (maintenance.py), not per query.
    assert "auth_home" not in kwargs
    assert kwargs["settings"].max_size == 3
    assert kwargs["settings"].max_idle_seconds == 240


@pytest.mark.asyncio
async def test_gateway_pool_driver_retries_after_connection_loss(tmp_path):
    from db_gateway.core import execute_gateway_query

    fake_result = PsqlResult(csv="ok\n1\n", row_count=1, elapsed_ms=5, truncated=False)
    pool_run = AsyncMock(side_effect=[TeleportAuthExpired("connection reset"), fake_result])
    cfg = _pool_cfg(tmp_path)
    cfg.postgres.pool_retry_delay_seconds = 0.01
    cfg.postgres.teleport_retry_delay_seconds = 99  # must not be used by the pool driver

    with patch("db_gateway.core.run_pool_query", pool_run):
        result = await asyncio.wait_for(
            execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1 AS ok"),
            timeout=5,
        )

    assert result.success is True
    assert pool_run.await_count == 2
    assert result.timing_ms["attempts"] == 2


# ---------------------------------------------------------------------------
# ticket_id retired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_without_ticket_id_has_no_warnings(tmp_path):
    from db_gateway.core import execute_gateway_query

    cfg = _cfg(tmp_path)
    # Old configs may still carry the retired switches; they no longer do anything.
    cfg.db_gateway.require_ticket_id = True
    cfg.db_gateway.missing_ticket_alert_interval_seconds = 3600
    run = AsyncMock(return_value=_page_result(has_more=False, truncated=False))
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1")

    assert result.success is True
    assert result.warnings == []
    entry = _audit_entries(tmp_path)[-1]
    assert entry["status"] == "OK"
    assert "ticket_id" not in entry and "ticket_id_missing" not in entry


def test_gateway_query_no_longer_accepts_ticket_id_keyword():
    import inspect

    from db_gateway.core import execute_gateway_query

    assert "ticket_id" not in inspect.signature(execute_gateway_query).parameters


# ---------------------------------------------------------------------------
# explain=true
# ---------------------------------------------------------------------------


def _plan_result():
    return PsqlResult(
        csv="QUERY PLAN\nSeq Scan on t\n",
        row_count=1,
        elapsed_ms=3,
        truncated=False,
        columns=["QUERY PLAN"],
        rows=[["Seq Scan on t"]],
        column_types=["text"],
        has_more=False,
        total_rows=1,
        offset_skipped=0,
    )


@pytest.mark.asyncio
async def test_gateway_explain_passes_validated_body_to_driver(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_plan_result())
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT id FROM t WHERE x = 1;",
            explain=True,
        )

    kwargs = run.await_args.kwargs
    assert kwargs["explain"] is True
    # The driver gets the validated body; it prepends EXPLAIN itself.
    assert kwargs["sql"] == "SELECT id FROM t WHERE x = 1"
    payload = result.to_json()
    assert payload["success"] is True
    assert payload["columns"] == ["QUERY PLAN"]
    assert payload["csv"] == "QUERY PLAN\nSeq Scan on t\n"
    assert payload["warnings"] == []
    entry = _audit_entries(tmp_path)[-1]
    assert entry["explain"] is True and entry["status"] == "OK"


@pytest.mark.asyncio
async def test_gateway_explain_json_skips_describe(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_plan_result())
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1", explain="true",
            output_format="json",
        )

    assert run.await_args.kwargs["describe"] is False
    assert result.rows == [["Seq Scan on t"]]
    assert result.column_types == ["text"]


@pytest.mark.asyncio
async def test_gateway_without_explain_does_not_pass_explain_to_driver(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock(return_value=_page_result(has_more=False, truncated=False))
    with patch("db_gateway.core.run_psql", run):
        await execute_gateway_query(cfg=_cfg(tmp_path), database="prod", sql="SELECT 1")

    assert "explain" not in run.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN SELECT 1",
        "EXPLAIN ANALYZE SELECT 1",
        "SELECT 1; DELETE FROM t",
        "DELETE FROM t",
    ],
)
async def test_gateway_explain_keeps_read_only_checks(tmp_path, sql):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql=sql, explain=True,
        )

    assert result.code == "SQL_SAFETY_ERROR"
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_rejects_non_boolean_explain(tmp_path):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1", explain="maybe",
        )

    assert result.code == "INVALID_ARGUMENT"
    assert "explain" in (result.error or "")
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_explain_is_part_of_singleflight_key(tmp_path):
    from db_gateway.core import execute_gateway_query

    async def fake(**kwargs):
        await asyncio.sleep(0.05)
        return _plan_result() if kwargs.get("explain") else _page_result(has_more=False, truncated=False)

    run = AsyncMock(side_effect=fake)
    cfg = _cfg(tmp_path)
    with patch("db_gateway.core.run_psql", run):
        plain, plan = await asyncio.gather(
            execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1"),
            execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1", explain=True),
        )

    assert run.await_count == 2
    assert plan.columns == ["QUERY PLAN"]
    assert plain.columns == ["id"]


# ---------------------------------------------------------------------------
# Index hints on QUERY_TIMEOUT
# ---------------------------------------------------------------------------

_INDEX_ROWS = [
    ["public", "workflow_runs", "workflow_runs_pkey",
     "CREATE UNIQUE INDEX workflow_runs_pkey ON public.workflow_runs USING btree (id)"],
    ["public", "workflow_runs", "workflow_run_tenant_idx",
     "CREATE INDEX workflow_run_tenant_idx ON public.workflow_runs USING btree (tenant_id, created_at)"],
    ["public", "apps", "apps_pkey", "CREATE UNIQUE INDEX apps_pkey ON public.apps USING btree (id)"],
    ["public", "messages", "messages_pkey", "CREATE UNIQUE INDEX messages_pkey ON public.messages USING btree (id)"],
]
_TIMEOUT_SQL = (
    "WITH recent AS (SELECT * FROM messages) "
    "SELECT r.id FROM workflow_runs r JOIN apps a ON a.id = r.app_id, recent "
    "WHERE r.status = 'x'"
)


async def _timeout_query(tmp_path, sql=_TIMEOUT_SQL, cfg=None):
    from db_gateway.core import execute_gateway_query

    with patch("db_gateway.core.run_psql", AsyncMock(side_effect=asyncio.TimeoutError())):
        return await execute_gateway_query(cfg=cfg or _cfg(tmp_path), database="prod", sql=sql)


@pytest.mark.asyncio
async def test_timeout_error_lists_indexes_of_referenced_tables(tmp_path):
    from db_gateway import schema_info

    meta = AsyncMock(return_value=_INDEX_ROWS)
    with patch("db_gateway.core.run_metadata_query", meta):
        result = await _timeout_query(tmp_path)

    assert result.code == "QUERY_TIMEOUT"
    error = result.error or ""
    assert error.startswith("查询超时：超过 30s 仍未完成")
    assert "workflow_run_tenant_idx ON public.workflow_runs USING btree (tenant_id, created_at)" in error
    assert "apps_pkey" in error
    # CTE names are not tables, but the table read inside the CTE is.
    assert "messages_pkey" in error and "- recent" not in error
    assert "explain=true" in error
    kwargs = meta.await_args.kwargs
    assert kwargs["sql"] == schema_info.ALL_INDEXES_SQL
    assert kwargs["database"] == "langgenius" and kwargs["port"] == 56061
    assert kwargs["timeout"] <= 2
    assert "workflow_run_tenant_idx" in _audit_entries(tmp_path)[-1]["error"]


@pytest.mark.asyncio
async def test_timeout_index_hint_marks_tables_without_indexes(tmp_path):
    with patch("db_gateway.core.run_metadata_query", AsyncMock(return_value=_INDEX_ROWS)):
        result = await _timeout_query(tmp_path, sql="SELECT * FROM audit_events")

    assert "- audit_events: 未找到索引" in (result.error or "")


@pytest.mark.asyncio
async def test_timeout_index_cache_refreshes_at_most_hourly(tmp_path):
    from db_gateway import core

    meta = AsyncMock(return_value=_INDEX_ROWS)
    with patch("db_gateway.core.run_metadata_query", meta):
        await _timeout_query(tmp_path)
        await _timeout_query(tmp_path, sql="SELECT * FROM apps")
        assert meta.await_count == 1
        # Age the cache entry past the TTL: the next timeout refreshes it.
        for key, (fetched_at, rows) in list(core._INDEX_CACHE.items()):
            core._INDEX_CACHE[key] = (fetched_at - core._INDEX_CACHE_TTL_SECONDS - 1, rows)
        await _timeout_query(tmp_path)

    assert meta.await_count == 2


@pytest.mark.asyncio
async def test_timeout_index_lookup_failure_keeps_original_error(tmp_path):
    meta = AsyncMock(side_effect=RuntimeError("ERROR:  permission denied"))
    with patch("db_gateway.core.run_metadata_query", meta):
        first = await _timeout_query(tmp_path)
        second = await _timeout_query(tmp_path)

    original = "查询超时：超过 30s 仍未完成，已终止"
    assert first.code == "QUERY_TIMEOUT" and first.error == original
    assert second.error == original
    # Failed lookups back off instead of hitting the database on every timeout.
    assert meta.await_count == 1


@pytest.mark.asyncio
async def test_timeout_index_lookup_is_bounded_by_a_short_budget(tmp_path, monkeypatch):
    from db_gateway import core

    async def hang(**_kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(core, "_INDEX_HINT_TOTAL_BUDGET_SECONDS", 0.05)
    with patch("db_gateway.core.run_metadata_query", AsyncMock(side_effect=hang)):
        result = await asyncio.wait_for(_timeout_query(tmp_path), timeout=2)

    assert result.code == "QUERY_TIMEOUT"
    assert result.error == "查询超时：超过 30s 仍未完成，已终止"


@pytest.mark.asyncio
async def test_timeout_index_budget_exhaustion_backs_off(tmp_path, monkeypatch):
    from db_gateway import core

    async def hang(**_kwargs):
        await asyncio.sleep(10)

    meta = AsyncMock(side_effect=hang)
    monkeypatch.setattr(core, "_INDEX_HINT_TOTAL_BUDGET_SECONDS", 0.05)
    with patch("db_gateway.core.run_metadata_query", meta):
        first = await asyncio.wait_for(_timeout_query(tmp_path), timeout=2)
        second = await asyncio.wait_for(_timeout_query(tmp_path), timeout=2)

    original = "查询超时：超过 30s 仍未完成，已终止"
    assert first.error == original and second.error == original
    # The budget-exhausted lookup starts the 60s backoff: no second catalog query.
    assert meta.await_count == 1
    assert len(core._INDEX_CACHE_FAILED_AT) == 1


@pytest.mark.asyncio
async def test_timeout_index_hint_propagates_request_cancellation(tmp_path):
    from db_gateway import core

    started = asyncio.Event()

    async def hang(**_kwargs):
        started.set()
        await asyncio.sleep(10)

    with patch("db_gateway.core.run_metadata_query", AsyncMock(side_effect=hang)):
        task = asyncio.create_task(core._timeout_index_hint(
            cfg=_cfg(tmp_path), database_key="prod", db_name="langgenius", db_port=56061,
            body="SELECT * FROM apps",
        ))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert core._INDEX_CACHE_FAILED_AT == {}


@pytest.mark.asyncio
async def test_timeout_without_table_names_skips_index_lookup(tmp_path):
    meta = AsyncMock(return_value=_INDEX_ROWS)
    with patch("db_gateway.core.run_metadata_query", meta):
        result = await _timeout_query(tmp_path, sql="SELECT pg_sleep(60)")

    meta.assert_not_awaited()
    assert result.code == "QUERY_TIMEOUT"


@pytest.mark.asyncio
async def test_timeout_index_lookup_uses_the_pool_driver(tmp_path):
    meta = AsyncMock(return_value=_INDEX_ROWS)
    with patch("db_gateway.core.run_metadata_query", meta), patch(
        "db_gateway.core.run_pool_query", AsyncMock(side_effect=asyncio.TimeoutError()),
    ):
        from db_gateway.core import execute_gateway_query

        result = await execute_gateway_query(
            cfg=_pool_cfg(tmp_path), database="billing", sql="SELECT * FROM apps",
        )

    assert "apps_pkey" in (result.error or "")
    kwargs = meta.await_args.kwargs
    assert kwargs["use_pool"] is True and kwargs["port"] == 56062
    assert "auth_home" not in kwargs


# ---------------------------------------------------------------------------
# db_gateway_schema
# ---------------------------------------------------------------------------

_COLUMN_ROWS = [
    ["public", "workflow_runs", "id", "uuid", "uuid", None, "NO", "uuid_generate_v4()", "42"],
    ["public", "workflow_runs", "tenant_id", "uuid", "uuid", None, "NO", None],
    ["public", "workflow_runs", "status", "character varying", "varchar", "255", "YES", None],
    ["public", "workflow_runs", "created_at", "timestamp without time zone", "timestamp", None, "NO", None],
]


def _fake_catalog(columns=_COLUMN_ROWS, indexes=_INDEX_ROWS[:2]):
    """Stands in for run_metadata_queries (one round trip for every catalog query)."""
    from db_gateway import schema_info

    async def fake(**kwargs):
        out = []
        for sql, (names,) in kwargs["queries"]:
            if sql == schema_info.COLUMNS_SQL:
                out.append([row for row in columns if row[1] in names])
            elif sql == schema_info.INDEXES_SQL:
                out.append([row for row in indexes if row[1] in names])
            else:
                raise AssertionError(sql)
        return out

    return AsyncMock(side_effect=fake)


@pytest.mark.asyncio
async def test_schema_lookup_returns_columns_and_indexes(tmp_path):
    from db_gateway.core import execute_schema_lookup

    meta = _fake_catalog()
    with patch("db_gateway.core.run_metadata_queries", meta):
        data = await execute_schema_lookup(
            cfg=_cfg(tmp_path), database="prod", tables=["workflow_runs"],
        )

    assert data["success"] is True and data["not_found"] == [] and data["warnings"] == []
    (table,) = data["tables"]
    assert (table["schema"], table["table"], table["approx_rows"]) == ("public", "workflow_runs", 42)
    assert table["columns"][0] == {
        "name": "id", "type": "uuid", "nullable": False, "default": "uuid_generate_v4()",
    }
    assert table["columns"][2]["type"] == "varchar(255)"
    assert table["columns"][3]["type"] == "timestamp"
    assert [i["name"] for i in table["indexes"]] == ["workflow_runs_pkey", "workflow_run_tenant_idx"]
    # One batched call; table names travel only as bind parameters.
    (call,) = meta.await_args_list
    assert call.kwargs["database"] == "langgenius"
    assert len(call.kwargs["queries"]) == 2
    for sql, params in call.kwargs["queries"]:
        assert params == (["workflow_runs"],)
        assert "workflow_runs" not in sql
    entry = _audit_entries(tmp_path)[-1]
    assert entry["tool"] == "db_gateway_schema" and entry["tables"] == ["workflow_runs"]


@pytest.mark.asyncio
async def test_schema_lookup_reports_missing_tables(tmp_path):
    from db_gateway.core import execute_schema_lookup

    with patch("db_gateway.core.run_metadata_queries", _fake_catalog()):
        data = await execute_schema_lookup(
            cfg=_cfg(tmp_path), database="plugin", tables=["workflow_runs", "public.nope"],
        )

    assert data["success"] is True
    assert data["not_found"] == ["public.nope"]
    assert any("public.nope" in w for w in data["warnings"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database", "tables", "code"),
    [
        ("nope", ["t"], "UNKNOWN_DATABASE"),
        ("prod", [], "INVALID_ARGUMENT"),
        ("prod", None, "INVALID_ARGUMENT"),
        ("prod", ["t; DROP TABLE x"], "INVALID_ARGUMENT"),
        ("prod", [f"t{i}" for i in range(21)], "INVALID_ARGUMENT"),
    ],
)
async def test_schema_lookup_rejects_bad_arguments(tmp_path, database, tables, code):
    from db_gateway.core import execute_schema_lookup

    meta = _fake_catalog()
    with patch("db_gateway.core.run_metadata_queries", meta):
        data = await execute_schema_lookup(cfg=_cfg(tmp_path), database=database, tables=tables)

    assert data["success"] is False and data["code"] == code
    meta.assert_not_awaited()


@pytest.mark.asyncio
async def test_schema_lookup_retries_connection_loss_then_reports_teleport(tmp_path):
    from db_gateway.core import execute_schema_lookup

    meta = AsyncMock(side_effect=TeleportAuthExpired("connection reset"))
    with patch("db_gateway.core.run_metadata_queries", meta):
        data = await execute_schema_lookup(cfg=_cfg(tmp_path), database="prod", tables=["t"])

    assert data["code"] == "TELEPORT_EXPIRED"
    assert meta.await_count == 2  # teleport_retry_attempts=1


# ---------------------------------------------------------------------------
# Audit log location
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_log_dir_setting_moves_the_audit_file(tmp_path):
    from db_gateway.core import execute_gateway_query

    cfg = _cfg(tmp_path)
    target = tmp_path / "mnt" / "logs"  # does not exist yet
    cfg.db_gateway.audit_log_dir = str(target)
    with patch(
        "db_gateway.core.run_psql",
        AsyncMock(return_value=_page_result(has_more=False, truncated=False)),
    ):
        await execute_gateway_query(cfg=cfg, database="prod", sql="SELECT 1")

    lines = (target / "db_gateway_audit.log").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1])["status"] == "OK"
    assert not (tmp_path / ".state" / "logs" / "db_gateway_audit.log").exists()


def test_audit_path_defaults_to_state_logs_dir(tmp_path):
    from db_gateway.config import AppConfig
    from db_gateway.core import _audit_path

    cfg = AppConfig()
    cfg.resources.base_dir = str(tmp_path)
    assert _audit_path(cfg) == tmp_path / ".state" / "logs" / "db_gateway_audit.log"
    cfg.db_gateway.audit_log_dir = "/var/lib/mcp/logs"
    assert str(_audit_path(cfg)) == "/var/lib/mcp/logs/db_gateway_audit.log"


# --- knowledgefs (tunnel run by db-gateway) ---------------------------------------


def _kfs_cfg(tmp_path, enabled=True):
    cfg = _cfg(tmp_path)
    cfg.postgres.db_knowledgefs = "knowledgefs"
    cfg.postgres.port_knowledgefs = 56064
    cfg.teleport_tools.knowledgefs.enabled = enabled
    cfg.teleport_tools.knowledgefs.teleport_db = "knowledge-fs-production-readonly"
    for key in ("prod", "billing", "plugin"):          # step 1: host tunnels
        setattr(cfg.postgres, f"teleport_db_{key}", "")
    return cfg


async def test_knowledgefs_query_starts_tunnel_first(tmp_path):
    from db_gateway.core import execute_gateway_query

    order = []
    tunnel = AsyncMock(side_effect=lambda *a, **k: order.append("tunnel") or 56064)
    run = AsyncMock(side_effect=lambda **k: order.append("query") or _page_result())
    with patch("db_gateway.core.ensure_tunnel", tunnel), patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path), database="knowledgefs",
                                             sql="SELECT 1 ORDER BY 1")
    assert result.success and order == ["tunnel", "query"]
    assert (run.call_args.kwargs["port"], run.call_args.kwargs["database"]) == (56064, "knowledgefs")


async def test_other_databases_do_not_start_tunnel(tmp_path):
    from db_gateway.core import execute_gateway_query

    tunnel = AsyncMock(return_value=56064)
    run = AsyncMock(return_value=_page_result())
    with patch("db_gateway.core.ensure_tunnel", tunnel), patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path), database="prod", sql="SELECT 1 ORDER BY 1")
    assert result.success and tunnel.await_count == 0
    assert run.call_args.kwargs["port"] == 56061          # the host tunnel's static port


@pytest.mark.parametrize(("key", "teleport_db", "port", "db"), [
    ("prod", "lg-pgsql-read-01", 56071, "langgenius"),
    ("billing", "lg-billing-01", 56072, "billing"),
    ("plugin", "lg-pgsql-read-01", 56073, "dify_plugin_daemon"),
])
async def test_configured_teleport_db_uses_db_gateways_own_tunnel(tmp_path, key, teleport_db, port, db):
    """Step 2: setting teleport_db_<key> moves that database to db-gateway's tunnel."""
    from db_gateway.core import execute_gateway_query

    cfg = _kfs_cfg(tmp_path)
    setattr(cfg.postgres, f"teleport_db_{key}", teleport_db)
    setattr(cfg.postgres, f"tunnel_port_{key}", port)
    tunnel = AsyncMock(return_value=port)
    run = AsyncMock(return_value=_page_result())
    with patch("db_gateway.core.ensure_tunnel", tunnel), patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=cfg, database=key, sql="SELECT 1 ORDER BY 1")
    assert result.success
    assert tunnel.await_args.args[1] == key
    assert (run.call_args.kwargs["port"], run.call_args.kwargs["database"]) == (port, db)


async def test_knowledgefs_disabled_is_unknown_database(tmp_path):
    from db_gateway.core import execute_gateway_query

    tunnel, run = AsyncMock(return_value=56064), AsyncMock()
    with patch("db_gateway.core.ensure_tunnel", tunnel), patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path, enabled=False), database="knowledgefs",
                                             sql="SELECT 1")
    assert result.code == "UNKNOWN_DATABASE" and "knowledgefs" in result.error
    assert tunnel.await_count == 0 and run.await_count == 0


async def test_unsafe_sql_does_not_start_tunnel(tmp_path):
    from db_gateway.core import execute_gateway_query

    tunnel = AsyncMock(return_value=56064)
    with patch("db_gateway.core.ensure_tunnel", tunnel), patch("db_gateway.core.run_psql", AsyncMock()):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path), database="knowledgefs",
                                             sql="DELETE FROM logical_documents")
    assert result.code == "SQL_SAFETY_ERROR" and tunnel.await_count == 0


@pytest.mark.parametrize("error,code,needle", [
    (TeleportAuthExpired("expired"), "TELEPORT_EXPIRED", "expired"),
    (RuntimeError("port in use"), "QUERY_ERROR", "KnowledgeFS 隧道启动失败"),
])
async def test_knowledgefs_tunnel_failure_codes(tmp_path, error, code, needle):
    from db_gateway.core import execute_gateway_query

    run = AsyncMock()
    with patch("db_gateway.core.ensure_tunnel", AsyncMock(side_effect=error)), \
            patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path), database="knowledgefs", sql="SELECT 1")
    assert result.code == code and needle in result.error and run.await_count == 0


async def test_schema_lookup_knowledgefs_starts_tunnel(tmp_path):
    from db_gateway.core import execute_schema_lookup

    tunnel = AsyncMock(return_value=56064)
    meta = AsyncMock(return_value=[
        [["public", "logical_documents", "id", "uuid", "NO", None, 1]],
        [],
    ])
    with patch("db_gateway.core.ensure_tunnel", tunnel), \
            patch("db_gateway.core.run_metadata_queries", meta):
        out = await execute_schema_lookup(cfg=_kfs_cfg(tmp_path), database="knowledgefs",
                                          tables=["logical_documents"])
    assert out["success"] and tunnel.await_count == 1
    assert meta.call_args.kwargs["port"] == 56064 and meta.call_args.kwargs["database"] == "knowledgefs"


async def test_knowledgefs_tunnel_timeout_is_not_reported_as_roles(tmp_path):
    from db_gateway.core import execute_gateway_query
    from db_gateway.tsh_daemons import TshDaemonTimeout

    with patch("db_gateway.core.ensure_tunnel",
               AsyncMock(side_effect=TshDaemonTimeout("knowledgefs_tunnel 在 15s 内没有就绪："))), \
            patch("db_gateway.core.classify_failure", AsyncMock()) as classify, \
            patch("db_gateway.core.run_psql", AsyncMock()):
        result = await execute_gateway_query(cfg=_kfs_cfg(tmp_path), database="knowledgefs", sql="SELECT 1")
    assert result.code == "QUERY_ERROR" and "超时" in result.error and classify.await_count == 0



@pytest.mark.asyncio
@pytest.mark.parametrize(("starts_before", "starts_after", "drained"), [(1, 2, True), (0, 1, False), (2, 2, False)])
async def test_knowledgefs_tunnel_restart_drains_its_pool(tmp_path, monkeypatch, starts_before, starts_after, drained):
    """Code review: a tunnel restarted on the request path dropped every pooled
    connection to it; drain that port instead of failing on them one by one."""
    from db_gateway import core, pg_pool
    from db_gateway.tsh_daemons import KNOWLEDGEFS_TUNNEL

    monkeypatch.setattr(KNOWLEDGEFS_TUNNEL, "starts", starts_before)

    async def fake_ensure(cfg, key, deadline):
        KNOWLEDGEFS_TUNNEL.starts = starts_after
        return 56064

    drain_port = AsyncMock()
    monkeypatch.setattr(pg_pool.MANAGER, "drain_port", drain_port)
    with patch("db_gateway.core.ensure_tunnel", fake_ensure):
        assert await core._prepare_database(_kfs_cfg(tmp_path), "knowledgefs") == (56064, None)

    if drained:
        drain_port.assert_awaited_once()
        assert drain_port.await_args.args[0] == 56064
    else:
        drain_port.assert_not_awaited()


@pytest.mark.asyncio
async def test_pool_error_marked_not_retryable_is_not_retried(tmp_path):
    from db_gateway.core import execute_gateway_query

    error = TeleportAuthExpired("connection reset")
    error.retryable = False
    pool_run = AsyncMock(side_effect=error)
    with patch("db_gateway.core.run_pool_query", pool_run):
        result = await execute_gateway_query(cfg=_pool_cfg(tmp_path), database="prod", sql="SELECT 1")

    assert result.code == "TELEPORT_EXPIRED"
    assert pool_run.await_count == 1


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_query_byte_budget_preserves_rows_and_pagination(tmp_path, fmt):
    import csv
    import io
    import json

    from db_gateway.core import execute_gateway_query

    text = '新"\n' * 1000
    run = AsyncMock(return_value=PsqlResult(
        csv="", row_count=3, elapsed_ms=5, truncated=False, total_rows=13,
        columns=["label", "nullable"], rows=[[text, None], [text, ""], [text, None]],
    ))
    with patch("db_gateway.core.run_psql", run):
        result = await execute_gateway_query(
            cfg=_cfg(tmp_path), database="prod", sql="SELECT 1 ORDER BY 1", offset=10,
            output_format=fmt, max_cell_chars=750, max_response_bytes=5000,
        )
    payload = result.to_json()
    assert result.success and result.truncated_by_bytes and result.has_more
    assert result.next_offset == 10 + result.row_count and result.total_rows == 13
    assert 0 < result.row_count < 3
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 5000
    assert any("max_cell_chars=750" in w for w in result.warnings)
    if fmt == "json":
        assert result.rows[0] == [text[:750], None]
        assert not result.csv
    else:
        assert list(csv.reader(io.StringIO(result.csv)))[:2] == [["label", "nullable"], [text[:750], ""]]
    assert run.await_args.kwargs["format"] == fmt
    assert run.await_args.kwargs["defer_csv"] is (fmt == "csv")


@pytest.mark.parametrize("driver", ["psql", "pool"])
async def test_query_reprepares_self_managed_tunnel_before_retry(tmp_path, driver):
    from db_gateway.core import execute_gateway_query

    cfg = _kfs_cfg(tmp_path)
    cfg.postgres.driver = driver
    cfg.postgres.pool_retry_delay_seconds = 0
    steps = []

    async def ensure(_cfg, key, deadline):
        assert key == "knowledgefs" and deadline > 0
        steps.append("ensure")
        return 56064

    async def run(**kwargs):
        assert kwargs["port"] == 56064
        steps.append("query")
        if steps == ["ensure", "query"]:
            raise TeleportAuthExpired("tunnel exited")
        return PsqlResult("x\n1\n", 1, 0, False)

    target = "run_pool_query" if driver == "pool" else "run_psql"
    with patch("db_gateway.core.ensure_tunnel", ensure), patch(f"db_gateway.core.{target}", run):
        result = await execute_gateway_query(cfg=cfg, database="knowledgefs", sql="SELECT 1")
    assert result.success and steps == ["ensure", "query", "ensure", "query"]


async def test_query_request_budget_includes_prepare_and_queue(tmp_path):
    from db_gateway import core

    cfg = _kfs_cfg(tmp_path)
    cfg.db_gateway.request_timeout_seconds = 0.05
    cfg.postgres.max_concurrent_queries = 1
    cfg.postgres.singleflight_enabled = False
    limiter = asyncio.Semaphore(0)
    run = AsyncMock()
    with patch.object(core, "ensure_tunnel", AsyncMock(return_value=56064)) as ensure, \
            patch.object(core, "_query_limiter", AsyncMock(return_value=limiter)), \
            patch.object(core, "run_psql", run):
        result = await asyncio.wait_for(core.execute_gateway_query(
            cfg=cfg, database="knowledgefs", sql="SELECT * FROM documents",
        ), timeout=0.3)
    assert result.code == "QUERY_TIMEOUT" and "请求总预算" in result.error
    assert ensure.await_count == 1 and run.await_count == 0
    core.run_metadata_query.assert_not_awaited()
    assert limiter.locked()


async def test_timeout_hint_uses_cached_indexes_when_budget_is_short(tmp_path):
    import time

    from db_gateway import core

    cfg = _cfg(tmp_path)
    kwargs = dict(database_key="prod", db_name="langgenius", db_port=56061)
    core._INDEX_CACHE[core._index_cache_key(cfg, **kwargs)] = (time.monotonic(), _INDEX_ROWS)
    hint = await core._timeout_index_hint(
        cfg=cfg, body="SELECT * FROM workflow_runs", deadline=time.monotonic() + 0.01, **kwargs,
    )
    assert "workflow_runs_pkey" in hint
    core.run_metadata_query.assert_not_awaited()


async def test_schema_cache_reuses_tables_expires_and_isolates_databases(tmp_path, monkeypatch):
    from db_gateway import core

    cfg = _cfg(tmp_path)
    meta = _fake_catalog()
    monkeypatch.setattr(core, "run_metadata_queries", meta)
    first = await core.execute_schema_lookup(cfg=cfg, database="prod", tables=["workflow_runs"])
    second = await core.execute_schema_lookup(cfg=cfg, database="prod", tables=["public.workflow_runs", "nope"])
    assert second["tables"] == first["tables"] and second["not_found"] == ["nope"]
    assert meta.await_args.kwargs["queries"][0][1] == (["nope"],)
    await core.execute_schema_lookup(cfg=cfg, database="billing", tables=["workflow_runs"])
    assert meta.await_count == 3
    for key, (_expires, cols, indexes) in list(core._SCHEMA_CACHE.items()):
        core._SCHEMA_CACHE[key] = (0, cols, indexes)
    await core.execute_schema_lookup(cfg=cfg, database="prod", tables=["workflow_runs"])
    assert meta.await_count == 4


async def test_schema_discovers_matching_tables_in_one_pipeline(tmp_path):
    from db_gateway import core, schema_info

    catalog = AsyncMock(return_value=[_COLUMN_ROWS, _INDEX_ROWS[:2]])
    with patch.object(core, "run_metadata_queries", catalog):
        data = await core.execute_schema_lookup(cfg=_cfg(tmp_path), database="prod", table_pattern="workflow%")
    assert data["success"] and data["tables"][0]["approx_rows"] == 42
    assert catalog.await_args.kwargs["queries"] == [
        (schema_info.PATTERN_COLUMNS_SQL, ("workflow%",)),
        (schema_info.PATTERN_INDEXES_SQL, ("workflow%",)),
    ]


async def test_audit_rotates_jsonl_off_the_event_loop(tmp_path, monkeypatch):
    import json
    import threading

    from db_gateway import postgres

    loop_thread = threading.get_ident()
    handler = postgres.RotatingFileHandler

    def check_thread(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        return handler(*args, **kwargs)

    monkeypatch.setattr(postgres, "RotatingFileHandler", check_thread)
    monkeypatch.setattr(postgres, "_AUDIT_MAX_BYTES", 400)
    path = tmp_path / "audit.log"
    for seq in range(4):
        await postgres.audit_log(log_path=path, database="prod", sql="SELECT 1", status="OK", seq=seq)
    assert json.loads(path.read_text().splitlines()[-1])["seq"] == 3
    assert json.loads(path.with_suffix(".log.1").read_text().splitlines()[0])["seq"] < 3
