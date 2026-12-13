from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import yaml

from .errors import SourceError
from .settings import Settings


RevParseFunc = Callable[[str, str, Settings], Awaitable[str]]


class RuntimeRefUnavailable(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


_BASE_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")
_SEMVER_VARIANT_RE = re.compile(r"^(\d+\.\d+\.\d+)(?:[-_].+)$")
_KUBERNETES_DEPLOYMENT_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$"
)


def image_tag_to_git_ref(tag: str) -> str:
    if tag.startswith("hotfix-"):
        return "hotfix/" + tag[len("hotfix-"):]
    return tag


def runtime_ref_candidates(tag: str) -> list[str]:
    semver_variant = _SEMVER_VARIANT_RE.match(tag)
    if semver_variant and tag.endswith("-serverless"):
        candidates = [semver_variant.group(1), tag]
        return list(dict.fromkeys(candidates))

    candidates = [image_tag_to_git_ref(tag), tag]
    if semver_variant:
        candidates.append(semver_variant.group(1))
    return list(dict.fromkeys(candidates))


ANY_ENVIRONMENT = "any"
_ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_NAME_FILTER_RE = re.compile(r"^[a-z0-9.-]{1,63}$")
_MAX_RUNTIME_HOURS = 168
_MAX_DEPLOYMENT_ROWS = 500
_STALE_SECONDS = 3600
_CACHE_ENTRIES = 256


