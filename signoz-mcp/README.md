# signoz-mcp

从腾讯云当前 `signoz-mcp` 运行容器整理的独立 MCP 项目。端口：`8098`。全部业务代码位于本目录 `src/signoz_mcp/`，不依赖兄弟目录。

## 开发和测试

```bash
uv sync --locked --all-extras --all-groups
uv run --locked pytest -q
cp .env.example .env
# 填写本地凭证后启动
uv run --locked signoz-mcp
```

使用 Python 3.12。MCP 在进程内执行查询，并通过 FastAPI lifespan 复用 HTTP 连接池。独立 CLI 可用 `uv run --locked ./scripts/sz --help` 启动。

## 工具用法

### 时间窗口：`timeRange` 与 `start`/`end`

所有带时间窗口的结构化工具（`signoz_list_services`、`signoz_get_trace_details`、`signoz_list_metrics`、`signoz_get_field_keys`、`signoz_get_field_values`、`signoz_search_logs`、`signoz_aggregate_logs`、`signoz_search_traces`、`signoz_aggregate_traces`、`signoz_query_metrics`）都支持：

- `timeRange`：相对窗口，如 `30m`、`2h`、`1d`。超过 7 天时换算为截止当前时间的绝对窗口；超过窗口上限时截断到上限，并在返回中标记 `clamped: true`。
- `start` / `end`：ISO 8601 绝对时间，如 `2026-10-01`、`2026-10-01T08:00:00`、`2026-10-01T16:00:00+08:00`。**不带时区按 UTC 处理**。
  - `start` + `end`：使用绝对窗口，**优先于 `timeRange`**（同时传入时返回 `timeRangeIgnored: true`）。
  - 只传 `start`：窗口为 `start` 到当前时间。
  - 只传 `end`：窗口为 `end` 前推 `timeRange`（缺省按工具默认值）。
  - 要求 `start < end`，窗口长度不超过 `SIGNOZ_MCP_MAX_WINDOW_DAYS`（默认 31 天）；否则返回 `BAD_ARGUMENTS`。
- 结构化工具返回中都带 `window`，回显解析后的 UTC `start`/`end`、`hours` 和 `mode`（`relative` 时 start/end 为请求时刻的近似值）。

### 长窗口分段查询

`signoz_aggregate_logs`、`signoz_aggregate_traces`、`signoz_query_metrics`、`signoz_list_services`、`signoz_get_field_values` 在窗口超过 `SIGNOZ_MCP_CHUNK_THRESHOLD_HOURS`（默认 48 小时）时，按 `SIGNOZ_MCP_CHUNK_HOURS`（默认 24 小时，内部边界对齐 UTC 零点）拆成多个子窗口，按最新窗口优先调度，以 `SIGNOZ_MCP_CHUNK_CONCURRENCY`（默认 4）有限并发执行后合并。每个子查询同样经过调度器排队（见“运行层”）。

- 可精确合并：`count`、`sum`（求和）、`min`、`max`、`avg`（子窗口返回 sum/count 后再相除）、指标 `latest`（取时间最新的样本）。分组和 `time_series` 按分组键或时间桶合并。内部边界使用左闭右开，整体终点包含在查询内。
- 每个子窗口使用 `SIGNOZ_MCP_CHUNK_ROW_LIMIT`（默认 10000）行上限；任一子窗口达到上限时返回 `chunking.approximate: true`。
- `p50`…`p99` 与 `count_distinct` 无法跨子窗口合并，仍按单次查询执行，并在返回的 `chunking.reason` 中说明。
- 分段查询没有单独的总预算，与单次查询共用这次调用的截止时间（事件流调用方 180 秒，普通 JSON 调用方 50 秒，见“运行层”）。每个子窗口的超时取单条查询上限和剩余时间中较短者；可重试的失败（见“失败分类”）最多重试一次。子窗口撞到单条查询上限记为 `SZ_TIMEOUT`，整体时间用完记为 `SZ_TOTAL_TIMEOUT`。单片失败后继续查询其他分片，并通过 `partial.data`、`partial.completedWindows` 和 `partial.remainingWindows` 返回部分结果。超时还会提供 `suggestion`。窗口列表超过上限时带有 `windowsTruncated` 和 `totalWindows`。
- 结束超过 5 分钟的完整 UTC 自然日分片在进程内短暂缓存，并发的相同分片共享查询。历史分片与 `services`、`schema` 共用缓存池，按 UTF-8 JSON 字节计量。结果超过单条上限或总预算时仍正常返回；缓存达到条数或总字节上限时优先驱逐最久未使用的条目。
- 结构化日志和链路 SQL 默认附加 `ts_bucket_start` 范围条件。`SIGNOZ_MCP_TS_BUCKET_PRUNING=false` 可关闭结构化 SQL 的裁剪。`sz` 的 `services`、`errors` 和 `traceback` 始终附加该条件。

