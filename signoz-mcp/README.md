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

`signoz_aggregate_logs`、`signoz_aggregate_traces`、`signoz_query_metrics`、`signoz_list_services`、`signoz_get_field_values` 在窗口超过 `SIGNOZ_MCP_CHUNK_THRESHOLD_HOURS`（默认 48 小时）时，按 `SIGNOZ_MCP_CHUNK_HOURS`（默认 24 小时，内部边界对齐 UTC 零点）拆成多个子窗口，按最新窗口优先调度，以 `SIGNOZ_MCP_CHUNK_CONCURRENCY`（默认 2）有限并发执行后合并。

- 可精确合并：`count`、`sum`（求和）、`min`、`max`、`avg`（子窗口返回 sum/count 后再相除）、指标 `latest`（取时间最新的样本）。分组和 `time_series` 按分组键或时间桶合并。内部边界使用左闭右开，整体终点包含在查询内。
- 每个子窗口使用 `SIGNOZ_MCP_CHUNK_ROW_LIMIT`（默认 10000）行上限；任一子窗口达到上限时返回 `chunking.approximate: true`。
- `p50`…`p99` 与 `count_distinct` 无法跨子窗口合并，仍按单次查询执行，并在返回的 `chunking.reason` 中说明。
- 总预算默认 50 秒。分片使用单片超时和剩余预算中较短的时长。瞬时 5xx 和连接错误最多重试一次。单片失败后继续查询其他分片，并通过 `partial.data`、`partial.completedWindows` 和 `partial.remainingWindows` 返回部分结果。超时还会提供 `suggestion`。窗口列表超过上限时带有 `windowsTruncated` 和 `totalWindows`。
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
| `SIGNOZ_MCP_CHUNK_CONCURRENCY` | `2` | 单次请求内子窗口并发数（同时受 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS` 限制） |
| `SIGNOZ_MCP_CHUNK_ROW_LIMIT` | `10000` | 每个子窗口的行上限 |
| `SIGNOZ_MCP_TOTAL_TIMEOUT_SECONDS` | `50` | 分段查询总预算，包含排队、HTTP 请求与重试退避 |
| `SIGNOZ_MCP_POOL_TIMEOUT_SECONDS` | `5` | 等待空闲连接的上限，超时返回 `SZ_POOL_TIMEOUT`（与查询超时 `SZ_TIMEOUT` 区分） |
| `SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES` | `3` | 连续出现几次连接池超时或请求超时后重建 HTTP client |
| `SIGNOZ_MCP_HEALTH_TIMEOUT_SECONDS` | `3` | `/health` 中 `SELECT 1` 的超时，需小于容器健康检查的 4 秒 |
| `SIGNOZ_MCP_HISTORY_CACHE_TTL_SECONDS` | `120` | 历史 UTC 自然日分片缓存时间，设为 0 禁用历史分片缓存 |
| `SIGNOZ_MCP_CACHE_MAX_ENTRY_BYTES` | `524288`（512 KiB） | 每条缓存结果的最大 UTF-8 JSON 字节数，设为 0 禁用缓存 |
| `SIGNOZ_MCP_CACHE_MAX_TOTAL_BYTES` | `16777216`（16 MiB） | 每个进程的缓存结果总字节预算，设为 0 禁用缓存 |
| `SIGNOZ_MCP_TS_BUCKET_PRUNING` | `true` | 是否在结构化 SQL 附加 `ts_bucket_start` 条件 |
| `SIGNOZ_MCP_LOG_COMPACT_DENYLIST` | 见 `settings.py` | compact 时删除的属性键，逗号分隔 |
| `SIGNOZ_MCP_LOG_MAX_FIELD_CHARS` | `4000` | compact 时单个字符串截断长度 |
| `SIGNOZ_MCP_LOG_MAX_RESPONSE_CHARS` | `50000` | 紧凑日志工具结果的字符预算 |

所有工具都在 `tools/list` 中声明 `annotations.readOnlyHint: true`、`destructiveHint: false`。OpenConnector 等客户端据此判断读写，未声明时新工具会被当作 write 并要求确认。

### 连接池与健康检查

- 每个 SigNoz 请求使用 `httpx.Timeout(SIGNOZ_MCP_TIMEOUT_SECONDS, connect=5, pool=SIGNOZ_MCP_POOL_TIMEOUT_SECONDS)`。连接池耗尽时，请求在 5 秒内返回 `SZ_POOL_TIMEOUT`（可重试），不会等到 45 秒后被报成查询超时 `SZ_TIMEOUT`。
- 同一个 client 连续出现 `SIGNOZ_MCP_CLIENT_RESET_AFTER_FAILURES` 次连接池超时或请求超时后，自动换用新 client，并在 stderr 输出一条 warning。旧 client 上正在执行的查询照常完成，最后一个结束后才关闭。只要收到 SigNoz 的任何 HTTP 响应（包括 4xx/5xx），计数就清零；连接被拒绝等网络错误不计入。
- 连接池大小为 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS + 1`。查询受并发限制最多占用 `SIGNOZ_MCP_MAX_CONCURRENT_RUNS` 个连接，多出的一个留给健康检查，避免繁忙时误报。
- `/health` 用同一个 client 执行 `SELECT 1 AS ok`：成功返回 `200 {"ok": true, "signoz": "ok", "client_rebuilds": N}`，失败返回 `503 {"ok": false, "signoz": "failed", "code": ..., "error": ...}`。部署器把它作为 Docker 健康检查（每 30 秒），健康检查失败同样计入重建计数，所以没有业务流量时坏掉的 client 也能自动替换。未配置 `SIGNOZ_API_KEY` 时（例如镜像冒烟测试）跳过探测，返回 `{"ok": true, "signoz": "unconfigured"}`。
- Docker 只标记 unhealthy，不会因此重启容器（`--restart always` 只在进程退出时生效）。

### 调用审计日志

每次 `tools/call` 由 `signoz_mcp.audit` logger 以 INFO 级别向 stdout 输出一行 JSON（格式与 difyctl-mcp 审计日志一致；`create_app()` 创建应用时配置该 handler，不依赖 uvicorn 日志配置），例如：

```json
{"time": "2026-11-11T08:00:00Z", "tool": "signoz_search_logs", "duration_ms": 812, "outcome": "success", "error": null, "response_chars": 5321, "args": {"keys": ["deployment", "environment", "searchText", "tenant", "timeRange"], "values": {"deployment": "dify-api", "environment": "production", "timeRange": "1h"}}}
```

- `outcome` 为 `success`/`failed`；`error` 为失败时的错误代码（如 `BAD_ARGUMENTS`、`SZ_TIMEOUT`，未预期异常为 `INTERNAL_ERROR`），成功为 `null`；`response_chars` 为返回文本长度。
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
