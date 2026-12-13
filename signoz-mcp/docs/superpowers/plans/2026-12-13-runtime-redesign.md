# signoz-mcp 运行层重新设计 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `signoz-mcp` 的排队、超时、取消、失败处理和健康信号收进一个统一的调度器，并把并发和时长调高，工具和返回格式不变。

**Architecture:** 每次 `tools/call` 在入口处得到一个 `Deadline`；所有 SigNoz 查询经过 `QueryScheduler`（有上限的先进先出队列、执行名额、熔断时快速失败）；`UpstreamState` 汇总每次请求的结果，驱动熔断和就绪状态；后台 `Prober` 定时跑 `SELECT 1`；`/health` 只报告进程自身，`/ready` 报告 SigNoz；长调用由 `transport.respond` 切换为带心跳的事件流。`_QueryRuntime`（缓存与相同请求合并）留在 `app.py`，只把限流部分换成调度器。

**Tech Stack:** Python 3.12、FastAPI/Starlette、httpx、asyncio、pytest + pytest-asyncio（`asyncio_mode = "auto"`）、uv。不新增依赖。

**Spec:** `signoz-mcp/docs/superpowers/specs/2026-12-13-runtime-redesign-design.md`

## Global Constraints

- 只改 `signoz-mcp/` 目录。不改 `deploy/`、`.github/`、`source-mcp/`、`deploy/targets.json`。
- 不改工具列表、参数、描述、只读标注，不改返回内容的结构（`window`、`chunking`、`partial`、`suggestion`、`compaction`）。
- 不改缓存、相同请求合并、分段合并、日志精简、SQL 校验、鉴权的行为。
- 不新增依赖包，不动 `uv.lock`、`requirements.runtime.txt`、`Dockerfile`。
- 所有命令在 `signoz-mcp/` 下执行。测试命令：`uv run --locked pytest -q`。基线是 223 passed。
- 每个任务测试先行：先写失败的测试并看到它因预期原因失败，再写实现。
- 数值（都可由环境变量覆盖）：并发 8、排队上限 32、单条查询 90 秒、总预算 180 秒（事件流调用方）/ 50 秒（普通 JSON 调用方）、心跳 15 秒、分段并发 4、探测间隔 30 秒 / 失败后 5 秒 / 超时 5 秒、熔断阈值 3、不足 1 秒不发起查询、重试间隔 0.1 秒。
- 对外错误结构不变：`{"success": false, "code": ..., "error": ...}`。新增错误码只有 `SZ_BUSY`、`SZ_UNAVAILABLE`。
- `/health` 的请求路径上不能有任何对 SigNoz 的访问或等待。未配置 `SIGNOZ_API_KEY` 时 `/health` 必须返回 200 且 `ok` 为 `true`。
- 运行日志用 logger `signoz_mcp.runtime`（stderr）。审计日志（`signoz_mcp.audit`，stdout）格式只新增 `queue_ms`。
- 代码注释和标识符用英文，README 用中文，与仓库现状一致。
- 每个任务结束提交一次。分支 `claude/adoring-fermat-5bf9q8`。不合并、不部署、不提 PR，除非用户另行要求。

## Review Focus

设计文档隐含、但容易漏测的五种情况，每条都已落到对应任务的测试里：

1. 调用恰好在心跳时刻完成：结果必须恰好送达一次，不能丢，也不能卡住（Task 8）。
2. 调用方传来的 `progressToken` 不是字符串或整数（对象、布尔、`null`）：忽略它，不发进度通知，不报错（Task 8）。
3. 排队者在拿到名额的同一时刻被取消：名额必须交给下一个排队者，不能泄漏（Task 5）。
4. SigNoz 或 Cloudflare 返回 200 但内容是 HTML：记为 `rejected`（`SZ_BAD_JSON`），探测不算成功，熔断不打开（Task 3、Task 4）。
5. `SIGNOZ_MCP_QUEUE_LIMIT=0` 与 `SIGNOZ_MCP_BREAKER_FAILURES=0`：前者表示名额占满即拒绝，后者表示熔断永不打开（Task 5、Task 4）。

## File Structure

| 文件 | 职责 |
|---|---|
| `src/signoz_mcp/deadline.py`（新） | `Deadline`：一次调用的时间预算和排队耗时；`retry_once`：统一的重试规则 |
| `src/signoz_mcp/upstream.py`（新） | 结果分类、`UpstreamState`（熔断、就绪、状态日志）、`Prober`（后台探测循环） |
| `src/signoz_mcp/scheduler.py`（新） | `QueryScheduler`：名额、有上限的排队、截止时间、熔断快速失败 |
| `src/signoz_mcp/transport.py`（新） | `respond`：断开取消、JSON 或带心跳的事件流响应 |
| `src/signoz_mcp/sz_runner.py`（改） | 发请求、按分类映射错误码、`timeout` 请求头、记录结果、可选的 ClickHouse 限时 |
| `src/signoz_mcp/app.py`（改） | 生命周期装配、`_QueryRuntime` 接入调度器、`/health`、`/ready`、`tools/call` 入口 |
| `src/signoz_mcp/executor.py`（改） | 分段执行改用调用方的 `Deadline` |
| `src/signoz_mcp/settings.py`、`audit.py`（改） | 新配置项；审计行新增 `queue_ms` |
| `tests/fake_signoz.py`（新） | 可切换模式的假 SigNoz，测试内可导入，也可独立运行 |

---

### Task 1: 配置项与部署数值

**Files:**
- Modify: `src/signoz_mcp/settings.py`、`src/signoz_mcp/sz_runner.py`（仅改名引用）、`deploy/runtime.json`、`.env.example`
- Modify: `tests/test_executor.py`、`tests/test_app.py`
- Test: `tests/test_settings.py`（新）

**Interfaces:**
- Produces（`Settings` 字段，括号内为环境变量和默认值）：
  - 改默认值：`max_concurrent_runs`（8）、`timeout_seconds`（90.0）、`total_timeout_seconds`（180.0）、`chunk_concurrency`（4）
  - 新增：`queue_limit: int`（`SIGNOZ_MCP_QUEUE_LIMIT`，32，`ge=0`）、`plain_total_timeout_seconds: float`（`SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS`，50.0，`gt=0`）、`heartbeat_seconds: float`（`SIGNOZ_MCP_HEARTBEAT_SECONDS`，15.0，`gt=0`）、`probe_interval_seconds: float`（`SIGNOZ_MCP_PROBE_INTERVAL_SECONDS`，30.0，`gt=0`）、`probe_retry_seconds: float`（`SIGNOZ_MCP_PROBE_RETRY_SECONDS`，5.0，`gt=0`）、`probe_timeout_seconds: float`（`SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS`，5.0，`gt=0`）、`breaker_failures: int`（`SIGNOZ_MCP_BREAKER_FAILURES`，3，`ge=0`）、`server_side_limit: bool`（`SIGNOZ_MCP_SERVER_SIDE_LIMIT`，`False`）
  - 删除：`health_timeout_seconds`（由 `probe_timeout_seconds` 取代）

- [ ] **Step 1: 写失败的测试**

`tests/test_settings.py`：

```python
def test_defaults_match_the_design():
    s = Settings()
    assert (s.max_concurrent_runs, s.queue_limit, s.chunk_concurrency) == (8, 32, 4)
    assert (s.timeout_seconds, s.total_timeout_seconds, s.plain_total_timeout_seconds) == (90, 180, 50)
    assert (s.heartbeat_seconds, s.probe_interval_seconds, s.probe_retry_seconds, s.probe_timeout_seconds) == (15, 30, 5, 5)
    assert (s.breaker_failures, s.server_side_limit) == (3, False)
    assert not hasattr(s, "health_timeout_seconds")
```

`tests/test_executor.py`：把 `test_deployed_budgets_return_before_a_60s_proxy_timeout` 改名并改写为：

```python
def test_deployed_budgets_keep_plain_callers_under_the_60s_proxy_timeout():
    # env 的读取方式不变
    assert settings.plain_total_timeout_seconds < 60
    assert settings.heartbeat_seconds < 60
    assert (settings.max_concurrent_runs, settings.timeout_seconds, settings.total_timeout_seconds) == (8, 90, 180)
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_settings.py tests/test_executor.py::test_deployed_budgets_keep_plain_callers_under_the_60s_proxy_timeout`
Expected: 2 failed（字段不存在；`runtime.json` 仍是 4/45/50）。