`signoz_search_logs` 和 `signoz_search_traces` 在窗口超过 24 小时且 `offset=0` 时，从新到旧逐个查询 UTC 自然日窗口，达到 `limit` 后早停。`time_series` 保留最新的 `limit` 行，并按时间升序返回。达到上限时标记 `truncated: true`。

### 日志和链路过滤

- 查找和聚合日志支持 `service`、`attributes` 对象（例如 `{"app_id":"app-1","workflow_run_id":"run-1"}`）。`severity` 支持逗号分隔或字符串数组，大小写不敏感。`searchText` 默认为大小写不敏感的字面子串，传 `caseSensitive: true` 可启用区分大小写。
- 查找和聚合链路支持 `minDurationMs`、`maxDurationMs`、`httpStatus`（例如 `5xx`、`4xx` 或 `502`）、`httpUrlContains` 和 `attributes`。跨度和时长聚合结果包含 `duration_ms`。
- `signoz_get_trace_details` 和 `signoz_search_traces` 默认精简资源与属性。多条跨度共用的资源映射放在 `compaction.resourceSets` 中，通过跨度的 `resourcesRef`（从 0 开始）引用。`compact: false` 返回完整资源和属性。

### 日志结果精简：`fields`、`compact`、`maxFieldChars`

`signoz_search_logs` 新增：

- `fields`：只返回指定字段（数组或逗号分隔），可选 `timestamp_utc`、`id`、`trace_id`、`span_id`、`severity_text`、`body`、`attributes_string`、`resources_string`、`attribute.<键>`、`resource.<键>`，最多 30 个。字段选择在 SQL 层完成。
- `compact`（默认 `true`）：
  - 删除 `attributes_string` / `resources_string` 中位于 `SIGNOZ_MCP_LOG_COMPACT_DENYLIST` 的低价值键（默认包括 `host.ip`、`host.mac`、`host.id`、`os.*`、`process.*`、`telemetry.sdk.*`、`k8s.pod.uid`、`container.id`、`log.file.path` 等）以及空值，删除的键名汇总在 `compaction.droppedKeys`；
  - 相同长文本（如 body 和 `exception.stacktrace` 中重复的 traceback）只保留较长的一份，其余替换为 `[duplicate of body]` 这类标记；
  - 超过 `maxFieldChars`（默认 `SIGNOZ_MCP_LOG_MAX_FIELD_CHARS`=4000，范围 200–100000）的字符串保留开头和结尾，中间以 `…[truncated N chars]…` 标注。
  - 整包结果超过 `SIGNOZ_MCP_LOG_MAX_RESPONSE_CHARS`（默认 50000）时保留最新行，`compaction.truncatedRows` 记录省略的行数。`compact: false` 返回原始行。

### `sz_run`

