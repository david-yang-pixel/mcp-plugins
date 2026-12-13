# signoz-mcp 运行层重新设计

日期：2026-12-13
范围：只改 `signoz-mcp/` 目录。

## 1. 背景和目的

`signoz-mcp` 最近接连出了两次线上问题：

1. **卡住**：所有查询都等满 45 秒才失败。当时的修复（PR #54）加了连接池超时、client 自动重建，并让 `/health` 真实查询 SigNoz。
2. **误重启**（2026-12-13 15:03、15:06 UTC）：SigNoz 一侧探测失败，`/health` 返回 503，Docker 标记 unhealthy，仓库外的监控脚本把容器重启了两次。重启修不好上游问题，还打断了正在跑的查询。第二次问题是第一次的修复引出来的。

两次都出在“运行层”：一次调用怎么排队、能跑多久、谁来取消、失败怎么处理、健康状态怎么报告。这些规则目前散在 `app.py`、`executor.py`、`sz_runner.py` 三处，而且互相不一致：

- 同时最多跑 4 个查询，其余排队，队伍没有长度上限。
- 单次查询（`sz_run` 和不分段的工具）没有总时间上限：排队时间不计入超时，排到后还能再跑 45 秒。只有分段查询有 50 秒总预算。
- 调用方超时断开后，排队和查询照常进行，结果没人要。
- `/health` 依赖 SigNoz，把“进程是否正常”和“SigNoz 是否可用”混在一个信号里。
- 出问题时没有排队长度、等待时间、失败原因的记录。

目的：把这些规则收进一个统一的调度器，让“卡住”和“误重启”从结构上不会发生；同时把并发和时长调高。

## 2. 目标、非目标、反目标

**目标**

- 每次工具调用有且只有一个截止时间，排队、查询、重试、分段都从这一个时间里扣。
- 排队有上限，满了立即返回明确的错误。
- 调用方断开后，这次调用占用的排队位置和正在跑的查询立即释放。
- SigNoz 不可用时快速返回明确的错误，不让每个请求等满超时。
- 容器的存活信号（`/health`）不依赖 SigNoz；SigNoz 是否可用由单独的就绪信号（`/ready`）报告。
- 同时查询数 4 → 8，单条查询上限 45 秒 → 90 秒，单次调用总预算 50 秒 → 180 秒。
- 长调用通过公网入口不再被 60 秒空闲超时切断。
- 出问题时，从日志和 `/health`、`/ready` 的响应体能直接看出原因。

**非目标**

- 不改工具列表、参数、工具描述和返回内容的结构。
- 不改缓存、相同请求合并（singleflight）、分段合并、日志精简的行为。
- 不改公共部署器、Nginx 路由、监控脚本、`source-mcp`。
- 不做多进程、不引入外部队列或存储、不新增依赖包。
- 不做“先提交、稍后取结果”的异步调用方式。

**反目标**（即使功能可用，出现以下情况也算失败）

- 因为 SigNoz 一侧的故障导致容器被标记 unhealthy 或被重启。
- 调用方已经断开，服务还在为它排队或查询。
- 队伍无限增长。
- 调用被入口切断，调用方连部分结果都拿不到。
- `/health` 的请求路径上有任何对 SigNoz 的访问。

## 3. 约束

- **公网入口**：`signoz-mcp` 走旧 Nginx 路由，部署器不管理它。响应超过 60 秒没有数据会返回 504（提交 `4a0dd05` 记录过这个问题）。
- **SigNoz 前面有 Cloudflare Access**：单条请求约 100 秒无响应会被切断。这是 Cloudflare 默认值，实际设置未确认。所以单条查询上限定为 90 秒。
- **Docker 健康检查由部署器生成**：每 30 秒在容器内请求 `/health`，4 秒超时，响应必须是 JSON 且 `ok` 不为 `false`，连续 3 次失败标记 unhealthy。部署器在替换容器前也会对旧容器检查 `/health`。
- **镜像冒烟测试只有合成的 MCP 密钥**，没有 `SIGNOZ_API_KEY`，此时 `/health` 必须返回正常。
- **调用方**：
  - `source-mcp` 通过本机 `http://127.0.0.1:8098/mcp` 调用 `sz_run`，依赖 `{"success": true, "data": [...]}` 格式。它发送 `Accept: application/json, text/event-stream`，并且能解析事件流响应（`source-mcp/src/source_mcp/runtime.py` 的 `_load_json_or_sse`）。它自身约 40 秒超时，所以会先于 180 秒预算断开，断开后调用被取消。
  - Zendesk SaaS Agent 和 OpenConnector 经公网入口调用，它们的超时设置未知。