- [ ] **Step 3: 实现**

- `settings.py`：按 Interfaces 增删改字段。
- `sz_runner.py`：`probe_sig_noz` 里的 `settings.health_timeout_seconds` 改为 `settings.probe_timeout_seconds`。
- `deploy/runtime.json`：`SIGNOZ_MCP_MAX_CONCURRENT_RUNS` 改 `"8"`，`SIGNOZ_MCP_TIMEOUT_SECONDS` 改 `"90"`，`SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS` 改 `"180"`。其余不动。
- `.env.example`：同步这三项和 `SIGNOZ_MCP_CHUNK_CONCURRENCY=4`，并补上新增变量及默认值。
- `tests/test_app.py`：`test_chunk_history_is_singleflight_cached_and_expires` 里的 `<= 35` 改为 `<= 90`；`test_health_runs_select_1_through_the_shared_client` 里的超时断言改为 `{"connect": 5, "read": 5, "write": 5, "pool": 5}`（该测试在 Task 7 被替换）。

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 224 passed。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/settings.py src/signoz_mcp/sz_runner.py deploy/runtime.json .env.example tests/test_settings.py tests/test_executor.py tests/test_app.py
git commit -m "feat(signoz-mcp): 运行层新配置项，并发和时长默认值调高"
```

---

### Task 2: `Deadline` 与统一重试

**Files:**
- Create: `src/signoz_mcp/deadline.py`
- Test: `tests/test_deadline.py`

**Interfaces:**
- Produces:

```python
RETRY_BACKOFF_SECONDS = 0.1

class Deadline:
    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None: ...
    seconds: float          # the budget the call started with
    queue_seconds: float    # total time this call's queries waited for a slot; starts at 0.0
    @property
    def remaining(self) -> float: ...   # never negative
    @property
    def expired(self) -> bool: ...
    def timeout(self, cap: float) -> float: ...   # min(cap, remaining)

async def retry_once(
    attempt: Callable[[], Awaitable[dict[str, Any]]], deadline: Deadline,
) -> dict[str, Any]: ...
```

- `retry_once`：`attempt()` 的结果带 `"retryable": True` 且 `deadline.remaining > RETRY_BACKOFF_SECONDS` 时，等待 `RETRY_BACKOFF_SECONDS` 后再调用一次并返回第二次的结果；其余情况返回第一次的结果。

- [ ] **Step 1: 写失败的测试**

```python
def test_deadline_counts_down_and_never_goes_negative():
    now = [100.0]
    d = Deadline(10, clock=lambda: now[0])
    assert (d.seconds, d.remaining, d.expired, d.queue_seconds) == (10, 10, False, 0.0)
    now[0] = 104
    assert (d.remaining, d.timeout(90), d.timeout(2)) == (6, 6, 2)
    now[0] = 111
    assert (d.remaining, d.expired, d.timeout(90)) == (0, True, 0)

async def test_retry_once_retries_a_retryable_failure_when_time_remains():
    # attempt: 第一次 {"success": False, "retryable": True}，第二次 {"success": True}
    assert result == {"success": True} and calls == 2

@pytest.mark.parametrize(("first", "budget"), [
    ({"success": False, "code": "SZ_BUSY"}, 5),       # not retryable
    ({"success": False, "retryable": True}, 0.05),    # no time left for the backoff
])
async def test_retry_once_returns_the_first_result_otherwise(first, budget):
    assert result == first and calls == 1
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_deadline.py`
Expected: 收集阶段报 `ModuleNotFoundError: signoz_mcp.deadline`。

- [ ] **Step 3: 实现 `deadline.py`**

- [ ] **Step 4: 运行确认通过**

Run: `uv run --locked pytest -q tests/test_deadline.py`
Expected: 4 passed。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/deadline.py tests/test_deadline.py
git commit -m "feat(signoz-mcp): 调用级截止时间和统一重试规则"
```

---

### Task 3: 上游结果分类、错误码映射、`timeout` 请求头

**Files:**
- Create: `src/signoz_mcp/upstream.py`
- Modify: `src/signoz_mcp/sz_runner.py`
- Test: `tests/test_upstream.py`（新）、`tests/test_sz_runner.py`

**Interfaces:**
- Produces（`upstream.py`）：

```python
Kind = Literal["ok", "rejected", "timeout", "pool_timeout", "unreachable", "gateway"]

def classify_response(response: httpx.Response) -> Kind: ...
def classify_exception(exc: BaseException) -> Kind: ...
```

- `classify_response` 的判定顺序：
  1. 响应体是 JSON 对象且 `status == "error"`（任何状态码）：`errorType` 为 `"timeout"` 或 `"canceled"` 记 `timeout`，否则记 `rejected`。
  2. 状态码 504、524、408：`timeout`。
  3. 2xx：响应体是 JSON 对象记 `ok`，否则记 `rejected`。
  4. 其他 4xx：`rejected`。
  5. 其余（3xx、5xx）：`gateway`。
- `classify_exception`：`httpx.PoolTimeout` → `pool_timeout`；`TimeoutError`、其他 `httpx.TimeoutException` → `timeout`；其他 `httpx.RequestError` → `unreachable`。
- `query_sig_noz` 的对外映射（未列出的保持现有文案）：

| 情况 | `code` | `error` | `retryable` |
|---|---|---|---|
| HTTP 响应记为 `timeout` | `SZ_TIMEOUT` | `SigNoz timed out the query (HTTP {status})` | 无 |
| 非 2xx 记为 `rejected` | `SZ_NONZERO` | `HTTP {status} from SigNoz: {text[:1500]}` | 无 |
| `gateway` | `SZ_NONZERO` | `HTTP {status} from SigNoz: {text[:1500]}` | `True` |
| 2xx 但不是 JSON 对象 | `SZ_BAD_JSON` | 现有文案 | 无 |

- 每个 `query_range` 请求增加请求头 `timeout`，值为 `str(math.ceil(timeout))`。

- [ ] **Step 1: 写失败的测试**

`tests/test_upstream.py`：

```python
@pytest.mark.parametrize(("status", "body", "kind"), [
    (200, {"data": {"result": []}}, "ok"),
    (200, {"status": "success", "data": {}}, "ok"),
    (200, {"status": "error", "errorType": "bad_data", "error": "x"}, "rejected"),
    (200, "<html>challenge</html>", "rejected"),          # Review Focus 4
    (400, {"status": "error", "errorType": "bad_data", "error": "syntax"}, "rejected"),
    (500, {"status": "error", "errorType": "internal", "error": "memory limit"}, "rejected"),
    (503, {"status": "error", "errorType": "timeout", "error": "deadline"}, "timeout"),
    (500, {"status": "error", "errorType": "canceled", "error": "ctx"}, "timeout"),
    (504, "<html>gateway timeout</html>", "timeout"),
    (524, "", "timeout"),
    (408, "", "timeout"),
    (401, "unauthorized", "rejected"),
    (429, "", "rejected"),
    (502, "<html>bad gateway</html>", "gateway"),
    (500, [1, 2], "gateway"),
    (522, "", "gateway"),
    (302, "", "gateway"),
])
def test_classify_response(status, body, kind): ...   # body 为 str 时用 text=，否则用 json=

@pytest.mark.parametrize(("exc", "kind"), [
    (httpx.PoolTimeout("p"), "pool_timeout"), (httpx.ReadTimeout("r"), "timeout"),
    (httpx.ConnectTimeout("c"), "timeout"), (TimeoutError(), "timeout"),
    (httpx.ConnectError("c"), "unreachable"), (httpx.RemoteProtocolError("p"), "unreachable"),
])
def test_classify_exception(exc, kind): ...
```

`tests/test_sz_runner.py` 新增（沿用文件里的 `_signoz` 和 `SETTINGS`）：