`sz_run` 的工具描述列出全部允许的命令和参数（由 `src/signoz_mcp/sz_commands.py` 生成，与 `sz_runner` 白名单同源，测试会对照 `scripts/sz` 的 argparse 定义防止漂移）。传 `["help"]`、`["--help"]` 或 `["<命令>", "--help"]` 直接返回 JSON 命令列表。`errors`、`traceback`、`query`、`services` 支持 `--start`/`--end` 绝对时间（`query` 的 `{start_ns}`/`{end_ns}` 占位符随之替换）；不传时 `--hours` 行为与之前完全一致。`sz_run` 的返回格式保持 `{"success": true, "data": [...]}` 不变（source-mcp 依赖该格式）。

### 新增配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `SIGNOZ_MCP_MAX_WINDOW_DAYS` | `31` | MCP 的绝对窗口和长相对窗口上限 |
| `SIGNOZ_MCP_CHUNK_THRESHOLD_HOURS` | `48` | 超过该窗口长度时对可合并聚合分段查询 |
| `SIGNOZ_MCP_CHUNK_HOURS` | `24` | 子窗口长度 |
| `SIGNOZ_MCP_CHUNK_CONCURRENCY` | `4` | 单次调用内同时提交的子窗口查询数（同时受调度器的并发和排队上限限制） |
| `SIGNOZ_MCP_CHUNK_ROW_LIMIT` | `10000` | 每个子窗口的行上限 |
| `SIGNOZ_MCP_MAX_CONCURRENT_RUNS` | `8` | 同时执行的 SigNoz 查询数（执行名额） |
| `SIGNOZ_MCP_QUEUE_LIMIT` | `32` | 等待执行名额的查询数上限，满了立即返回 `SZ_BUSY`；设为 0 表示名额占满即拒绝 |
| `SIGNOZ_MCP_TIMEOUT_SECONDS` | `90` | 单条查询上限；实际超时取它和调用剩余时间中较短者 |
| `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS` | `180` | 事件流调用方（`Accept` 含 `text/event-stream`）的单次调用总预算，包含排队、查询、重试和分段 |
| `SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS` | `50` | 普通 JSON 调用方的单次调用总预算，保证在公网入口 60 秒空闲超时内返回 |
| `SIGNOZ_MCP_HEARTBEAT_SECONDS` | `15` | 事件流调用方的心跳间隔，也是从普通 JSON 切换为事件流的阈值 |
| `SIGNOZ_MCP_PROBE_INTERVAL_SECONDS` | `30` | 后台探测间隔 |
| `SIGNOZ_MCP_PROBE_RETRY_SECONDS` | `5` | 上一次探测失败或熔断打开时的探测间隔 |
| `SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS` | `5` | 单次探测的超时 |
| `SIGNOZ_MCP_BREAKER_FAILURES` | `3` | 连续几次计入的失败后打开熔断；设为 0 表示熔断永不打开 |
| `SIGNOZ_MCP_SERVER_SIDE_LIMIT` | `false` | 是否给服务自己生成的 SQL 追加 ClickHouse 执行上限，见“ClickHouse 侧执行上限” |
| `SIGNOZ_MCP_POOL_TIMEOUT_SECONDS` | `5` | 等待空闲连接的上限，超时返回 `SZ_POOL_TIMEOUT`（与查询超时 `SZ_TIMEOUT` 区分） |
| `SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES` | `3` | 连续出现几次连接池超时或请求超时后重建 HTTP client |
| `SIGNOZ_MCP_HISTORY_CACHE_TTL_SECONDS` | `120` | 历史 UTC 自然日分片缓存时间，设为 0 禁用历史分片缓存 |
| `SIGNOZ_MCP_CACHE_MAX_ENTRY_BYTES` | `524288`（512 KiB） | 每条缓存结果的最大 UTF-8 JSON 字节数，设为 0 禁用缓存 |
| `SIGNOZ_MCP_CACHE_MAX_TOTAL_BYTES` | `16777216`（16 MiB） | 每个进程的缓存结果总字节预算，设为 0 禁用缓存 |
| `SIGNOZ_MCP_TS_BUCKET_PRUNING` | `true` | 是否在结构化 SQL 附加 `ts_bucket_start` 条件 |
| `SIGNOZ_MCP_LOG_COMPACT_DENYLIST` | 见 `settings.py` | compact 时删除的属性键，逗号分隔 |
| `SIGNOZ_MCP_LOG_MAX_FIELD_CHARS` | `4000` | compact 时单个字符串截断长度 |
| `SIGNOZ_MCP_LOG_MAX_RESPONSE_CHARS` | `50000` | 紧凑日志工具结果的字符预算 |