- **单条查询从未部署过 60 秒以上**：`4a0dd05` 之前是 60 秒，之后是 45 秒，CLI 写死 60 秒。一条查询能否经 SigNoz 跑过 60 秒没有验证过（见第 10 节）。
- 运行环境不变：Python 3.12、FastAPI、httpx、单进程单事件循环、host 网络、端口 8098。
- 仓库规范（`AGENTS.md`）：业务代码改动要通过 `uv run --locked pytest -q`、镜像构建和冒烟测试；依赖不变则不动 `uv.lock`。

## 4. 考虑过的方案

1. **在现有结构上补规则**。给单次查询加总时间上限、排队加上限、断开取消、拆分存活与就绪、加日志。改动最小。缺点：规则仍散在三个文件，分段和单次仍是两套超时逻辑；时长受公网入口 60 秒限制，调不上去。
2. **统一调度器**。所有查询走同一个入口，一个截止时间贯穿全程。解决结构问题，并发可以调高。缺点：单次调用总时长仍受公网入口 60 秒限制。
3. **统一调度器加响应心跳（已选定）**。在方案 2 基础上，长调用期间定时向调用方发送心跳，入口不会因为空闲而断开。这是不改 Nginx 就能调高时长的唯一办法。代价是多一段传输层代码，并且要求调用方声明支持流式响应。

选方案 3 的原因：用户要求调高时长，方案 1 和 2 在公网入口上做不到。

## 5. 设计

### 5.1 一次调用的经过

```
tools/call 进来
  → 鉴权、解析参数（不变）
  → 定截止时间（支持心跳的调用方 180 秒，否则 50 秒）
  → 工具生成查询计划（不变）
  → 每条查询：
       缓存命中 → 直接返回（不变）
       SigNoz 熔断中 → 立即返回 SZ_UNAVAILABLE
       有空位 → 执行，超时 = min(90 秒, 剩余时间)
       无空位且队伍未满 → 排队，最多等到截止时间
       队伍已满 → 立即返回 SZ_BUSY
  → 合并结果、精简（不变）
  → 返回；超过 15 秒未完成则切换为心跳响应
调用方中途断开 → 取消这次调用的全部排队和查询
```

### 5.2 截止时间

- 每次 `tools/call` 在入口处确定一个截止时间，之后不再延长。
- 预算取决于调用方：请求头 `Accept` 包含 `text/event-stream` 的用 `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS`（180），否则用 `SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS`（50，保证在入口 60 秒限制内返回）。
- 排队、每条查询、重试等待、分段调度都从这一个截止时间里扣。单次查询和分段查询用同一套规则，`executor.py` 不再自己计算总预算。
- 单条查询的超时为 `min(SIGNOZ_MCP_TIMEOUT_SECONDS, 剩余时间)`。
- 剩余时间不足 1 秒时不再发起新查询。
- 超时的错误码：
  - 不分段的调用：查询已经发出但没跑完，返回 `SZ_TIMEOUT`，并附带现有的“缩小时间窗口”建议。时间在排到之前就用完，返回 `SZ_TOTAL_TIMEOUT`。
  - 分段调用：保持现有语义。子窗口撞到单条查询上限记为 `SZ_TIMEOUT`，整体预算用完记为 `SZ_TOTAL_TIMEOUT`，照常返回部分结果和剩余窗口建议。

### 5.3 调度器：准入、排队、并发