class RuntimeCache:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client
        self.entries: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        self.pending: dict[tuple, asyncio.Task[dict[tuple, Any]]] = {}

    def read(self, key: tuple, ttl: float) -> tuple[float, Any] | None:
        entry = self.entries.get(key)
        if entry is None or time.monotonic() - entry[0] >= ttl:
            return None
        self.entries.move_to_end(key)
        return entry

    async def get_many(
        self,
        keys: list[tuple],
        ttl: float,
        load: Callable[[list[tuple]], Awaitable[dict[tuple, Any]]],
    ) -> dict[tuple, Any]:
        values = {}
        flights = {}
        loop = asyncio.get_running_loop()
        missing = []
        for key in keys:
            entry = self.read(key, ttl)
            if entry is not None:
                values[key] = entry[1]
            elif (loop, key) in self.pending:
                flights[key] = self.pending[loop, key]
            else:
                missing.append(key)
        if missing:
            async def populate() -> dict[tuple, Any]:
                loaded = await load(missing)
                now = time.monotonic()
                for key, value in loaded.items():
                    self.entries[key] = (now, value)
                    self.entries.move_to_end(key)
                while len(self.entries) > _CACHE_ENTRIES:
                    self.entries.popitem(last=False)
                return loaded

            def done(task: asyncio.Task[dict[tuple, Any]]) -> None:
                for key in missing:
                    self.pending.pop((loop, key), None)
                if not task.cancelled():
                    task.exception()  # retrieve failures even when all callers have cancelled

            flight = asyncio.create_task(populate())
            for key in missing:
                self.pending[loop, key] = flights[key] = flight
            flight.add_done_callback(done)
        if flights:
            await asyncio.gather(*(asyncio.shield(task) for task in set(flights.values())))
            values.update((key, flight.result()[key]) for key, flight in flights.items())
        return values

    async def close(self) -> None:
        tasks = set(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


_RUNTIME_CACHE: ContextVar[RuntimeCache] = ContextVar("runtime_cache")
_STANDALONE_CACHE = RuntimeCache()


@contextmanager
def use_runtime_cache(cache: RuntimeCache | None) -> Iterator[None]:
    if cache is None:
        yield
        return
    token = _RUNTIME_CACHE.set(cache)
    try:
        yield
    finally:
        _RUNTIME_CACHE.reset(token)


def _cache() -> RuntimeCache:
    return _RUNTIME_CACHE.get(_STANDALONE_CACHE)


def _telemetry_scope(settings: Settings, hours: int) -> tuple:
    return _mcp_endpoint(settings.signoz_mcp_url), hash(settings.signoz_api_key), hours


async def resolve_runtime_ref(
    *,
    repo: str,
    deployment: Optional[str],
    settings: Settings,
    rev_parse_func: RevParseFunc | None = None,
    environment: Optional[str] = None,
) -> dict[str, Any]:
    from .git_ops import rev_parse

    overrides = settings.runtime_ref_overrides
    if repo in overrides:
        ref = str(overrides[repo])
        commit = await (rev_parse_func or rev_parse)(repo, ref, settings)
        return {
            "repo": repo,
            "ref": ref,
            "commit": commit,
            "source": "override",
        }

    deployment_names = _runtime_deployment_candidates(
        repo=repo,
        deployment=deployment,
        settings=settings,
    )
    if not deployment_names:
        raise RuntimeRefUnavailable(
            f"no runtime deployment configured for repo {repo}; pass explicit ref or deployment "
            "(list_runtime_deployments shows deployments with image tags)"
        )

    requested_environment = environment or settings.runtime_environment
    _validate_environment(requested_environment)
    telemetry_error = None
    stale = False
    environment_fallback = False
    can_widen = bool(deployment and not environment and not _is_any_environment(requested_environment))
    try:
        deployment_name, image, stale = await _first_runtime_image(
            deployment_names, requested_environment, settings
        )
        if image is None and can_widen:
            # An explicitly requested deployment may live in another environment (e.g. gray).
            deployment_name, image, stale = await _first_runtime_image(
                deployment_names, ANY_ENVIRONMENT, settings
            )
            environment_fallback = image is not None
    except SourceError as exc:
        if exc.code != "RUNTIME_TELEMETRY_FAILED":
            raise
        telemetry_error = exc
        deployment_name, image = "", None
        if can_widen:
            deployment_name, image = _stale_runtime_image(
                _image_cache_keys(deployment_names, ANY_ENVIRONMENT, settings)
            )
            environment_fallback = stale = image is not None
    gitops_image: Optional[dict[str, Any]] = None
    if image is None:
        gitops_environment = (
            settings.runtime_environment
            if _is_any_environment(requested_environment)
            else requested_environment
        )
        deployment_name, gitops_image = await _first_gitops_image(
            deployment_names, gitops_environment, settings
        )
        if gitops_image and gitops_image.get("scaled_to_zero"):
            raise RuntimeRefUnavailable(
                f"deployment {deployment_name} has no logs and {gitops_image['gitops']['repo']}:"
                f"{gitops_image['gitops']['path']} scales it to 0 replicas, so it is not running "
                f"(declared tag {gitops_image['image_tag']!r} is not a runtime version)"
                + _runtime_notes(settings, deployment_names)
            )
        image = gitops_image
    if image is None and telemetry_error is not None:
        raise telemetry_error
    if image is None:
        scope = (
            "any environment"
            if _is_any_environment(requested_environment)
            else f"environment {requested_environment}"
        )
        raise RuntimeRefUnavailable(
            f"no runtime image tag found for deployments {', '.join(deployment_names)} in {scope} "
            f"within the last {settings.runtime_hours}h, and no image declared for them in "
            f"{settings.gitops_repo} environments/; list_runtime_deployments shows what is running"
            + _runtime_notes(settings, deployment_names)
        )
    tag = image["image_tag"]
    ref, commit = await _resolve_image_ref(repo, deployment_name, tag, stale, settings, rev_parse_func)
    result: dict[str, Any] = {
        "repo": repo,
        "ref": ref,
        "commit": commit,
        "image_tag": tag,
        "deployment": deployment_name,
        "environment": image.get("environment") or requested_environment,
        "base_version": extract_base_version(tag),
        "source": "gitops" if gitops_image else "signoz",
    }
    if gitops_image:
        result["gitops"] = gitops_image["gitops"]
        reason = "SigNoz query failed" if telemetry_error else f"no image tag for {deployment_name} in telemetry"
        result["source_warning"] = (
            f"{reason}; used the tag declared in "
            f"{gitops_image['gitops']['repo']}:{gitops_image['gitops']['path']} "
            "(GitOps desired state, not observed running)"
        )
    if stale:
        result["source_warning"] = "SigNoz query failed; used cached telemetry up to 1 hour old"
    if environment_fallback:
        result["environment_fallback"] = True
        result["environment_warning"] = (
            f"deployment {deployment_name} has no logs in environment "
            f"{requested_environment}; used environment {result['environment']} instead"
        )
    return result


async def _resolve_image_ref(
    repo: str,
    deployment: str,
    tag: str,
    stale: bool,
    settings: Settings,
    rev_parse_func: RevParseFunc | None,
) -> tuple[str, str]:
    candidates = _prefixed_candidates(settings, repo, deployment, runtime_ref_candidates(tag))
    key = ("ref", settings.repos_base_dir, settings.repos, repo, tuple(candidates), rev_parse_func)

    async def load(_keys: list[tuple]) -> dict[tuple, Any]:
        ref, commit, last_error = await _first_resolvable(repo, candidates, settings, rev_parse_func)
        if ref is None:
            component_refs = [
                name for name in await _component_tag_candidates(repo, tag, settings)
                if name not in candidates
            ]
            ref, commit, error = await _first_resolvable(repo, component_refs, settings, rev_parse_func)
            last_error = last_error or error
        if ref is None:
            raise SourceError(
                "GIT_REF_UNPUBLISHED",
                f"runtime image tag {tag!r} for {deployment} did not resolve in {repo}: {last_error}",
            )
        return {key: (ref, commit)}

    cache = _cache()
    ttl = _STALE_SECONDS if stale else settings.runtime_cache_ttl_seconds
    return (await cache.get_many([key], ttl, load))[key]


def _runtime_notes(settings: Settings, deployment_names: list[str]) -> str:
    notes = [settings.runtime_notes[name] for name in deployment_names if name in settings.runtime_notes]
    return "".join(f". {note}" for note in dict.fromkeys(notes))


async def _first_resolvable(
    repo: str,
    candidates: list[str],
    settings: Settings,
    rev_parse_func: RevParseFunc | None,
) -> tuple[Optional[str], str, str]:
    if rev_parse_func is None:
        from .git_ops import resolve_ref_candidates

        return await resolve_ref_candidates(repo, list(dict.fromkeys(candidates)), settings)
    last_error = ""
    for ref in dict.fromkeys(candidates):
        try:
            return ref, await rev_parse_func(repo, ref, settings), last_error
        except SourceError as e:
            if e.code != "REF_NOT_FOUND":
                raise
            last_error = str(e)
    return None, "", last_error


def _prefixed_candidates(
    settings: Settings,
    repo: str,
    deployment: str,
    candidates: list[str],
) -> list[str]:
    mapping = settings.runtime_tag_prefixes.get(repo) or {}
    prefix = mapping.get(deployment) or mapping.get("*")
    if not prefix:
        return list(candidates)
    return list(dict.fromkeys([prefix + ref for ref in candidates] + candidates))


async def _component_tag_candidates(repo: str, tag: str, settings: Settings) -> list[str]:
    """Tags such as backend/2.3.2 for image tag 2.3.2 when no prefix is configured."""
    if not tag or "/" in tag or any(ch in tag for ch in "*?[]\\"):
        return []
    from .git_ops import is_git_repo, list_repo_tags, repo_path

    try:
        if not is_git_repo(repo_path(settings, repo)):
            return []
        listed = await list_repo_tags(repo, 200, settings, pattern=f"*/{tag}")
    except SourceError:
        return []
    matches = [name for name in listed["tags"] if name.endswith("/" + tag)]
    # Only unambiguous: with several components (backend/, ops/) configure a prefix.
    return matches if len(matches) == 1 else []


async def _first_gitops_image(
    deployment_names: list[str],
    environment: str,
    settings: Settings,
) -> tuple[str, Optional[dict[str, Any]]]:
    for candidate in deployment_names:
        image = await gitops_image_tag(candidate, environment, settings)
        if image:
            return candidate, image
    return "", None


async def gitops_image_tag(
    deployment: str,
    environment: str,
    settings: Settings,
) -> Optional[dict[str, Any]]:
    """Find the declared image tag, preferring an overlay named for the deployment."""
    image_name = settings.gitops_images.get(deployment)
    repo = settings.gitops_repo
    if not image_name or repo not in settings.repo_names:
        return None
    if not _ENVIRONMENT_RE.fullmatch(environment or ""):
        return None
    from .git_ops import default_branch_ref, is_git_repo, repo_path, rev_parse

    try:
        path = repo_path(settings, repo)
        if not is_git_repo(path):
            return None  # background refresh clones the repo
        ref = await default_branch_ref(path, settings)
        try:
            commit = await rev_parse(repo, ref, settings)
        except SourceError as exc:
            if exc.code != "REF_NOT_FOUND":
                raise
            commit = await rev_parse(repo, "HEAD", settings)
        key = ("gitops", commit, environment)

        async def load(_keys: list[tuple]) -> dict[tuple, Any]:
            return {key: await _gitops_overlays(path, commit, environment, settings)}

        values = await _cache().get_many([key], float("inf"), load)
    except SourceError:
        return None
    declared: list[tuple[str, str, dict[str, int]]] = []
    for file, images, replicas in values[key]:
        if tag := images.get(image_name):
            declared.append((file, tag, replicas))
    if not declared:
        return None
    short = deployment.removeprefix("dify-")
    declared.sort(key=lambda item: (item[0].split("/")[-2] not in (deployment, short), item[0]))
    file, tag, replicas = declared[0]
    replica_count = _declared_replicas(replicas, deployment, file)
    return {
        "image_tag": tag,
        "environment": environment,
        "scaled_to_zero": replica_count == 0,
        "gitops": {
            "repo": repo,
            "ref": ref,
            "commit": commit,
            "path": file,
            "image": image_name,
            "replicas": replica_count,
            "other_overlays": [{"path": f, "image_tag": t} for f, t, _ in declared[1:]],
        },
    }


async def _gitops_overlays(
    path: Path, commit: str, environment: str, settings: Settings
) -> list[tuple[str, dict[str, str], dict[str, int]]]:
    from .git_ops import _TRUNCATION_MARKER, run_git

    code, out, err = await run_git(
        path, "ls-tree", "-rz", "--name-only", commit, "--", f"environments/{environment}/",
        settings=settings, max_output=2_000_000,
    )
    if code or out.endswith(_TRUNCATION_MARKER):
        raise SourceError("GIT_LS_TREE_FAILED", err.strip() or "GitOps overlay listing truncated")
    overlays = []
    for file in out.split("\0"):
        if file.rsplit("/", 1)[-1] not in ("kustomization.yaml", "kustomization.yml", "Kustomization"):
            continue
        code, text, err = await run_git(path, "show", f"{commit}:{file}", settings=settings, max_output=200_000)
        if code != 0:
            raise SourceError("GIT_SHOW_FAILED", err.strip())
        if not text.endswith(_TRUNCATION_MARKER):
            data = _load_kustomization(text)
            images = _kustomize_images(data)
            if images:
                overlays.append((file, images, _kustomize_replicas(data)))
    return overlays


class _KustomizationLoader(yaml.SafeLoader):
    # Image tags are text. Keep SafeLoader semantics for other fields, including replica counts.
    _IMAGE_SCALAR_TAGS = {f"tag:yaml.org,2002:{kind}" for kind in ("bool", "int", "float", "timestamp")}

    def compose_node(self, parent, index):
        node = super().compose_node(parent, index)
        if (
            isinstance(index, yaml.ScalarNode)
            and index.value == "newTag"
            and isinstance(node, yaml.ScalarNode)
            and node.tag in self._IMAGE_SCALAR_TAGS
        ):
            return yaml.ScalarNode(self.DEFAULT_SCALAR_TAG, node.value, node.start_mark, node.end_mark)
        return node


def _load_kustomization(text: str) -> dict[str, Any]:
    try:
        data = yaml.load(text, Loader=_KustomizationLoader)
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _kustomize_items(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    items = data.get(key)
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)]