所有工具都在 `tools/list` 中声明 `annotations.readOnlyHint: true`、`destructiveHint: false`。OpenConnector 等客户端据此判断读写，未声明时新工具会被当作 write 并要求确认。

### 运行层

每次 `tools/call` 的排队、超时、取消、失败处理和健康信号由运行层统一处理：`deadline.py`（截止时间与重试规则）、`scheduler.py`（执行名额与排队）、`upstream.py`（结果分类、熔断、后台探测）、`transport.py`（断开取消与心跳响应）。工具列表、参数和返回内容的结构不受影响。

#### 一次调用的截止时间

- 每次 `tools/call` 在入口处确定一个截止时间，之后不再延长。请求头 `Accept` 包含 `text/event-stream` 的调用方（事件流调用方）用 `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS`（默认 180 秒），其余（普通 JSON 调用方）用 `SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS`（默认 50 秒）。
- 排队、每条查询、重试等待和分段调度都从这一个截止时间里扣，单次查询和分段查询用同一套规则。
- 单条查询的超时为 `min(SIGNOZ_MCP_TIMEOUT_SECONDS, 剩余时间)`（默认上限 90 秒）。每条查询请求带请求头 `timeout: <该超时向上取整的秒数>`，SigNoz 不认识时会忽略。
- 剩余时间不足 1 秒时不再发起新查询，返回 `SZ_TOTAL_TIMEOUT`（`No time left to query SigNoz`）。
- 查询已经发出但没在超时内跑完，返回 `SZ_TIMEOUT`；不分段的结构化工具会附带“缩小时间窗口”的 `suggestion`。分段调用的错误码和部分结果见“长窗口分段查询”。
- 重试规则统一：结果带可重试标记（连接池超时、连接超时、网络错误、网关错误，见下方失败分类表）且剩余时间多于 0.1 秒时，间隔 0.1 秒重试一次。`SZ_BUSY`、`SZ_UNAVAILABLE`、读超时和 HTTP 504/524/408 不重试。

#### 排队与并发（`SZ_BUSY`）

- 所有发往 SigNoz 的查询都经过调度器（后台探测除外）。同时最多执行 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS`（默认 8）条，其余按先进先出排队，最多等到这次调用的截止时间，仍未排到返回 `SZ_TOTAL_TIMEOUT`。
- 排队数达到 `SIGNOZ_MCP_QUEUE_LIMIT`（默认 32）时立即返回 `SZ_BUSY`，例如 `signoz-mcp is busy: 8 queries running, 32 waiting; retry shortly`。设为 0 表示名额占满即拒绝。因队满拒绝会在 stderr 合并记录，每 10 秒最多一行，带拒绝次数和当前执行数、排队数。
- 排队等待的总时长写入审计日志的 `queue_ms`。等待中的调用被取消时不占用也不泄漏执行名额；名额释放时直接交给最早的等待者。
- 缓存和相同请求合并位于调度器之前：缓存命中不占名额（熔断打开时也照常返回缓存）；合并的查询沿用发起者的截止时间，后加入的调用最多等到自己的截止时间；最后一个等待者离开时才取消共享查询。
- 分段调用同时最多提交 `SIGNOZ_MCP_CHUNK_CONCURRENCY`（默认 4）条子查询，因此一次调用最多占 4 个名额。
- HTTP 连接池大小为 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS + 1`，多出的一个留给后台探测。等不到空闲连接时在 `SIGNOZ_MCP_POOL_TIMEOUT_SECONDS`（默认 5 秒）内返回 `SZ_POOL_TIMEOUT`，不会被报成查询超时。

#### 调用方断开即取消