- 所有发往 SigNoz 的查询都经过调度器，探测除外（见 5.6）。
- 同时执行数上限 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS`（8）。
- 等待队列先进先出，长度上限 `SIGNOZ_MCP_QUEUE_LIMIT`（32）。队伍已满时立即返回 `SZ_BUSY`。
- 排队等待到截止时间仍未排到，返回 `SZ_TOTAL_TIMEOUT`。
- 等待中的调用被取消时不得占用或泄漏执行名额。
- 分段调用同时最多提交 `SIGNOZ_MCP_CHUNK_CONCURRENCY`（2 → 4）条子查询，这是现有执行器的行为。因此一次调用最多占 4 个名额，不需要额外的公平机制。
- 缓存和相同请求合并位于调度器之前，行为不变：缓存命中不占名额；合并的查询沿用发起者的截止时间；最后一个等待者离开时才取消。
- 重试规则统一：单次和分段都一样，连接类失败（连接超时、网络错误、5xx、连接池超时）在剩余时间足够时重试一次，间隔 0.1 秒。`SZ_BUSY`、`SZ_UNAVAILABLE`、读超时不重试。

### 5.4 取消

- 调用方断开连接时，取消这次调用：移出等待队列，中止正在进行的 SigNoz 请求。
- 普通 JSON 响应和心跳响应两条路径都要支持。
- 被多个调用共享的查询，只有最后一个等待者离开时才取消（现有行为）。
- 审计日志沿用现有的 `error: "CANCELLED"`。

### 5.5 上游状态：结果分类、client 重建、熔断

每次 SigNoz 请求（查询和探测）的结果归为以下一类。

【我的判断】分类看“是谁回答的”，不只看状态码。响应体是 SigNoz 格式的 JSON（带 `status` 字段）就算 SigNoz 自己的回答，不论状态码是多少。这样慢查询和写错的 SQL 不会被当成 SigNoz 不可用。

| 类别 | 判定 | SigNoz 是否存活 | 对外错误码 |
|---|---|---|---|
| `ok` | 2xx 且结果有效 | 是 | 成功 |
| `rejected` | SigNoz 格式的错误响应（任何状态码，例如 SQL 写错、内存超限）；其他 4xx；2xx 但内容不是有效 JSON | 是 | `SZ_NONZERO` / `SZ_BAD_JSON` |
| `timeout` | 客户端的连接、读、写超时，或被截止时间切断；HTTP 504、524、408；SigNoz 错误响应的 `errorType` 为 `timeout` 或 `canceled` | 未知 | `SZ_TIMEOUT` |
| `pool_timeout` | 等不到空闲连接 | 未知 | `SZ_POOL_TIMEOUT` |
| `unreachable` | 连接被拒、DNS 失败、连接中断 | 否 | `SZ_NONZERO` |
| `gateway` | 不带 SigNoz 格式响应体的其他 5xx（例如 Cloudflare 的 502、52x 页面）；3xx 跳转（例如 Cloudflare Access 登录页） | 否 | `SZ_NONZERO` |

- `errorType` 的取值按 SigNoz 的错误类型命名，没有在生产验证过。匹配不上时按 `rejected` 处理。
- 重试（见 5.3）只针对 `unreachable`、`gateway`、`pool_timeout` 和连接超时。HTTP 504、524、408 属于 `timeout`，不重试。

**`timeout` 请求头**【我的判断】：每条查询请求带请求头 `timeout: <单条查询超时，向上取整的秒数>`。据我了解 SigNoz 的查询服务默认只允许请求跑 60 秒，可以用这个请求头调高；这一点在本仓库无法验证。SigNoz 不认识这个头就会忽略，没有副作用。

**client 重建**（保持 PR #54 的行为）：同一个 client 连续 3 次 `timeout` 或 `pool_timeout` 后换新 client；旧 client 上的请求跑完再关闭；任何 HTTP 响应清零计数。这里的 `timeout` 只算客户端自己的超时，不算 HTTP 504、524、408（它们是收到了响应）。

**熔断**：

- 计入的失败：探测的任何非 `rejected` 失败；查询的 `unreachable`、`gateway`、`pool_timeout` 和连接超时。
- 查询的 `timeout`（读超时、504、524、408）不计入，也不清零。慢查询不等于 SigNoz 不可用。
- 连续计入 `SIGNOZ_MCP_BREAKER_FAILURES`（3）次后打开。设为 0 表示禁用熔断。
- 打开期间：
  - 新提交和仍在排队的查询立即返回 `SZ_UNAVAILABLE`，不放行任何试探性查询；
  - 已经在执行的查询跑到自己的超时为止。
- 【我的判断】关闭：任何 `ok` 或 `rejected` 都清零并关闭熔断，不论来自探测，还是来自打开时已在执行的查询。
- 【我的判断】打开的那一刻立即触发一次探测，之后按 `SIGNOZ_MCP_PROBE_RETRY_SECONDS` 的间隔探测，直到关闭。这样误触发或瞬时故障后，恢复只需要一次探测往返。

### 5.6 后台探测、`/health`、`/ready`

**后台探测**

- 服务启动时开始，立即执行一次，之后每 `SIGNOZ_MCP_PROBE_INTERVAL_SECONDS`（30）一次；上一次探测失败或熔断处于打开状态时，改为每 `SIGNOZ_MCP_PROBE_RETRY_SECONDS`（5）一次。熔断打开时立即补一次探测。
- 用共享 client 执行 `SELECT 1 AS ok`，超时 `SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS`（5）。
- 不经过调度器。连接池大小为 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS + 1`，多出的一个留给探测。
- 探测结果计入 client 重建和熔断。
- 探测循环遇到异常要记录并继续，不能退出。
- 未配置 `SIGNOZ_API_KEY` 时不探测。