def _kustomize_images(data: dict[str, Any]) -> dict[str, str]:
    return {
        item["name"]: item["newTag"]
        for item in _kustomize_items(data, "images")
        if isinstance(item.get("newTag"), str)
    }


def _kustomize_replicas(data: dict[str, Any]) -> dict[str, int]:
    result = {}
    for item in _kustomize_items(data, "replicas"):
        count = item.get("count")
        if type(count) is int or (isinstance(count, str) and count.isascii() and count.isdecimal() and len(count) < 20):
            result[item["name"]] = int(count)
    return result


def _declared_replicas(replicas: dict[str, int], deployment: str, file: str) -> Optional[int]:
    """Replica count the overlay declares for the deployment, or None if unknown."""
    if not replicas:
        return None
    overlay = file.split("/")[-2] if "/" in file else ""
    for name in (deployment, deployment.removeprefix("dify-"), overlay):
        if name in replicas:
            return replicas[name]
    return replicas[next(iter(replicas))] if len(replicas) == 1 else None


async def _first_runtime_image(
    deployment_names: list[str],
    environment: str,
    settings: Settings,
) -> tuple[str, Optional[dict[str, Any]], bool]:
    environment = ANY_ENVIRONMENT if _is_any_environment(environment) else environment
    for name in deployment_names:
        if not _KUBERNETES_DEPLOYMENT_RE.fullmatch(name):
            raise RuntimeRefUnavailable(f"invalid Kubernetes deployment name: {name!r}")
    keys = _image_cache_keys(deployment_names, environment, settings)
    cache = _cache()
    ttl = settings.runtime_cache_ttl_seconds
    for key in keys:
        entry = cache.read(key, ttl)
        if entry is None:
            break
        if entry[1] is not None:
            return key[-1], entry[1], False

    async def load(missing: list[tuple]) -> dict[tuple, Any]:
        names = [key[-1] for key in missing]
        rows = await _signoz_query(
            _runtime_sql(names, environment), settings.runtime_hours, settings,
            f"deployments {', '.join(names)}",
        )
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            name = row.get("deployment")
            if isinstance(name, str):
                grouped[name].append(row)
        return {key: _select_primary_image(grouped[key[-1]]) for key in missing}

    try:
        images = await cache.get_many(keys, ttl, load)
    except SourceError as exc:
        if exc.code != "RUNTIME_TELEMETRY_FAILED":
            raise
        name, image = _stale_runtime_image(keys)
        if image is not None:
            return name, image, True
        raise
    for key in keys:
        if images[key] is not None:
            return key[-1], images[key], False
    return "", None, False