```python
async def test_gateway_timeout_is_a_query_timeout_that_is_not_retried():
    # handler 返回 httpx.Response(504, text="<html>gateway timeout</html>")
    assert result["code"] == "SZ_TIMEOUT" and "504" in result["error"] and "retryable" not in result

async def test_signoz_error_body_on_5xx_is_not_a_gateway_failure():
    # 500 + {"status": "error", "errorType": "internal", "error": "Memory limit exceeded"}
    assert result["code"] == "SZ_NONZERO" and "Memory limit exceeded" in result["error"]
    assert "retryable" not in result

async def test_html_with_status_200_is_bad_json():      # Review Focus 4
    assert result["code"] == "SZ_BAD_JSON"

@pytest.mark.parametrize(("timeout", "header"), [(8, "8"), (8.2, "9")])
async def test_query_requests_carry_the_timeout_header(timeout, header):
    assert request.headers["timeout"] == header
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_upstream.py tests/test_sz_runner.py`
Expected: `test_upstream.py` 收集失败（模块不存在）；`test_sz_runner.py` 新增测试中除 `test_html_with_status_200_is_bad_json` 外都失败。

- [ ] **Step 3: 实现**

`upstream.py` 写两个分类函数。`sz_runner.query_sig_noz` 改为先分类再按上表映射，并加上 `timeout` 请求头。现有的 `client.record(http, timed_out=...)` 调用保持原样：客户端超时和连接池超时记 `True`，收到任何 HTTP 响应记 `False`。

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 全部通过。已有的 `test_run_sz_reports_http_failures`（403 不重试、502 重试）必须仍然通过。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/upstream.py src/signoz_mcp/sz_runner.py tests/test_upstream.py tests/test_sz_runner.py
git commit -m "feat(signoz-mcp): 按应答方分类上游结果，查询带 timeout 请求头"
```

---

### Task 4: `UpstreamState`：熔断、就绪、状态日志

**Files:**
- Modify: `src/signoz_mcp/upstream.py`、`src/signoz_mcp/sz_runner.py`
- Test: `tests/test_upstream.py`、`tests/test_sz_runner.py`

**Interfaces:**
- Consumes: `Kind`、`classify_response`、`classify_exception`（Task 3）。
- Produces（`upstream.py`）：

```python
class UpstreamState:
    def __init__(self, *, breaker_failures: int = 3, clock: Callable[[], float] = time.monotonic) -> None: ...
    def record_query(self, kind: Kind, *, connect_timeout: bool = False) -> None: ...
    def record_probe(self, kind: Kind, *, code: str | None = None, error: str | None = None) -> None: ...
    def subscribe(self, listener: Callable[[bool], None]) -> None: ...   # True when the breaker opens, False when it closes
    @property
    def breaker_open(self) -> bool: ...
    @property
    def ready(self) -> bool: ...           # the last probe was "ok"
    @property
    def probe_failing(self) -> bool: ...   # a probe has run and the last one was not "ok"
    def unavailable_error(self) -> str: ...
    def snapshot(self) -> dict[str, Any]: ...
```

- 规则：
  - 计入连续失败：探测的 `timeout`、`pool_timeout`、`unreachable`、`gateway`；查询的 `unreachable`、`gateway`、`pool_timeout`，以及 `connect_timeout=True` 的 `timeout`。
  - 查询的其他 `timeout`：不计入，也不清零。
  - 任何 `ok` 或 `rejected`（探测或查询）：清零；熔断若打开则关闭。
  - 连续计入达到 `breaker_failures` 时打开；`breaker_failures == 0` 时永不打开。
  - `unavailable_error()`：`SigNoz is unavailable (circuit open after {n} consecutive failures); last failure: {描述}`，描述取最近一次计入的失败（探测用其 `error`，查询用其 `kind`）。
  - `snapshot()`：`{"signoz": "starting" | "ok" | "failing", "breaker": "closed" | "open", "probe": None | {"kind", "code", "error", "age_seconds"}}`。
  - 日志（`signoz_mcp.runtime`，WARNING）：探测由成功或未知转为失败时一行，含 `kind`、`code`、`error`；持续失败不重复；恢复时一行，含中断秒数；熔断打开、关闭各一行。
- Produces（`sz_runner.py`，新增可选参数，默认值保持旧行为）：
  - `query_sig_noz(..., state: UpstreamState | None = None, probe: bool = False)`
  - `run_sz(args, settings, *, client, timeout=None, state: UpstreamState | None = None)`
  - `probe_sig_noz(settings, *, client, state: UpstreamState | None = None)`，内部以 `probe=True` 调用。
  - 探测调用 `state.record_probe(kind, code=..., error=...)`，查询调用 `state.record_query(kind, connect_timeout=...)`。未配置 `SIGNOZ_API_KEY` 时不记录。

- [ ] **Step 1: 写失败的测试**

`tests/test_upstream.py`：

```python
def test_breaker_opens_after_three_counted_failures_and_notifies():
    state = UpstreamState(breaker_failures=3); events = []; state.subscribe(events.append)
    state.record_query("unreachable"); state.record_query("gateway")
    assert not state.breaker_open
    state.record_probe("timeout", code="SZ_TIMEOUT", error="sz timed out after 5s")
    assert state.breaker_open and events == [True]
    assert "sz timed out after 5s" in state.unavailable_error()

def test_query_read_timeouts_neither_count_nor_reset():
    # unreachable, unreachable, timeout → 未打开；再 gateway → 打开
    # 另起一个 state：timeout ×5 → 未打开；timeout(connect_timeout=True) ×3 → 打开

@pytest.mark.parametrize("record", ["record_query", "record_probe"])
@pytest.mark.parametrize("kind", ["ok", "rejected"])
def test_any_response_closes_the_breaker(record, kind):
    assert not state.breaker_open and events == [True, False]
    # 之后再记 2 次 unreachable 仍未打开（计数已清零）

def test_breaker_can_be_disabled():                      # Review Focus 5
    # breaker_failures=0，记 10 次 unreachable
    assert not state.breaker_open

def test_ready_follows_the_last_probe():
    assert (state.ready, state.probe_failing, state.snapshot()["signoz"]) == (False, False, "starting")
    state.record_probe("ok")
    assert (state.ready, state.snapshot()["signoz"]) == (True, "ok")
    state.record_probe("rejected", code="SZ_BAD_JSON", error="invalid")   # Review Focus 4
    assert (state.ready, state.probe_failing, state.breaker_open) == (False, True, False)
    assert state.snapshot()["probe"]["code"] == "SZ_BAD_JSON"

def test_probe_transitions_are_logged_once(caplog):
    # 假时钟：失败、失败、（前进 42 秒）成功
    # WARNING 共 2 行：第一行含 "SZ_TIMEOUT" 和 error 文本；第二行含 "recovered" 和 "42"
```

`tests/test_sz_runner.py`：

```python
async def test_query_outcomes_reach_the_upstream_state():
    # handler 恒返回 502；run_sz(["services"], SETTINGS, client=client, state=state) 三次
    assert state.breaker_open

async def test_probe_outcome_sets_readiness():
    # handler 返回 200 {"data": {"result": []}}
    assert state.ready
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_upstream.py tests/test_sz_runner.py`
Expected: 新增测试因 `UpstreamState` 不存在、`state` 参数不存在而失败。

- [ ] **Step 3: 实现 `UpstreamState`，并在 `query_sig_noz` 里记录结果**

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 全部通过。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/upstream.py src/signoz_mcp/sz_runner.py tests/test_upstream.py tests/test_sz_runner.py
git commit -m "feat(signoz-mcp): 上游状态机（熔断、就绪、状态日志）"
```

---

### Task 5: `QueryScheduler`

**Files:**
- Create: `src/signoz_mcp/scheduler.py`
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `Deadline`（Task 2）、`UpstreamState.breaker_open` / `subscribe` / `unavailable_error`（Task 4）。
- Produces:

```python
class QueryScheduler:
    def __init__(
        self, *, max_running: int, queue_limit: int, state: UpstreamState | None = None,
        min_start_seconds: float = 1.0, clock: Callable[[], float] = time.monotonic,
    ) -> None: ...
    async def run(
        self, job: Callable[[float], Awaitable[dict[str, Any]]], deadline: Deadline, *, query_timeout: float,
    ) -> dict[str, Any]: ...
    @property
    def running(self) -> int: ...
    @property
    def queued(self) -> int: ...
    busy_rejections: int
```