**`/health`（存活，Docker 健康检查用）**

- 不访问 SigNoz，不等待任何 I/O。
- 正常返回 200：`{"ok": true, "signoz": "ok|failing|unconfigured|starting", "breaker": "closed|open", "running": N, "queued": N, "client_rebuilds": N}`。
- 只有重启能解决的问题才返回 503：HTTP client 未运行（`NO_CLIENT`），或探测任务意外退出（`PROBE_STOPPED`）。
- 进程卡死时不会响应，Docker 探测自然超时。

**`/ready`（就绪）**

- 最近一次探测成功返回 200，否则 503。
- 响应体带最近一次探测的类别、`code`、`error`、距今秒数，以及与 `/health` 相同的计数。
- 未配置 `SIGNOZ_API_KEY` 返回 503 `NOT_CONFIGURED`；尚未完成第一次探测返回 503 `STARTING`。
- 和 `/health` 一样不需要鉴权，不经公网暴露。

### 5.7 响应心跳

- 只用于 `POST /mcp` 的 `tools/call`，且请求头 `Accept` 包含 `text/event-stream`。其他方法和其他调用方保持普通 JSON 响应。
- 调用在 `SIGNOZ_MCP_HEARTBEAT_SECONDS`（15）内完成：按普通 JSON 返回，和现在完全一样。
- 超过 15 秒仍未完成：改为返回 `200 text/event-stream`，响应头带 `Cache-Control: no-cache` 和 `X-Accel-Buffering: no`。
  - 每 15 秒发送一行 `: ping`。
  - 如果请求带了 `params._meta.progressToken`，每次心跳同时发送一条 `notifications/progress` 消息，`progress` 为已用秒数。
  - 完成时发送 `event: message`，`data` 是与普通 JSON 路径完全相同的 JSON-RPC 响应，然后关闭。
- 这符合 MCP Streamable HTTP（2025-03-26）：声明接受 `text/event-stream` 的客户端必须同时支持两种响应。
- `GET /mcp` 和 `/sse` 两个现有接口不变。

### 5.8 ClickHouse 侧执行上限（默认关闭，需验证）

- 开关 `SIGNOZ_MCP_SERVER_SIDE_LIMIT`，默认 `false`。
- 打开后，服务自己生成的 SQL（结构化工具和 `sz` 的固定命令）末尾追加 `SETTINGS max_execution_time = <单条查询超时，向上取整>`。调用方通过 `sz_run query` 传入的 SQL 不修改。
- 目的：调用被放弃后，ClickHouse 里的查询也停下来。
- 默认关闭的原因：SigNoz 是否原样传递 `SETTINGS` 没有验证过，实现者没有生产凭据。上线后用 `sz_run ["query", "SELECT 1 SETTINGS max_execution_time = 5"]` 验证，通过后再打开。

### 5.9 错误码

返回结构 `{"success": false, "code": ..., "error": ...}` 不变。新增两个码，其余沿用。

| 错误码 | 含义 | 新增 |
|---|---|---|
| `SZ_BUSY` | 队伍已满，稍后重试 | 是 |
| `SZ_UNAVAILABLE` | SigNoz 当前不可用（熔断中），带最近一次失败原因 | 是 |
| `SZ_POOL_TIMEOUT` | 等不到空闲连接 | 否（PR #54） |
| `SZ_TIMEOUT` | 单条查询超时 | 否 |
| `SZ_TOTAL_TIMEOUT` | 单次调用总预算用完 | 否 |
| `SZ_NONZERO`、`SZ_BAD_JSON`、`BAD_ARGUMENTS` | 不变 | 否 |