调用方断开连接时（普通 JSON 响应和事件流响应都支持），这次调用立即取消：移出等待队列、释放执行名额、中止正在进行的 SigNoz 请求。普通 JSON 路径以状态码 499 结束这次请求。被多个调用共享的查询只有最后一个等待者离开时才取消。审计日志记为 `"error": "CANCELLED"`。

#### 失败分类、client 重建与熔断（`SZ_UNAVAILABLE`）

每次 SigNoz 请求（查询和探测）的结果按“是谁回答的”分类：响应体是带 `status` 字段的 SigNoz 格式 JSON 就算 SigNoz 自己的回答，不论状态码，所以慢查询和写错的 SQL 不会被当成 SigNoz 不可用。

| 类别 | 判定 | 对外错误码 | 重试 | 计入熔断 |
|---|---|---|---|---|
| `ok` | 2xx 且响应体是 JSON 对象 | 成功 | — | 清零并关闭 |
| `rejected` | SigNoz 格式的错误响应（`"status": "error"`，任何状态码，例如 SQL 写错、内存超限）；其他 4xx；2xx 但内容不是 JSON 对象（例如 HTML 页面） | `SZ_NONZERO` / `SZ_BAD_JSON` | 否 | 清零并关闭 |
| `timeout` | 客户端的连接、读、写超时，或被截止时间切断；HTTP 504、524、408；SigNoz 错误响应的 `errorType` 为 `timeout` 或 `canceled` | `SZ_TIMEOUT` | 仅连接超时 | 查询：仅连接超时计入，其余既不计入也不清零；探测：计入 |
| `pool_timeout` | 等不到空闲连接 | `SZ_POOL_TIMEOUT` | 是 | 计入 |
| `unreachable` | 连接被拒、DNS 失败、连接中断等请求错误 | `SZ_NONZERO`（`Cannot reach SigNoz: <异常类型>`） | 网络错误和协议中断时是 | 计入 |
| `gateway` | 不带 SigNoz 格式响应体的其他 5xx（例如 Cloudflare 的 502、52x 页面）；3xx 跳转（例如 Cloudflare Access 登录页） | `SZ_NONZERO`（`HTTP <状态码> from SigNoz: ...`） | 是 | 计入 |

- `errorType` 的取值按 SigNoz 的错误类型命名，未在生产验证；匹配不上时按 `rejected` 处理。
- **client 重建**：同一个 client 连续 `SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES`（默认 3）次连接池超时或客户端超时（含探测）后，自动换用新 client，并在 stderr 输出一条 warning（logger `signoz_mcp.http_client`）。旧 client 上正在执行的查询照常完成，最后一个结束后才关闭。只要收到任何 HTTP 响应（包括 4xx/5xx、504），计数就清零；连接被拒绝等网络错误既不计入也不清零。
- **熔断**：连续 `SIGNOZ_MCP_BREAKER_FAILURES`（默认 3）次计入的失败后打开，设为 0 表示永不打开。打开期间，新提交和仍在排队的查询立即返回 `SZ_UNAVAILABLE`，错误信息带最近一次失败原因，例如 `SigNoz is unavailable (circuit open after 3 consecutive failures); last failure: ...`；不放行试探性查询；已经在执行的查询跑到自己的超时为止。
- 熔断打开的那一刻立即补一次探测，之后每 `SIGNOZ_MCP_PROBE_RETRY_SECONDS` 探测一次。任何 `ok` 或 `rejected`（来自探测，或打开时已在执行的查询）都会清零并关闭熔断，所以误触发或瞬时故障后，恢复只需要一次探测往返。

#### 后台探测、`/health` 与 `/ready`

**后台探测**：配置了 `SIGNOZ_API_KEY` 时，服务启动后立即用共享 client 执行一次 `SELECT 1 AS ok`（超时 `SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS`，默认 5 秒），之后每 `SIGNOZ_MCP_PROBE_INTERVAL_SECONDS`（默认 30 秒）一次；上一次探测失败或熔断打开时改为每 `SIGNOZ_MCP_PROBE_RETRY_SECONDS`（默认 5 秒）一次。探测不经过调度器，结果计入 client 重建和熔断，并决定 `/ready`。探测循环遇到异常会记录并继续。未配置 `SIGNOZ_API_KEY` 时不探测。