- `run` 按以下顺序处理，失败结果都是 `{"success": False, "code": ..., "error": ...}`：
  1. 熔断已打开 → `SZ_UNAVAILABLE`，`error` 为 `state.unavailable_error()`。
  2. `deadline.remaining < min_start_seconds` → `SZ_TOTAL_TIMEOUT`，`error` 为 `No time left to query SigNoz`。
  3. 有空名额 → 调用 `job(deadline.timeout(query_timeout))` 并返回其结果。
  4. 排队数已达 `queue_limit` → `SZ_BUSY`，`error` 为 `signoz-mcp is busy: {running} queries running, {queued} waiting; retry shortly`；`busy_rejections` 加一；用 `signoz_mcp.runtime` 记一行 WARNING，每 10 秒最多一行并带期间的拒绝次数。
  5. 否则先进先出排队，直到以下之一发生：
     - 拿到名额：把等待秒数加到 `deadline.queue_seconds`；剩余时间不足 `min_start_seconds` 则归还名额并返回 `SZ_TOTAL_TIMEOUT`，否则执行 `job`。
     - 截止时间到 → `SZ_TOTAL_TIMEOUT`。
     - 熔断打开 → `SZ_UNAVAILABLE`。
     - 被取消 → 离开队列并向上抛出 `CancelledError`。
- 不变量：`job` 结束、抛异常或被取消都归还名额；归还的名额交给队首；被取消或超时的等待者如果已被授予名额，要把名额转给下一个等待者。

- [ ] **Step 1: 写失败的测试**

`tests/test_scheduler.py`（除特别说明外用 `min_start_seconds=0`，用 `asyncio.Event` 控制 `job` 何时结束）：

```python
async def test_runs_up_to_max_running_and_queues_the_rest_in_order():
    # max_running=2, queue_limit=8，提交 a..e：先 running==2、queued==3；逐个放行后启动顺序为 a,b,c,d,e

async def test_job_timeout_is_the_smaller_of_the_query_cap_and_the_remaining_budget():
    # Deadline(5), query_timeout=90 → 4.5 < t <= 5；Deadline(500) → t == 90

async def test_full_queue_is_rejected_immediately_with_sz_busy():
    # max_running=1, queue_limit=1；第三个提交在 0.1 秒内返回
    assert result["code"] == "SZ_BUSY" and scheduler.busy_rejections == 1

async def test_queue_limit_zero_rejects_as_soon_as_all_slots_are_busy():      # Review Focus 5
    assert result["code"] == "SZ_BUSY"

async def test_waiting_until_the_deadline_returns_total_timeout():
    # Deadline(0.2)，名额一直被占
    assert result["code"] == "SZ_TOTAL_TIMEOUT" and scheduler.queued == 0 and not job_called

async def test_queue_wait_is_charged_to_the_deadline():
    # 排队约 0.2 秒后拿到名额
    assert 0.15 < deadline.queue_seconds < 0.5 and job_timeout < deadline.seconds - 0.15

async def test_does_not_start_a_query_with_less_than_min_start_left():
    # min_start_seconds=1.0, Deadline(0.5)
    assert result["code"] == "SZ_TOTAL_TIMEOUT" and not job_called

async def test_cancelled_waiter_leaves_the_queue_without_leaking_a_slot():
    # 取消排队中的任务后：queued 减一；放行运行中的任务后下一个等待者启动；最后 running == 0

async def test_cancelling_a_waiter_as_its_slot_is_granted_passes_the_slot_on():   # Review Focus 3
    # 放行运行中的任务后，在同一轮事件循环里取消队首；第二个等待者必须启动；最后 running == 0

async def test_cancelled_running_job_releases_its_slot():
    assert scheduler.running == 0

async def test_open_breaker_rejects_new_and_waiting_queries_but_not_running_ones():
    # 一个在运行、一个在排队；state 记 3 次 unreachable
    # 排队者返回 SZ_UNAVAILABLE；新提交立即返回 SZ_UNAVAILABLE；运行中的任务放行后正常返回成功
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_scheduler.py`
Expected: 收集失败（模块不存在）。

- [ ] **Step 3: 实现 `scheduler.py`**

等待者用 future 放进 `collections.deque`；归还名额时直接把名额交给队首未完成的 future，不要先减计数再让等待者去抢。

- [ ] **Step 4: 运行确认通过，并重复 5 次确认无时序抖动**

Run: `for i in 1 2 3 4 5; do uv run --locked pytest -q tests/test_scheduler.py | tail -1; done`
Expected: 每次 `11 passed`。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/scheduler.py tests/test_scheduler.py
git commit -m "feat(signoz-mcp): 查询调度器（有上限的排队、截止时间、熔断快速失败）"
```

---

### Task 6: 运行时接入调度器，执行器改用调用方的截止时间

**Files:**
- Modify: `src/signoz_mcp/app.py`、`src/signoz_mcp/executor.py`
- Test: `tests/test_app.py`、`tests/test_executor.py`

**Interfaces:**
- Consumes: `Deadline`、`retry_once`（Task 2）；`UpstreamState`（Task 4）；`QueryScheduler`（Task 5）；`run_sz(..., state=)`（Task 4）。
- Produces（`app.py`）：

```python
class _QueryRuntime:
    client: RebuildingClient | None
    state: UpstreamState                      # 默认 UpstreamState()
    def scheduler_for(self, settings: Settings) -> QueryScheduler: ...
    async def run(
        self, args: Any, settings: Settings, *,
        deadline: Deadline | None = None, historical: bool = False,
        kind: Literal["raw", "tool", "piece"] = "raw",
    ) -> dict[str, Any]: ...
```

  - `scheduler_for`：按 `(max(1, settings.max_concurrent_runs), settings.queue_limit)` 懒创建并缓存，取代原来的 `limiters` 字典；生命周期结束时清空。
  - `deadline is None` 时用 `Deadline(settings.total_timeout_seconds)`。
  - `kind == "piece"` 且非 `historical`：不走缓存和相同请求合并（原来由 `remaining is not None` 判定）。其余情况行为同现在。
  - 实际查询：`scheduler.run(job, deadline, query_timeout=settings.timeout_seconds)`，其中 `job(timeout)` 调用 `run_sz(args, settings, client=self.client, timeout=timeout, state=self.state)`。
  - `kind == "piece"`：查询返回 `SZ_TIMEOUT` 且 `deadline.expired` 时，改写为 `SZ_TOTAL_TIMEOUT` 并带 `"retryable": True`（保留现有语义）。`raw` 和 `tool` 不改写。
  - `kind != "piece"`：整个“缓存 → 合并 → 调度”过程用 `retry_once` 包一层。
- Produces（`executor.py`）：

```python
async def execute_plan(
    plan, settings, *, run_single: Runner, run_chunk: ChunkRunner,
    now: datetime | None = None, deadline: Deadline | None = None,
) -> dict[str, Any]: ...
def single_query_suggestion(window: TimeWindow, settings: Settings, limit_seconds: float | None = None) -> dict[str, Any]: ...
```

  - `Runner`、`ChunkRunner` 协议不变。
  - `deadline is None` 时用 `Deadline(settings.total_timeout_seconds)`。分段路径用它取代自己算的 `started + budget`；传给 `run_chunk` 的 `remaining` 取 `deadline.remaining`。
  - `_run_piece` 内的重试改用 `retry_once`。
  - 文案里的总预算秒数取 `deadline.seconds`；`_chunk_suggestion` 的容量估算也用它。
  - 不分段路径遇到 `SZ_TIMEOUT` 时，调用 `single_query_suggestion(plan.window, settings, limit_seconds=min(settings.timeout_seconds, deadline.seconds))`；`limit_seconds` 为 `None` 时沿用 `settings.timeout_seconds`。
- `tools/call` 入口（本任务的过渡写法，Task 8 再按调用方区分）：每次调用创建 `deadline = Deadline(settings.plain_total_timeout_seconds)`，并这样接线：

```python
payload = await runtime.run(args, settings, deadline=deadline)                 # sz_run
payload = await execute_plan(
    plan, settings, deadline=deadline,
    run_single=lambda a, s: runtime.run(a, s, deadline=deadline, kind="tool"),
    run_chunk=lambda a, s, *, remaining, historical: runtime.run(
        a, s, deadline=deadline, historical=historical, kind="piece"),
)
```

- 生命周期：`runtime.state = UpstreamState(breaker_failures=settings.breaker_failures)`；连接池大小仍为 `max(1, settings.max_concurrent_runs) + 1`。

- [ ] **Step 1: 写失败的测试**

`tests/test_app.py`：

```python
# 改写 test_global_limiter_charges_queue_time_to_chunk_budget →
async def test_queue_time_is_charged_to_the_call_deadline():
    # max_concurrent_runs=1；第一个调用阻塞约 0.05 秒；第二个 deadline=Deadline(3), kind="piece"
    # fake run_sz 用 **kwargs 接收参数
    assert observed[0] == settings.timeout_seconds and 0 < observed[1] < 3
    assert deadline.queue_seconds > 0