def _image_cache_keys(deployments: list[str], environment: str, settings: Settings) -> list[tuple]:
    scope = _telemetry_scope(settings, settings.runtime_hours)
    return [("image", scope, environment, name) for name in deployments]


def _stale_runtime_image(keys: list[tuple]) -> tuple[str, Optional[dict[str, Any]]]:
    cache = _cache()
    for key in keys:
        entry = cache.read(key, _STALE_SECONDS)
        if entry is not None and entry[1] is not None:
            return key[-1], entry[1]
    return "", None


def _runtime_deployment_candidates(
    *,
    repo: str,
    deployment: Optional[str],
    settings: Settings,
) -> list[str]:
    if deployment:
        return [deployment]
    return configured_deployments(settings, repo)


def configured_deployments(settings: Settings, repo: str) -> list[str]:
    configured = settings.runtime_deployments.get(repo)
    if not isinstance(configured, str):
        return []
    return list(
        dict.fromkeys(name.strip() for name in configured.split(",") if name.strip())
    )


def extract_base_version(tag: str) -> str:
    m = _BASE_VERSION_RE.search(tag or "")
    return m.group(1) if m else ""


def _is_any_environment(environment: Optional[str]) -> bool:
    return (environment or "").strip().lower() in (ANY_ENVIRONMENT, "*")