**`/health`（存活，部署器的 Docker 健康检查使用）**：不访问 SigNoz，不等待任何 I/O，不需要鉴权。

- 正常返回 200：`{"ok": true, "signoz": "ok|failing|starting|unconfigured", "breaker": "closed|open", "running": N, "queued": N, "client_rebuilds": N}`。`signoz` 来自最近一次探测（`starting` 表示尚无探测结果，`unconfigured` 表示未配置 `SIGNOZ_API_KEY`），`running`/`queued` 是当前执行数和排队数。
- 只有重启能解决的问题才返回 503：HTTP client 未运行（`{"ok": false, "code": "NO_CLIENT", ...}`），或后台探测任务意外退出（`PROBE_STOPPED`）。
- **SigNoz 卡住、拒绝连接、返回 5xx 或跳转时，`/health` 仍返回 200**，容器不会因 SigNoz 一侧的故障被标记 unhealthy 或被重启。未配置 `SIGNOZ_API_KEY` 时（例如镜像冒烟测试）同样返回 200。

**`/ready`（就绪，SigNoz 是否可用）**：只读取后台探测的最近结果，自身不查询 SigNoz，不需要鉴权，不应经公网暴露。

- 最近一次探测成功返回 200：`{"ok": true, <与 /health 相同的字段>, "probe": {"kind": "ok", "code": null, "error": null, "age_seconds": 秒数}}`。
- 否则返回 503，带 `code`、`error` 和同样的字段：未配置 `SIGNOZ_API_KEY` 为 `NOT_CONFIGURED`；尚未完成第一次探测为 `STARTING`；探测失败时为该次探测的错误码和错误信息（如 `SZ_TIMEOUT`、`SZ_NONZERO`、`SZ_BAD_JSON`），`probe.kind` 为上表的类别。
- 需要在 SigNoz 不可用时收到通知（但不重启）的监控可以检查 `/ready`。

#### 响应心跳

- 只用于 `POST /mcp` 的 `tools/call`，且请求头 `Accept` 包含 `text/event-stream`。其他方法和普通 JSON 调用方保持普通 JSON 响应；`GET /mcp` 和 `/sse` 不变。
- 调用在 `SIGNOZ_MCP_HEARTBEAT_SECONDS`（默认 15 秒）内完成：按普通 JSON 返回。
- 超过该时长仍未完成：改为返回 `200`，`Content-Type: text/event-stream; charset=utf-8`，响应头带 `Cache-Control: no-cache` 和 `X-Accel-Buffering: no`，使公网入口的 60 秒空闲超时不会切断长调用。
  - 切换时以及之后每 `SIGNOZ_MCP_HEARTBEAT_SECONDS` 发送一行 `: ping`。
  - 请求带了字符串或整数的 `params._meta.progressToken` 时，每次心跳同时发送一条 `event: message`，`data` 为 `{"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":...,"progress":<已用秒数>}}`。其他类型的 `progressToken` 被忽略。
  - 完成时发送 `event: message`，`data` 是与普通 JSON 路径完全相同的 JSON-RPC 响应，然后结束响应。

#### ClickHouse 侧执行上限（`SIGNOZ_MCP_SERVER_SIDE_LIMIT`）