async def test_single_calls_get_one_deadline_for_queue_and_query():
    # max_concurrent_runs=1, timeout_seconds=90；第一个阻塞 0.3 秒；第二个 deadline=Deadline(2)
    assert observed_timeout <= 1.75

async def test_single_call_that_never_starts_reports_total_timeout():
    # 名额一直被占，deadline=Deadline(0.2)，SIGNOZ_MCP_QUEUE_LIMIT=4
    assert result["code"] == "SZ_TOTAL_TIMEOUT"

@pytest.mark.parametrize(("kind", "code"), [("raw", "SZ_TIMEOUT"), ("tool", "SZ_TIMEOUT"), ("piece", "SZ_TOTAL_TIMEOUT")])
async def test_a_query_cut_by_the_deadline(kind, code):
    # deadline = Deadline(5, clock=fake)；fake run_sz 把假时钟拨过截止时间后
    # 返回 {"success": False, "code": "SZ_TIMEOUT", "error": "t"}，测试不需要真的等待
    assert result["code"] == code

async def test_single_calls_retry_a_connection_failure_once():
    # fake run_sz：第一次 {"success": False, "code": "SZ_NONZERO", "error": "x", "retryable": True}，第二次成功
    assert result["success"] and calls == 2

async def test_full_queue_reaches_the_caller_as_sz_busy(monkeypatch):
    # 经 /mcp：SIGNOZ_MCP_MAX_CONCURRENT_RUNS=1, SIGNOZ_MCP_QUEUE_LIMIT=0，两个并发的不同 sz_run 查询
    # fake run_sz 睡 0.1 秒，保证两个调用重叠
    assert sorted(codes, key=str) == ["SZ_BUSY", None]     # None 表示成功的那个
```

`test_source_mcp_query_contract_and_lifespan_pool` 里的 `assert max_connections == 5` 不用改：测试辅助函数 `_app` 把并发固定为 4。

`tests/test_executor.py`：

```python
async def test_chunked_execution_uses_the_callers_deadline():
    # settings 用默认的 total_timeout_seconds=180；execute_plan(..., deadline=Deadline(1))；run_chunk 睡 10 秒
    assert payload["code"] == "SZ_TOTAL_TIMEOUT" and "1s total budget" in payload["error"]
    assert elapsed < 3

async def test_single_timeout_suggestion_names_the_limit_that_applied():
    # run_single 返回 SZ_TIMEOUT；settings.timeout_seconds=90；deadline=Deadline(50)
    assert "50s query timeout" in payload["suggestion"]["message"]
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_app.py tests/test_executor.py`
Expected: 新增和改写的测试失败（`deadline`、`kind`、`limit_seconds` 参数不存在）。

- [ ] **Step 3: 实现**

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 全部通过。`test_executor.py` 里既有的 20 多处 `execute_plan(..., run_single=..., run_chunk=...)` 调用不需要改动；`test_transient_chunk_error_retries_once_with_less_time` 必须仍然通过。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/app.py src/signoz_mcp/executor.py tests/test_app.py tests/test_executor.py
git commit -m "feat(signoz-mcp): 所有查询经调度器执行，单次与分段共用一个截止时间"
```

---

### Task 7: 后台探测、`/health`、`/ready`

**Files:**
- Modify: `src/signoz_mcp/upstream.py`、`src/signoz_mcp/app.py`
- Test: `tests/test_upstream.py`、`tests/test_app.py`、`tests/test_audit.py`（仅注释）

**Interfaces:**
- Consumes: `UpstreamState`（Task 4）、`probe_sig_noz(settings, *, client, state)`（Task 4）、`QueryScheduler.running` / `queued`（Task 5）、`_QueryRuntime.scheduler_for`（Task 6）。
- Produces（`upstream.py`）：

```python
class Prober:
    def __init__(
        self, probe: Callable[[], Awaitable[Any]], state: UpstreamState, *,
        interval: float, retry_interval: float,
    ) -> None: ...
    def start(self) -> None: ...
    async def stop(self) -> None: ...
    task: asyncio.Task[None] | None               # the loop task; None before start()
    @property
    def stopped_unexpectedly(self) -> bool: ...   # the loop task ended without stop()
```

  - 循环：立即调用一次 `probe()`；之后等待 `retry_interval`（`state.probe_failing` 或 `state.breaker_open` 时）或 `interval`；等待期间熔断一旦打开就立即进入下一次探测。
  - `probe()` 抛出的 `Exception` 用 `signoz_mcp.runtime` 记 ERROR 后继续循环。
- Produces（`app.py`）：
  - 生命周期：配置了 `SIGNOZ_API_KEY` 时创建并启动 `Prober(lambda: probe_sig_noz(settings, client=client, state=runtime.state), runtime.state, interval=settings.probe_interval_seconds, retry_interval=settings.probe_retry_seconds)`，退出时 `stop()`。保存为 `runtime.prober`（未配置时为 `None`）。
  - `GET /health`：不做任何 `await`。
    - `runtime.client is None` → 503 `{"ok": false, "code": "NO_CLIENT", "error": "HTTP client is not running"}`
    - `runtime.prober` 存在且 `stopped_unexpectedly` → 503 `{"ok": false, "code": "PROBE_STOPPED", "error": "SigNoz probe loop stopped"}`
    - 否则 200 `{"ok": true, "signoz": ..., "breaker": ..., "running": N, "queued": N, "client_rebuilds": N}`。未配置 `SIGNOZ_API_KEY` 时 `signoz` 为 `"unconfigured"`，否则取 `state.snapshot()["signoz"]`。
  - `GET /ready`：
    - 未配置 → 503 `{"ok": false, "code": "NOT_CONFIGURED", ...}`
    - 尚无探测结果 → 503 `{"ok": false, "code": "STARTING", ...}`
    - `state.ready` → 200 `{"ok": true, ...}`
    - 否则 503 `{"ok": false, "code": <探测的 code>, "error": <探测的 error>, ...}`
    - 省略号处与 `/health` 的计数字段相同，并带 `"probe": state.snapshot()["probe"]`。

- [ ] **Step 1: 写失败的测试**

`tests/test_upstream.py`（`probe` 用计数的假协程，直接调用 `state.record_probe` 模拟结果）：

```python
async def test_prober_probes_immediately_then_at_the_interval():
    # interval=0.05：0.02 秒时 count == 1；0.13 秒时 count >= 3
async def test_prober_speeds_up_after_a_failed_probe():
    # interval=10, retry_interval=0.02，探测恒失败：0.2 秒内 count >= 4
async def test_prober_probes_at_once_when_the_breaker_opens():
    # interval=10，首次探测成功；随后 state.record_query("unreachable") 三次：0.1 秒内 count >= 2
async def test_prober_survives_a_probe_that_raises():
    # 第一次 raise RuntimeError("boom")：0.1 秒内 count >= 2 且 not prober.stopped_unexpectedly
async def test_stop_is_not_reported_as_unexpected():
    assert not prober.stopped_unexpectedly
```