### 5.10 配置

| 环境变量 | 现在 | 新默认值 | 说明 |
|---|---|---|---|
| `SIGNOZ_MCP_MAX_CONCURRENT_RUNS` | 4 | 8 | 同时查询数 |
| `SIGNOZ_MCP_QUEUE_LIMIT` | 无 | 32 | 排队上限 |
| `SIGNOZ_MCP_TIMEOUT_SECONDS` | 45 | 90 | 单条查询上限 |
| `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS` | 50 | 180 | 单次调用总预算（支持心跳的调用方） |
| `SIGNOZ_MCP_PLAIN_TOTAL_TIMEOUT_SECONDS` | 无 | 50 | 单次调用总预算（普通 JSON 调用方） |
| `SIGNOZ_MCP_HEARTBEAT_SECONDS` | 无 | 15 | 心跳间隔，也是切换为心跳响应的阈值 |
| `SIGNOZ_MCP_CHUNK_CONCURRENCY` | 2 | 4 | 分段调用同时提交的子查询数 |
| `SIGNOZ_MCP_PROBE_INTERVAL_SECONDS` | 无 | 30 | 探测间隔 |
| `SIGNOZ_MCP_PROBE_RETRY_SECONDS` | 无 | 5 | 探测失败后的间隔 |
| `SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS` | 3（原 `HEALTH_TIMEOUT`） | 5 | 探测超时 |
| `SIGNOZ_MCP_BREAKER_FAILURES` | 无 | 3 | 熔断阈值，0 为禁用 |
| `SIGNOZ_MCP_SERVER_SIDE_LIMIT` | 无 | false | 见 5.8 |
| `SIGNOZ_MCP_POOL_TIMEOUT_SECONDS` | 5 | 5 | 不变 |
| `SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES` | 3 | 3 | 不变 |

- `SIGNOZ_MCP_HEALTH_TIMEOUT_SECONDS` 删除，由 `SIGNOZ_MCP_PROBE_TIMEOUT_SECONDS` 取代。它从未写入 `deploy/runtime.json`。
- `deploy/runtime.json` 里已有的三项改为新值：`MAX_CONCURRENT_RUNS=8`、`TIMEOUT_SECONDS=90`、`TOTAL_TIMEOUT_SECONDS=180`。其余用代码默认值。不改 `deploy/targets.json`。
- `.env.example` 和 README 同步更新。
- 现有的回归测试 `test_deployed_budgets_return_before_a_60s_proxy_timeout` 改为保证：普通 JSON 调用方的预算小于 60 秒，心跳间隔小于 60 秒。

### 5.11 日志

- 运行日志输出到 stderr（logger `signoz_mcp.runtime`），每个事件一行：
  - SigNoz 探测由成功转为失败（带类别、`code`、`error`），以及恢复（带中断时长）；
  - 熔断打开、关闭；
  - client 重建；
  - 因队满拒绝调用（合并输出，每 10 秒最多一行，带次数）。
- 审计日志（stdout，每次 `tools/call` 一行）格式和隐私规则不变，只新增一个字段 `queue_ms`：这次调用排队等待的总毫秒数。
- `/health` 和 `/ready` 的响应体提供当前执行数、排队数、重建次数、熔断状态。

## 6. 不变的部分

- 11 个工具的名称、参数、描述、只读标注。
- 返回内容：`window`、`chunking`、`partial`、`suggestion`、`compaction` 等字段。
- 缓存的容量、字节预算、TTL、相同请求合并。
- SQL 只读校验、参数校验。
- 鉴权、`initialize`、`tools/list`、`ping`、通知的处理。
- 部署契约：端口 8098、host 网络、健康路径 `/health`、镜像构建方式、依赖版本。

## 7. 测试与验证