def _validate_environment(environment: str) -> None:
    if _is_any_environment(environment):
        return
    if not _ENVIRONMENT_RE.fullmatch(environment or ""):
        raise RuntimeRefUnavailable(f"invalid deployment environment: {environment!r}")


def _builder_query(sql: str, hours: int) -> dict[str, Any]:
    # The native MCP takes milliseconds, while the log table stores nanoseconds.
    end = time.time_ns() // 1_000_000
    start = end - hours * 3_600_000
    query = sql.format(start_ns=start * 1_000_000, end_ns=end * 1_000_000)
    return {
        "schemaVersion": "v1",
        "start": start,
        "end": end,
        "requestType": "scalar",
        "compositeQuery": {"queries": [{
            "type": "clickhouse_sql",
            "spec": {"name": "A", "query": query, "disabled": False},
        }]},
        "formatOptions": {"formatTableResultForUI": False, "fillGaps": False},
        "variables": {},
    }


def _signoz_rows(payload: dict[str, Any], label: str) -> list[dict[str, Any]]:
    try:
        if "error" in payload:
            raise _runtime_telemetry_error(label, "SigNoz MCP request failed")
        result = payload["result"]
        if result.get("isError"):
            detail = result.get("structuredContent")
            if isinstance(detail, dict) and detail.get("status") in (401, 403):
                raise _runtime_telemetry_error(label, "SigNoz tool access denied")
            raise _runtime_telemetry_error(label, "SigNoz tool query failed")
        data = result.get("structuredContent")
        if data is None:
            data = json.loads(result["content"][0]["text"])
        if data["status"] != "success" or data["data"]["type"] != "scalar":
            raise ValueError
        (table,) = data["data"]["data"]["results"]
        columns = [column["name"] for column in table["columns"]]
        expected = {"deployment", "environment", "image_tag", "log_count", "latest_ts"}
        if table["queryName"] != "A" or len(columns) != len(expected) or set(columns) != expected:
            raise ValueError
        if not isinstance(table["data"], list):
            raise ValueError
        rows = []
        for values in table["data"]:
            if not isinstance(values, list):
                raise ValueError
            row = dict(zip(columns, values, strict=True))
            if not all(isinstance(row[k], str) and row[k] for k in ("deployment", "image_tag")):
                raise ValueError
            if not isinstance(row["environment"], str) or any(
                not str(row[k]).isdecimal() for k in ("latest_ts", "log_count")
            ):
                raise ValueError
            rows.append(row)
        return rows
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        # Never propagate query text, log data or upstream error bodies to callers.
        raise _runtime_telemetry_error(label, "Invalid SigNoz query response") from None