`tests/test_app.py`：删除 PR #54 的 5 个 `/health` 测试（`test_health_runs_select_1_through_the_shared_client`、`test_health_returns_503_when_select_1_cannot_complete`、`test_failing_health_checks_rebuild_the_client`、`test_health_fails_when_the_http_client_is_not_running`、`test_health_skips_the_probe_without_signoz_credentials`，保留辅助函数 `_app_with_signoz`），换成下面这些。需要快速探测的测试用 `monkeypatch.setenv("SIGNOZ_MCP_PROBE_RETRY_SECONDS", "0.02")` 和 `SIGNOZ_MCP_PROBE_INTERVAL_SECONDS=0.05`。

```python
def test_health_stays_ok_and_instant_while_signoz_times_out(monkeypatch):
    # handler 恒抛 ReadTimeout；连续 5 次 GET /health
    assert all(r.status_code == 200 and r.json()["ok"] is True for r in responses)
    assert max(durations) < 0.2

def test_ready_reports_the_last_probe(monkeypatch):
    # handler 先返回成功：轮询到 /ready 为 200，body["ok"] is True，探测 SQL == "SELECT 1 AS ok"
    # 切换为抛 ReadTimeout：轮询到 /ready 为 503，body["code"] == "SZ_TIMEOUT"，body["error"] 非空

def test_probe_request_uses_the_probe_timeout(monkeypatch):
    assert probe.extensions["timeout"] == {"connect": 5, "read": 5, "write": 5, "pool": 5}

def test_failing_probes_rebuild_the_client(monkeypatch):
    # handler 前 3 次抛 PoolTimeout，之后成功：轮询到 /ready 为 200
    assert len(created) == 2 and created[0].is_closed

def test_health_and_ready_without_signoz_credentials(monkeypatch):
    # SIGNOZ_API_KEY=""；handler 一被调用就 AssertionError
    assert health.status_code == 200 and health.json()["ok"] is True and health.json()["signoz"] == "unconfigured"
    assert ready.status_code == 503 and ready.json()["code"] == "NOT_CONFIGURED"

def test_health_fails_only_for_faults_a_restart_can_fix(monkeypatch):
    # 无 lifespan：503 NO_CLIENT
    # 有 lifespan：app.state.runtime.prober.task.cancel()，让出一次事件循环后：503 PROBE_STOPPED
```

`tests/test_audit.py`：把 `SIGNOZ_API_KEY` 相关的那行注释改为“Without SIGNOZ_API_KEY the background probe stays off, so startup needs no network.”

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_upstream.py tests/test_app.py`
Expected: `Prober` 相关测试因类不存在失败；`/ready` 返回 404；`/health` 在 SigNoz 超时时返回 503。

- [ ] **Step 3: 实现 `Prober`、生命周期装配、`/health`、`/ready`**

`test_health_fails_only_for_faults_a_restart_can_fix` 需要拿到 `runtime`：把它挂到 `app.state.runtime`。

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 全部通过。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/upstream.py src/signoz_mcp/app.py tests/test_upstream.py tests/test_app.py tests/test_audit.py
git commit -m "feat(signoz-mcp): 后台探测，/health 只报告进程自身，新增 /ready"
```

---

### Task 8: 传输层：断开取消、心跳响应、审计

**Files:**
- Create: `src/signoz_mcp/transport.py`
- Modify: `src/signoz_mcp/app.py`、`src/signoz_mcp/audit.py`
- Test: `tests/test_transport.py`（新）、`tests/test_app.py`、`tests/test_audit.py`

**Interfaces:**
- Consumes: `Deadline`（Task 2）、`_QueryRuntime.run`（Task 6）。
- Produces（`transport.py`）：

```python
def accepts_event_stream(request: Request) -> bool: ...     # "text/event-stream" in the Accept header, case-insensitive
def read_progress_token(params: Any) -> str | int | None: ...   # params["_meta"]["progressToken"] if it is a str or a non-bool int

async def respond(
    request: Request, work: Callable[[], Awaitable[dict[str, Any]]], *,
    request_id: Any, heartbeat_seconds: float, stream: bool,
    progress_token: str | int | None = None,
) -> Response: ...
```

- `respond` 的行为：
  - 把 `work()` 作为任务启动。它返回完整的 JSON-RPC 响应对象。
  - 第一阶段，等待最先发生的一件事：
    - 任务完成 → `JSONResponse(结果)`。任务抛出的异常原样向上抛。
    - 调用方断开（`request.receive()` 收到 `http.disconnect`）→ 取消任务并等它结束，返回 `Response(status_code=499)`。
    - `stream` 为真且已过 `heartbeat_seconds` → 进入第二阶段。`stream` 为假时没有这一项。
  - 第二阶段：先停掉自己对 `receive` 的监听，再返回 `StreamingResponse`，`media_type="text/event-stream; charset=utf-8"`，响应头 `Cache-Control: no-cache`、`X-Accel-Buffering: no`。事件流内容：
    - 进入时立即发一次心跳，之后每 `heartbeat_seconds` 一次，直到任务完成。心跳是一行 `: ping\n\n`。
    - 有 `progress_token` 时，每次心跳后再发 `event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":<token>,"progress":<已用整秒数>}}\n\n`。
    - 任务完成：`event: message\ndata: <结果的单行 JSON，ensure_ascii=False>\n\n`，然后结束。
    - 任务抛异常：`data` 为 `{"jsonrpc":"2.0","id":<request_id>,"error":{"code":-32603,"message":"Internal error"}}`。
    - 生成器被关闭或取消（调用方断开）时，取消任务并等它结束。
- Produces（`audit.py`）：`emit_tool_audit(..., queue_ms: int = 0)`，审计行在 `response_chars` 之后新增 `"queue_ms"`。
- `app.py` 的 `tools/call`：
  - `stream = accepts_event_stream(request)`；`deadline = Deadline(settings.total_timeout_seconds if stream else settings.plain_total_timeout_seconds)`。
  - 把“执行工具、组装 JSON-RPC 响应、在 `finally` 里写审计”整体移进一个协程，作为 `work` 传给 `respond(request, work, request_id=request_id, heartbeat_seconds=settings.heartbeat_seconds, stream=stream, progress_token=read_progress_token(params))`。审计带 `queue_ms=int(deadline.queue_seconds * 1000)`。
  - 其他方法（`initialize`、`tools/list`、`ping`、通知）和参数校验的返回不变。

- [ ] **Step 1: 写失败的测试**

`tests/test_transport.py`。用一个只包 `respond` 的小 Starlette 应用；断开类测试直接以 ASGI 方式调用应用，`receive` 先给出请求体，再在指定时刻给出 `{"type": "http.disconnect"}`。`RESULT = {"jsonrpc": "2.0", "id": 7, "result": {"ok": True, "text": "中文"}}`。

```python
async def test_fast_work_returns_plain_json_even_to_streaming_clients():
    # heartbeat 0.2，work 立即完成，stream=True
    assert response.headers["content-type"].startswith("application/json") and response.json() == RESULT

async def test_slow_work_becomes_an_event_stream_with_pings_and_one_final_message():
    # heartbeat 0.05，work 耗时 0.18，stream=True
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no" and response.headers["cache-control"] == "no-cache"
    assert response.text.count(": ping\n\n") >= 2 and response.text.count("event: message\n") == 1
    assert json.loads(last_data_line) == RESULT

async def test_plain_clients_wait_for_json_however_long_it_takes():
    # heartbeat 0.05，work 耗时 0.15，stream=False
    assert response.headers["content-type"].startswith("application/json") and response.json() == RESULT

async def test_progress_notifications_follow_each_ping_when_a_token_was_sent():
    # progress_token="tok-1"，heartbeat 0.05，work 耗时 0.18
    assert len(progress) >= 2
    assert all(p["method"] == "notifications/progress" and p["params"]["progressToken"] == "tok-1" for p in progress)
    assert all(isinstance(p["params"]["progress"], int) for p in progress)

@pytest.mark.parametrize("meta", [{"progressToken": {"a": 1}}, {"progressToken": True}, {"progressToken": None}, {}, "x"])
def test_only_string_and_integer_progress_tokens_are_used(meta):                 # Review Focus 2
    assert read_progress_token({"_meta": meta}) is None
def test_progress_token_accepts_strings_and_integers():
    assert read_progress_token({"_meta": {"progressToken": "t"}}) == "t"
    assert read_progress_token({"_meta": {"progressToken": 5}}) == 5
    assert read_progress_token(None) is None

async def test_work_finishing_at_the_heartbeat_boundary_is_delivered_exactly_once():   # Review Focus 1
    # heartbeat 0.03，work 耗时恰好 0.03，stream=True，重复 30 次
    # 每次：无论返回 JSON 还是事件流，解析出的最终结果都 == RESULT 且只出现一次；每次请求在 1 秒内结束

async def test_disconnect_before_the_response_cancels_the_work():
    # stream=False，work 等一个永不触发的事件，0.05 秒后 receive 给出 http.disconnect
    assert cancelled.is_set() and elapsed < 0.5

async def test_disconnect_during_the_stream_cancels_the_work():
    # stream=True，heartbeat 0.03，0.1 秒后断开
    assert cancelled.is_set()

async def test_work_error_after_the_stream_started_is_a_jsonrpc_error():
    # stream=True，heartbeat 0.03，work 在 0.08 秒后 raise RuntimeError
    assert json.loads(last_data_line) == {"jsonrpc": "2.0", "id": 7, "error": {"code": -32603, "message": "Internal error"}}
```