- 全程测试先行。
- 调度器和上游状态用可控的假上游做单元测试，覆盖：
  - 截止时间贯穿排队和执行；排队等到截止时间；剩余不足 1 秒不发起；
  - 队满立即 `SZ_BUSY`；取消等待者不泄漏名额；先进先出；
  - 断开取消（JSON 路径和心跳路径）；共享查询只在最后一个等待者离开时取消；
  - 结果分类：504、524、408 记为 `timeout` 且不重试、不计入熔断；带 SigNoz 错误体的 5xx 记为 `rejected`；不带的 5xx 和 3xx 记为 `gateway`；
  - 查询请求带 `timeout` 请求头；
  - 熔断的打开、快速失败；打开时立即探测；探测成功关闭；打开时已在执行的查询返回响应也能关闭；查询读超时不触发熔断；
  - 探测循环遇到异常不退出；
  - `/health` 在 SigNoz 卡住、拒绝连接、返回 302 时都保持 200 且立即返回；`/ready` 相应变化；
  - 心跳：15 秒内完成返回普通 JSON；超过后切换为事件流；带 `progressToken` 时发进度通知；最终消息与 JSON 路径一致；
  - 普通 JSON 调用方的预算为 50 秒。
- 现有 223 个测试继续通过。预期需要修改的只有：连接池大小断言（5 → 9）、PR #54 的 `/health` 探测测试（改为针对后台探测和 `/ready`）、部署预算回归测试、依赖 `run_single` / `run_chunk` 签名的测试。
- 镜像构建并通过 `deploy/smoke_image.py signoz-mcp`。
- 容器内端到端：接一个可切换的假 SigNoz（正常、卡住、拒绝连接、返回 302、慢），验证上述行为，并用部署器生成的健康检查命令确认全程退出码为 0。
- `select_services` 只选中 `signoz-mcp`。

## 8. 上线注意

- 部署器替换前会检查旧容器的 `/health`。线上当前版本的 `/health` 依赖 SigNoz，所以要在 SigNoz 可用时部署，否则会在预检阶段被拒绝。
- 上线后检查：`/ready` 返回 200；公网入口正确密钥的工具发现和错误密钥拒绝；用一次超过 60 秒的长聚合验证心跳确实穿过了公网入口。
- 用一条约 75 秒的查询同时验证两件事：`sz_run ["query", "SELECT sleepEachRow(3) FROM numbers(25) SETTINGS max_block_size = 1"]`。
  - 约 75 秒后成功：单条查询能跑过 60 秒，并且 SigNoz 会传递 `SETTINGS`，可以打开 `SIGNOZ_MCP_SERVER_SIDE_LIMIT`。
  - 约 60 秒处失败：SigNoz 一侧还有 60 秒限制，把 `SIGNOZ_MCP_TIMEOUT_SECONDS` 调回 55。
  - 立即报“睡眠时间超限”：SigNoz 没有传递 `SETTINGS`，`SIGNOZ_MCP_SERVER_SIDE_LIMIT` 保持关闭；单条查询能否过 60 秒需要换别的慢查询再验证。
- 监控脚本无需改动：`/health` 不再因 SigNoz 故障变为 unhealthy。如果希望 SigNoz 不可用时收到通知但不重启，可以让它另外检查 `/ready`。

## 9. 留给实现者决定的

- 模块和类的划分与命名。建议：传输层留在 `app.py`，调度器、上游状态各自独立成模块，`executor.py` 只保留分段与合并。
- 等待队列和执行名额的数据结构。
- 监听调用方断开的具体方式。
- 日志文案、测试辅助工具的写法。
- 是否保留 `_QueryRuntime` 这个名字。

## 10. 未确认的前提

这些只能在生产环境确认，都只影响配置数值，不影响结构：

1. Zendesk SaaS Agent 和 OpenConnector 的 MCP 客户端是否发送 `Accept: text/event-stream`，以及它们自己的超时。如果客户端超时小于 180 秒，要把 `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS` 调到它以下，否则客户端会先断开，拿不到部分结果。断开本身是安全的：调用会被取消。
2. Cloudflare 对 SigNoz 的单请求时限是否为默认的 100 秒。
3. ClickHouse 能否承受 8 个并发查询。
4. 旧 Nginx 路由是否尊重 `X-Accel-Buffering: no`（Nginx 默认尊重）。
5. SigNoz 是否原样传递 `SETTINGS max_execution_time`。
6. 单条查询能否经 SigNoz 跑过 60 秒，以及 `timeout` 请求头是否生效。如果不能，90 秒的上限实际只有 60 秒，需要把 `SIGNOZ_MCP_TIMEOUT_SECONDS` 调回 55。验证方法见第 8 节。