async def _signoz_query(
    sql: str,
    hours: int,
    settings: Settings,
    label: str,
) -> list[dict[str, Any]]:
    endpoint = _mcp_endpoint(settings.signoz_mcp_url)
    if not endpoint:
        raise _runtime_telemetry_error(label, "SigNoz MCP URL is not configured")
    api_key = settings.signoz_api_key.strip()
    if not api_key or not api_key.isascii() or not api_key.isprintable():
        raise _runtime_telemetry_error(label, "SigNoz API key is missing or invalid")
    if not endpoint.startswith("https://"):
        raise _runtime_telemetry_error(label, "SigNoz MCP requires HTTPS")
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "signoz_execute_builder_query",
            "arguments": {"query": _builder_query(sql, hours)},
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "SIGNOZ-API-KEY": api_key,
    }
    try:
        async with asyncio.timeout(settings.signoz_mcp_timeout_seconds + 5):
            timeout = settings.signoz_mcp_timeout_seconds + 5
            client = _cache().client
            if client is None:
                async with httpx.AsyncClient() as temporary_client:
                    response = await temporary_client.post(endpoint, json=payload, headers=headers, timeout=timeout)
            else:
                response = await client.post(
                    endpoint, json=payload, headers=headers, timeout=timeout, follow_redirects=False
                )
    except (httpx.RequestError, httpx.InvalidURL, TimeoutError) as exc:
        raise _runtime_telemetry_error(label, f"SigNoz MCP request failed ({type(exc).__name__})") from exc
    if not response.is_success:
        raise _runtime_telemetry_error(label, f"SigNoz MCP returned HTTP {response.status_code}")
    try:
        data = _load_json_or_sse(response.text)
    except (json.JSONDecodeError, TypeError, ValueError) as e:
        raise _runtime_telemetry_error(label, "SigNoz MCP returned invalid JSON") from e
    return _signoz_rows(data, label)


def _runtime_telemetry_error(label: str, message: str) -> SourceError:
    return SourceError("RUNTIME_TELEMETRY_FAILED", f"{message} for {label}")


def _runtime_sql(deployments: list[str], environment: str) -> str:
    for deployment in deployments:
        if not _KUBERNETES_DEPLOYMENT_RE.fullmatch(deployment):
            raise RuntimeRefUnavailable(f"invalid Kubernetes deployment name: {deployment!r}")
    _validate_environment(environment)
    names = ", ".join(f"'{deployment}'" for deployment in deployments)
    environment_clause = ""
    if not _is_any_environment(environment):
        environment_clause = f"AND resources_string['deployment.environment'] = '{environment}' "
    return (
        "SELECT "
        "resources_string['k8s.deployment.name'] AS deployment, "
        "resources_string['container.image.tag'] AS image_tag, "
        "resources_string['deployment.environment'] AS environment, "
        "count() AS log_count, "
        "toString(max(timestamp)) AS latest_ts "
        "FROM signoz_logs.distributed_logs_v2 "
        "WHERE timestamp >= {start_ns} AND timestamp < {end_ns} "
        f"AND resources_string['k8s.deployment.name'] IN ({names}) "
        f"{environment_clause}"
        "AND resources_string['container.image.tag'] != '' "
        "GROUP BY deployment, image_tag, environment "
        "ORDER BY latest_ts DESC, log_count DESC "
        "LIMIT 5 BY deployment"
    )