`tests/test_app.py`：

```python
@pytest.mark.parametrize(("accept", "expected"), [("application/json, text/event-stream", 90), ("application/json", 50)])
async def test_budget_depends_on_whether_the_caller_accepts_an_event_stream(monkeypatch, accept, expected):
    # 默认配置（单条 90、总 180、普通 50）；fake run_sz 记录收到的 timeout
    assert expected - 1 < observed_timeout <= expected

async def test_long_tool_call_streams_the_same_result_as_the_json_path(monkeypatch):
    # SIGNOZ_MCP_HEARTBEAT_SECONDS=0.05；fake run_sz 睡 0.15 秒；同一请求分别用两种 Accept 调用
    assert sse_final_message["result"]["structuredContent"] == json_response["result"]["structuredContent"]
```

`tests/test_audit.py`：第 65 行的键集合断言加上 `"queue_ms"`，并新增：

```python
def test_audit_line_reports_queue_time():
    assert isinstance(line["queue_ms"], int) and line["queue_ms"] >= 0
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_transport.py tests/test_app.py tests/test_audit.py`
Expected: `test_transport.py` 收集失败（模块不存在）；预算测试中事件流一项得到约 50 而非 90；审计行缺 `queue_ms`。

- [ ] **Step 3: 实现 `transport.py`，改造 `tools/call` 入口和 `emit_tool_audit`**

- [ ] **Step 4: 运行全部测试，并重复 5 次传输层测试确认无时序抖动**

Run: `uv run --locked pytest -q && for i in 1 2 3 4 5; do uv run --locked pytest -q tests/test_transport.py | tail -1; done`
Expected: 全部通过，5 次结果一致。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/transport.py src/signoz_mcp/app.py src/signoz_mcp/audit.py tests/test_transport.py tests/test_app.py tests/test_audit.py
git commit -m "feat(signoz-mcp): 调用方断开即取消，长调用以带心跳的事件流返回"
```

---

### Task 9: ClickHouse 侧执行上限（默认关闭）

**Files:**
- Modify: `src/signoz_mcp/sz_runner.py`、`src/signoz_mcp/app.py`
- Test: `tests/test_sz_runner.py`

**Interfaces:**
- Consumes: `Settings.server_side_limit`（Task 1）。
- Produces: `run_sz(args, settings, *, client, timeout=None, state=None, generated: bool = False)`。
  - `settings.server_side_limit` 为真，且（命令不是 `query`，或 `generated` 为真）时，在最终 SQL 末尾追加 ` SETTINGS max_execution_time = {math.ceil(实际使用的 timeout)}`。
  - `_QueryRuntime` 调用 `run_sz` 时传 `generated=kind != "raw"`。

- [ ] **Step 1: 写失败的测试**

```python
LIMIT_ON = SETTINGS.model_copy(update={"server_side_limit": True})

async def test_server_side_limit_is_off_by_default():
    # run_sz(["services"], SETTINGS, ..., timeout=8)
    assert "max_execution_time" not in sql

@pytest.mark.parametrize(("args", "generated"), [(["services"], False), (["query", "SELECT 1"], True)])
async def test_server_side_limit_bounds_sql_the_service_wrote(args, generated):
    # LIMIT_ON, timeout=8.2
    assert sql.endswith(" SETTINGS max_execution_time = 9")

async def test_server_side_limit_never_touches_caller_sql():
    # LIMIT_ON, ["query", "SELECT 1"], generated=False
    assert sql == "SELECT 1"
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run --locked pytest -q tests/test_sz_runner.py`
Expected: 新增 4 条中 3 条失败（`generated` 参数不存在或 SQL 未追加）。

- [ ] **Step 3: 实现**

- [ ] **Step 4: 运行全部测试**

Run: `uv run --locked pytest -q`
Expected: 全部通过。

- [ ] **Step 5: 提交**

```bash
git add src/signoz_mcp/sz_runner.py src/signoz_mcp/app.py tests/test_sz_runner.py
git commit -m "feat(signoz-mcp): 可选的 ClickHouse 侧执行上限，默认关闭"
```

---

### Task 10: 用真实 socket 验证反目标

**Files:**
- Create: `tests/fake_signoz.py`、`tests/test_resilience.py`

**Interfaces:**
- Consumes: 完整的应用（`create_app()`）、`/health`、`/ready`、`/mcp`。
- Produces（`tests/fake_signoz.py`）：

```python
class FakeSigNoz:
    mode: str                 # how queries are answered: "ok" | "hang" | "slow" | "redirect" | "gateway_timeout" | "bad_gateway" | "query_error"
    probe_mode: str | None    # how "SELECT 1 AS ok" is answered; None means same as mode
    slow_seconds: float
    requests: list[dict[str, Any]]   # {"headers": {...}, "sql": "..."} per query_range request, probes included
    dropped: int              # connections the client closed before a response was written
    async def start(self, port: int = 0) -> int: ...
    async def stop(self) -> None: ...
    @property
    def url(self) -> str: ...
```

  - 用 `asyncio.start_server` 实现，按 `Content-Length` 读完请求体。
  - 各模式的应答：`ok` 返回 200 `{"data": {"result": [{"list": [{"data": {"ok": 1}}]}]}}`；`hang` 不应答，直到对方关闭连接；`slow` 等 `slow_seconds` 后按 `ok` 应答；`redirect` 返回 302 和 `Location`；`gateway_timeout` 返回 504 HTML；`bad_gateway` 返回 502 HTML；`query_error` 返回 500 和 `{"status": "error", "errorType": "internal", "error": "Memory limit exceeded"}`。
  - 可独立运行：`python tests/fake_signoz.py PORT MODE_FILE`，每次请求从 `MODE_FILE` 读取模式（文件不存在或为空视为 `ok`）。
- `tests/test_resilience.py` 的公共设置：
  - 把 `signoz_mcp.app.create_http_client` 替换为 `httpx.AsyncClient(limits=httpx.Limits(max_connections=n, max_keepalive_connections=n), trust_env=False)`。
  - 环境变量：`SIGNOZ_URL` 指向假 SigNoz，`SIGNOZ_MCP_PROBE_INTERVAL_SECONDS=0.05`、`SIGNOZ_MCP_PROBE_RETRY_SECONDS=0.05`、`SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS=0.2`、`SIGNOZ_MCP_TIMEOUT_SECONDS=1`、`SIGNOZ_MCP_CACHE_TTL_SECONDS=0`。
  - 应用用进程内的 `uvicorn.Server` 跑在空闲端口上（写一个 `serve(app)` 异步上下文管理器），客户端用 `httpx.AsyncClient(trust_env=False)`。

- [ ] **Step 1: 写测试**

```python
async def test_health_stays_ok_while_signoz_hangs_and_calls_fail_fast_once_the_breaker_opens():
    # mode="hang"
    # 2 秒内的每次 GET /health：200、ok is True、耗时 < 0.2 秒
    # /ready 变为 503
    # /health 的 breaker 变为 "open" 后：一次 sz_run 在 0.3 秒内返回 code == "SZ_UNAVAILABLE"
    # 改 mode="ok"：1 秒内 /ready 变为 200，同一 sz_run 成功