- 默认 `false`。打开后，服务自己生成的 SQL（结构化工具和 `sz` 的固定命令）末尾追加 `SETTINGS max_execution_time = <单条查询超时，向上取整>`，让调用被放弃后 ClickHouse 里的查询也停下来。调用方通过 `sz_run` 的 `query` 传入的 SQL 不修改。
- 默认关闭，因为 SigNoz 是否原样传递 `SETTINGS` 尚未验证。上线后先用 `sz_run ["query", "SELECT 1 SETTINGS max_execution_time = 5"]` 验证能正常返回；再用约 75 秒的查询 `sz_run ["query", "SELECT sleepEachRow(3) FROM numbers(25) SETTINGS max_block_size = 1"]`（需事件流调用方，普通 JSON 调用方的 50 秒预算不够）同时验证单条查询能否跑过 60 秒：
  - 约 75 秒后成功：单条查询能跑过 60 秒，SigNoz 也传递 `SETTINGS`，可以打开 `SIGNOZ_MCP_SERVER_SIDE_LIMIT`。
  - 约 60 秒处失败：SigNoz 一侧还有 60 秒限制，把 `SIGNOZ_MCP_TIMEOUT_SECONDS` 调回 55。
  - 立即报睡眠时间超限：SigNoz 没有传递 `SETTINGS`，保持关闭；单条查询能否过 60 秒需换别的慢查询验证。

#### 运行日志

运行事件以 WARNING 级别逐行输出到 stderr（logger `signoz_mcp.runtime`，client 重建为 `signoz_mcp.http_client`）：探测由成功转为失败（`SigNoz probe failing: kind=... code=... error=...`）及恢复（`SigNoz probe recovered after Ns of failures`）、熔断打开（`SigNoz circuit breaker open after N consecutive failures; last failure: ...`）和关闭（`SigNoz circuit breaker closed`）、client 重建、因队满拒绝调用。探测循环的异常以 ERROR 级别记录。

### 调用审计日志

每次 `tools/call` 由 `signoz_mcp.audit` logger 以 INFO 级别向 stdout 输出一行 JSON（格式与 difyctl-mcp 审计日志一致；`create_app()` 创建应用时配置该 handler，不依赖 uvicorn 日志配置），例如：

```json
{"time": "2026-11-11T08:00:00Z", "tool": "signoz_search_logs", "duration_ms": 812, "outcome": "success", "error": null, "response_chars": 5321, "queue_ms": 0, "args": {"keys": ["deployment", "environment", "searchText", "tenant", "timeRange"], "values": {"deployment": "dify-api", "environment": "production", "timeRange": "1h"}}}
```

- `outcome` 为 `success`/`failed`；`error` 为失败时的错误代码（如 `BAD_ARGUMENTS`、`SZ_TIMEOUT`、`SZ_BUSY`、`SZ_UNAVAILABLE`，调用方断开导致取消为 `CANCELLED`，未预期异常为 `INTERNAL_ERROR`），成功为 `null`；`response_chars` 为返回文本长度；`queue_ms` 为这次调用的查询等待执行名额的总毫秒数（缓存命中或无需排队时为 0）。
- `args.keys` 只记录参数名；`args.values` 仅记录 `deployment`、`service`、`environment`、`signal`、`aggregation`、`requestType`、`timeRange` 的标量值（字符串截断至 128 字符），`sz_run` 额外只记录子命令名 `command`。查询 SQL、`searchText`、过滤条件、`tenant`、`traceId` 及返回内容不会写入日志；未知工具名记为 `(unknown)`。
- 审计写入失败不会影响工具调用结果。

## 构建

```bash
docker build -t signoz-mcp:local .
```

Dockerfile 使用本目录完整源码和容器实际依赖版本，不依赖服务器上的旧镜像标签。生产配置、API 密钥、浏览器资料和业务数据应单独挂载，不能放入构建上下文。

## 版本来源

- 原镜像：`signoz-mcp:latest`。
- 镜像 ID：`sha256:85de4f2b94af5defd28ea15363566b66fec3bf8cc550dd9c43388c642980f2a0`。
- `baseline/runtime.json` 记录实际依赖与容器来源；`baseline/source-manifest.json` 记录原始文件哈希。
- `requirements.runtime.txt` 固定镜像运行依赖版本，版本与 `uv.lock` 保持一致。原锁文件和部署文本保存在 `baseline/`，不作为当前部署入口。
- 原功能说明见 [baseline/README.original.md](baseline/README.original.md)。