def _deployments_sql(
    *,
    name_contains: Optional[str],
    environment: Optional[str],
    limit: int,
) -> str:
    clauses = [
        "timestamp >= {start_ns} AND timestamp < {end_ns}",
        "resources_string['k8s.deployment.name'] != ''",
        "resources_string['container.image.tag'] != ''",
    ]
    if name_contains:
        # Validated to [a-z0-9.-], so it cannot carry quotes or LIKE wildcards.
        clauses.append(f"resources_string['k8s.deployment.name'] LIKE '%{name_contains}%'")
    if environment and not _is_any_environment(environment):
        clauses.append(
            "resources_string['deployment.environment'] = "
            f"'{environment.replace(chr(39), chr(39) * 2)}'"
        )
    return (
        "SELECT "
        "resources_string['k8s.deployment.name'] AS deployment, "
        "resources_string['deployment.environment'] AS environment, "
        "resources_string['container.image.tag'] AS image_tag, "
        "count() AS log_count, "
        "toString(max(timestamp)) AS latest_ts "
        "FROM signoz_logs.distributed_logs_v2 "
        f"WHERE {' AND '.join(clauses)} "
        "GROUP BY deployment, environment, image_tag "
        "ORDER BY deployment ASC, environment ASC, latest_ts DESC "
        f"LIMIT {int(limit)}"
    )


async def list_runtime_deployments(
    *,
    settings: Settings,
    hours: Optional[int] = None,
    name_contains: Optional[str] = None,
    environment: Optional[str] = None,
    limit: int = 200,
) -> dict[str, Any]:
    hours = settings.runtime_hours if hours is None else hours
    if not 1 <= hours <= _MAX_RUNTIME_HOURS:
        raise SourceError("BAD_ARGUMENT", f"hours must be between 1 and {_MAX_RUNTIME_HOURS}")
    if not 1 <= limit <= _MAX_DEPLOYMENT_ROWS:
        raise SourceError("BAD_ARGUMENT", f"limit must be between 1 and {_MAX_DEPLOYMENT_ROWS}")
    if name_contains is not None:
        name_contains = name_contains.strip().lower()
        if not _NAME_FILTER_RE.fullmatch(name_contains):
            raise SourceError(
                "BAD_ARGUMENT",
                "name_contains may only contain lowercase letters, digits, '.' and '-' (max 63)",
            )
    if environment is not None and not _is_any_environment(environment):
        if not _ENVIRONMENT_RE.fullmatch(environment):
            raise SourceError("BAD_ARGUMENT", f"invalid environment: {environment!r}")
    sql = _deployments_sql(name_contains=name_contains, environment=environment, limit=limit + 1)
    key = ("listing", _telemetry_scope(settings, hours), sql)
    cache = _cache()

    async def load(_keys: list[tuple]) -> dict[tuple, Any]:
        return {key: await _signoz_query(sql, hours, settings, "deployment listing")}

    source_warning = None
    try:
        rows = (await cache.get_many([key], settings.runtime_cache_ttl_seconds, load))[key]
    except SourceError as exc:
        entry = cache.read(key, _STALE_SECONDS)
        if exc.code != "RUNTIME_TELEMETRY_FAILED" or entry is None:
            raise
        rows = entry[1]
        source_warning = "SigNoz query failed; used cached telemetry up to 1 hour old"
    truncated = len(rows) > limit
    rows = rows[:limit]

    configured: dict[str, list[str]] = {}
    deployment_repos: dict[str, list[str]] = {}
    for repo in settings.runtime_deployments:
        names = configured_deployments(settings, repo)
        configured[repo] = names
        for name in names:
            deployment_repos.setdefault(name, []).append(repo)
    for repo, prefixes in settings.runtime_path_deployments.items():
        for name in prefixes.values():
            if repo not in deployment_repos.setdefault(name, []):
                deployment_repos[name].append(repo)
    # Default deployments only: component deployments (cronjobs, workers) may
    # legitimately log rarely, so they are mapped back to repos but not reported.
    expected = set(deployment_repos)
    for repo, names in settings.repo_component_deployments.items():
        for name in names:
            if repo not in deployment_repos.setdefault(name, []):
                deployment_repos[name].append(repo)

    items: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("deployment") or "")
        latest = row.get("latest_ts")
        item = {
            "deployment": name,
            "environment": str(row.get("environment") or ""),
            "image_tag": str(row.get("image_tag") or ""),
            "log_count": _coerce_int(row.get("log_count")),
            "latest_ts": latest,
            "latest_at": _timestamp_to_iso(latest),
            "repos": deployment_repos.get(name, []),
        }
        items.append(item)
    seen = {item["deployment"] for item in items}
    # Only deployments the query could have returned: those matching name_contains.
    # When the listing was truncated, absence proves nothing.
    considered = [name for name in expected if not name_contains or name_contains in name]
    without_logs = None if truncated else sorted(name for name in considered if name not in seen)
    return {
        "hours": hours,
        "environment": environment or "any",
        "name_contains": name_contains,
        "deployments": items,
        "returned": len(items),
        "truncated": truncated,
        "configured_repo_deployments": configured,
        "configured_path_deployments": settings.runtime_path_deployments,
        "deployment_repos": deployment_repos,
        "configured_without_logs": without_logs,
        **({"source_warning": source_warning} if source_warning else {}),
    }