async def test_unreachable_signoz_fails_fast_and_never_fails_health():
    # SIGNOZ_MCP_BREAKER_FAILURES=0（关掉熔断，让结果确定）；先 stop() 假 SigNoz
    # sz_run 在 0.5 秒内返回 SZ_NONZERO，error 含 "Cannot reach SigNoz"；/health 始终 200，/ready 为 503

async def test_cloudflare_login_redirect_makes_the_service_not_ready_but_alive():
    # mode="redirect"
    assert ready.status_code == 503 and "302" in ready.json()["error"] and health.status_code == 200

async def test_gateway_timeout_on_a_query_is_not_retried_and_does_not_open_the_breaker():
    # mode="gateway_timeout", probe_mode="ok"
    assert result["code"] == "SZ_TIMEOUT" and query_requests == 1
    assert health.json()["breaker"] == "closed"

async def test_wrong_sql_does_not_open_the_breaker():
    # mode="query_error", probe_mode="ok"；连续 5 次 sz_run
    assert all(r["code"] == "SZ_NONZERO" for r in results) and health.json()["breaker"] == "closed"

async def test_third_concurrent_call_is_told_the_service_is_busy():
    # SIGNOZ_MCP_MAX_CONCURRENT_RUNS=1, SIGNOZ_MCP_QUEUE_LIMIT=1, mode="slow", slow_seconds=0.3；三个不同的 sz_run 并发
    assert sorted(str(r.get("code")) for r in results) == ["None", "None", "SZ_BUSY"]

async def test_caller_disconnect_stops_the_upstream_query():
    # mode="hang", probe_mode="ok", SIGNOZ_MCP_TIMEOUT_SECONDS=30；客户端超时 0.3 秒后放弃
    # 1 秒内：fake.dropped >= 1 且 /health 的 running == 0

async def test_long_call_keeps_the_connection_alive_with_heartbeats():
    # SIGNOZ_MCP_HEARTBEAT_SECONDS=0.1, mode="slow", slow_seconds=0.45
    # Accept: application/json, text/event-stream → content-type 为 text/event-stream，至少 2 个 ": ping"，最终消息成功
    # Accept: application/json → content-type 为 application/json，结果成功
```

- [ ] **Step 2: 运行**

Run: `uv run --locked pytest -q tests/test_resilience.py`
Expected: 8 passed。这些测试针对 Task 1–9 已实现的行为；任何一条失败都说明前面的任务有缺陷，回到对应任务补一条能复现它的单元测试再修复，不要改这里的断言。

- [ ] **Step 3: 重复 5 次确认无时序抖动，再跑全部测试**

Run: `for i in 1 2 3 4 5; do uv run --locked pytest -q tests/test_resilience.py | tail -1; done; uv run --locked pytest -q`
Expected: 每次 `8 passed`；全部测试通过。

- [ ] **Step 4: 提交**

```bash
git add tests/fake_signoz.py tests/test_resilience.py
git commit -m "test(signoz-mcp): 用真实 socket 验证卡住、不可达、排队满和断开取消"
```

---

### Task 11: 文档与整体验证

**Files:**
- Modify: `README.md`

- [ ] **Step 1: 更新 README**

- “新增配置项”表：加入 Task 1 的全部新变量和新默认值，删掉 `SIGNOZ_MCP_HEALTH_TIMEOUT_SECONDS`。
- 把“连接池与健康检查”一节改写为“运行层”，按顺序写清楚：
  - 一次调用的截止时间：两档预算、单条上限、不足 1 秒不发起；
  - 排队与并发，`SZ_BUSY`；
  - 调用方断开即取消；
  - 失败分类表、client 重建、熔断与 `SZ_UNAVAILABLE`；
  - 后台探测、`/health`、`/ready` 的返回内容和各自的用途，并说明 `/health` 不会因 SigNoz 故障变为不健康；
  - 响应心跳的触发条件和格式；
  - `SIGNOZ_MCP_SERVER_SIDE_LIMIT` 及上线后的验证查询。
- 审计日志一节：加上 `queue_ms`，错误码示例加上 `SZ_BUSY`、`SZ_UNAVAILABLE`。

- [ ] **Step 2: 全量测试**

Run: `uv sync --locked --all-extras --all-groups && uv run --locked pytest -q`
Expected: 全部通过，无新增警告。

- [ ] **Step 3: 构建镜像并跑部署器的冒烟测试**

Run（在仓库根目录）：

```bash
docker build -t signoz-mcp:local-test signoz-mcp
cd deploy && python3 smoke_image.py signoz-mcp signoz-mcp:local-test
```

如果 Docker 守护进程没在运行，先在后台启动 `dockerd`。如果构建时 `pip install` 报证书校验失败（出站流量经过带自签 CA 的代理），不要改仓库里的 `Dockerfile`，改用一份临时副本构建：

```bash
sed 's#^RUN pip install#RUN --mount=type=secret,id=proxyca,target=/run/proxy-ca.crt PIP_CERT=/run/proxy-ca.crt pip install#' signoz-mcp/Dockerfile > "$SCRATCH/Dockerfile.sandbox"
docker build --secret id=proxyca,src=/root/.ccr/ca-bundle.crt -f "$SCRATCH/Dockerfile.sandbox" -t signoz-mcp:local-test signoz-mcp
```

`$SCRATCH` 是仓库之外的临时目录。

Expected: `signoz-mcp: health, container health probe, authenticated tools/list (11), and invalid-key rejection passed`

- [ ] **Step 4: 容器内端到端**

用 `python3 signoz-mcp/tests/fake_signoz.py 18555 <MODE_FILE>` 起假 SigNoz，以 host 网络运行镜像，环境变量：`SIGNOZ_MCP_PORT=8098`、`SIGNOZ_URL=http://127.0.0.1:18555`、合成的 `SIGNOZ_MCP_API_KEY` 和 `SIGNOZ_API_KEY`、`SIGNOZ_MCP_PROBE_INTERVAL_SECONDS=2`、`SIGNOZ_MCP_PROBE_RETRY_SECONDS=1`。健康检查命令取自 `deploy/server.py` 的 `health_command(target('signoz-mcp'))`。依次把模式切换为 `ok`、`hang`、`bad_gateway`、`redirect`，再停掉假 SigNoz，最后恢复 `ok`。

每个阶段的预期：

| 阶段 | 健康检查命令退出码 | `/ready` | 带正确密钥的 `sz_run` |
|---|---|---|---|
| `ok` | 0 | 200 | 成功 |
| `hang` | 0 | 503 | 熔断打开后立即返回 `SZ_UNAVAILABLE` |
| `bad_gateway` | 0 | 503 | `SZ_NONZERO` 或 `SZ_UNAVAILABLE` |
| `redirect` | 0 | 503 | `SZ_NONZERO` 或 `SZ_UNAVAILABLE` |
| 已停止 | 0 | 503 | `SZ_NONZERO` 或 `SZ_UNAVAILABLE` |
| 恢复 `ok` | 0 | 200 | 成功 |

全程 `docker inspect --format '{{.State.StartedAt}}'` 不变；`docker logs` 的 stderr 里有探测失败、熔断打开、恢复各自的日志行。

- [ ] **Step 5: 核对部署范围**

Run（在 `deploy/` 下）：

```bash
python3 -c "from select_services import changed_services; print(changed_services('origin/main', 'HEAD'))"
```

Expected: `['signoz-mcp']`

- [ ] **Step 6: 提交并推送**

```bash
git add README.md
git commit -m "docs(signoz-mcp): 运行层说明与新配置项"
git push -u origin claude/adoring-fermat-5bf9q8
```

完成后向用户报告：改了什么、各项验证的结果、未验证的部分（设计文档第 10 节的 6 项前提），以及上线注意事项（设计文档第 8 节）。合并和部署等用户决定。