def _timestamp_to_iso(value: Any) -> Optional[str]:
    number = _coerce_float(value)
    if number <= 0:
        return None
    for divisor in (1e9, 1e6, 1e3, 1.0):
        seconds = number / divisor
        if seconds < 1e11:
            break
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _select_primary_image(rows: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    first_seen: Optional[dict[str, Any]] = None
    for index, row in enumerate(rows):
        tag = (row or {}).get("image_tag")
        if not tag:
            continue
        image = {"image_tag": str(tag), "environment": str(row.get("environment") or "")}
        first_seen = first_seen or image
        candidates.append((
            _coerce_int(row.get("latest_ts")),
            _coerce_int(row.get("log_count")),
            -index,
            image,
        ))
    if not candidates:
        return first_seen
    candidates.sort(key=lambda item: item[:3], reverse=True)
    return candidates[0][3]


def _select_primary_image_tag(rows: list[dict[str, Any]]) -> Optional[str]:
    image = _select_primary_image(rows)
    return image["image_tag"] if image else None


def _coerce_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _coerce_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _mcp_endpoint(url: str) -> str:
    base = (url or "").rstrip("/")
    if not base:
        return ""
    return base if base.endswith("/mcp") else f"{base}/mcp"


def _load_json_or_sse(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("{"):
        return json.loads(stripped)
    chunks: list[str] = []
    for line in stripped.splitlines():
        if line.startswith("data:"):
            chunks.append(line.split(":", 1)[1].strip())
    if not chunks:
        return {}
    return json.loads("\n".join(chunks))


_PATHSPEC_META = "*?[\\"


def select_path_deployment(
    settings: Settings,
    repo: str,
    path: Optional[str],
    *,
    is_pattern: bool = False,
) -> dict[str, Any]:
    """Decide which runtime deployment a path (or pathspec glob) belongs to.

    Returns {"kind": "match", "deployment", "prefix"} when every path it can
    name lives under a configured prefix, {"kind": "spans", "prefixes": {...}}
    when it may cover both a prefix and the rest of the repo, else {"kind": "none"}.
    """
    prefixes = settings.runtime_path_deployments.get(repo) or {}
    if not prefixes:
        return {"kind": "none"}
    value = (path or "").strip()
    while value.startswith("./"):
        value = value[2:]
    if is_pattern and value.startswith(":"):
        literal, complete = "", False  # pathspec magic: treat as unknown scope
    elif is_pattern:
        cut = next((index for index, char in enumerate(value) if char in _PATHSPEC_META), None)
        literal = value if cut is None else value[:cut]
        complete = cut is None
    else:
        literal, complete = value, True

    matched: list[tuple[str, str]] = []
    spanned: dict[str, str] = {}
    for prefix, deployment in prefixes.items():
        norm = prefix.rstrip("/") + "/"
        if literal.startswith(norm) or (complete and literal and literal.rstrip("/") + "/" == norm):
            matched.append((norm, deployment))
        elif norm.startswith(literal) and (is_pattern or not literal):
            spanned[norm] = deployment
    if matched:
        prefix, deployment = max(matched, key=lambda item: len(item[0]))
        return {"kind": "match", "deployment": deployment, "prefix": prefix}
    if spanned:
        return {"kind": "spans", "prefixes": spanned}
    return {"kind": "none"}
