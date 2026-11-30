# Zendesk KG MCP

历史工单知识库检索服务；源码、依赖、测试和运行配置均独立存放在本目录。使用官方 MCP Python SDK 2.3.0，以无会话 Streamable HTTP 提供 JSON 响应，并兼容项目部署器的直接 `tools/list` 检查。

## 连接与工具

- MCP URL：`https://zendesk.smlershou.top/zendesk-kg-mcp/mcp`
- 认证：`Authorization: Bearer <MCP 调用密钥>`，也支持 `X-API-Key`。
- 工具：`search_historical_tickets`。
- 上游固定为 `POST https://de-zendesk-kg.langgenius.app/v1/retrieval`，工具参数不能更改地址。

MCP 调用密钥与知识库 API Key 是两把独立密钥；调用方只使用 MCP 密钥。支持自定义 headers 的客户端可使用以下配置，按客户端格式调整外层结构：

```json
{
  "mcpServers": {
    "zendesk-kg": {
      "url": "https://zendesk.smlershou.top/zendesk-kg-mcp/mcp",
      "headers": {"Authorization": "Bearer <MCP 调用密钥>"}
    }
  }
}
```

检索示例：

```json
{
  "query": "redis cluster connection timeout",
  "topK": 3,
  "channels": ["issue_vector", "fulltext"],
  "channelWeights": {"issue_vector": 1.5},
  "filter": {"versions": ["v2.1"], "status": "closed", "keywords": ["redis"]},
  "include": ["parser", "fusion"],
  "orderBy": "rrfScore"
}
```

工具支持上游检索参数和本地响应选项。

| 参数 | 默认值与范围 |
| --- | --- |
| `query` | 必填，非空白字符串，最多 8192 字符 |
| `topK` | 3；1–20 |
| `vectorK` / `fulltextK` | 各 15；1–50 |
| `rrfK` | 60；正整数 |
| `channels` | 省略表示全部；`issue_vector`、`solution_vector`、`fulltext`、`keyword_graph` |
| `channelWeights` | 可选，各通道的非负有限权重 |
| `filter` | 可选，支持下述全部过滤项 |
| `include` | 默认不添加；`parser`、`fusion`、`graph`、`embedding2d`、`trace` |
| `orderBy` | `rrfScore`；也支持 `createdAt`、`priority` |
| `allowVersionFamilyFallback` | false；是否允许扩展到版本家族 |
| `recommendedLinkK` | 3；1–10 |
| `compact` | false。开启时返回核心工单字段、`searchId` 和推荐链接，省略 `include` 指定的扩展块 |
| `maxSummaryChars` | 可选，1–8192。限制每段问题摘要和方案摘要的字符数，精简模式默认各最多 1000 字符 |
| `excludeAttemptedOnly` | false。客户端在检索后剔除 `resolutionStatus="attempted"` 的工单，保留其余状态。结果数量可能少于 `topK`，推荐链接保持上游返回值 |
| `forceRefresh` | false。开启时跳过已存缓存，可复用同一查询正在进行的上游请求 |

`filter` 支持 `versions`（任一匹配）、`priority`（urgent/high/normal/low）、`status`、`handledBy`、`keywords`（全部匹配）、`createdAfter`、`createdBefore`。过滤发生于上游融合之后。日期支持 ISO 8601 日期或时间，时间范围必须有序；无时区值按 UTC 比较。列表上限 50 项，每个过滤字符串上限 512 字符。

上游索引混含 SaaS 和 Enterprise 工单，缺少服务端 `edition` 过滤。引用历史工单前需要核对当前环境、版本和证据。`resolutionStatus="attempted"` 表示曾尝试处理，是否解决仍需核实。`rrfScore` 仅用于同次查询排序，`confidence` 是启发式值。

结果同时放在 MCP `structuredContent` 和 JSON 文本内容中。默认保留原始 `results`、`recommendedLinks`、版本约束、fallback 信息及请求的可选块。返回的 `searchId` 由上游生成，缺失时仍保留有效结果。空结果是成功响应。缓存命中增加 `cached: true`，并沿用缓存中的 `searchId`。本服务封装上游检索接口。

## 本地运行与测试

```sh
uv sync --locked --all-extras --all-groups
uv run --locked pytest -q
cp .env.example .env
# 在未提交的 .env 中填写两把不同的密钥。
uv run --locked --env-file .env zendesk-kg-mcp
```

`GET /health`（仅精确路径，含 HEAD）无需鉴权，仅返回 `{"ok": <bool>, "service": "zendesk-kg-mcp"}`，检查进程与必要配置，不调用上游，不含密钥或上游信息；Nginx 不公开该接口。`/mcp` 及其他路径仍需鉴权，缺少或错误密钥返回 401。生产验收另外进行一次真实工具调用。所有自动测试使用合成密钥与模拟上游，覆盖官方 MCP 客户端通过真实 HTTP 的发现和调用、全参数传递、参数校验、权限拒绝、上游错误和响应大小限制。

上游调用使用共享连接池。总超时默认 45 秒，建连和等待连接池各 5 秒，写入 10 秒，读取由 `ZENDESK_KG_MCP_TIMEOUT_SECONDS` 配置。建连故障及 502、503、504 可在总预算内短暂退避后重试一次。上游地址固定，响应默认上限 2 MiB。图谱或 trace 过大时可缩小 `topK`、减少 `include` 或启用 `compact`。

错误结果包含 `isError: true` 和脱敏错误代码。参数校验仅返回已知字段路径和原因。上游 400 可返回固定白名单中的 `upstreamCode`，429 可返回数字秒数 `retryAfterSeconds`。每次工具查询记录耗时、请求条数、结果数、上游状态、错误码及缓存命中状态。日志字段仅包含这些运行指标。

进程内缓存默认保留成功响应 180 秒，最多 128 条，按最近使用顺序淘汰。通过 `ZENDESK_KG_MCP_CACHE_TTL_SECONDS=0` 可关闭缓存，并发相同请求仍会合并。`ZENDESK_KG_MCP_ALLOWED_HOSTS` 接受 JSON 字符串数组，例如 `["mcp.internal.example", "mcp.internal.example:*"]`，这些主机名会追加到内置 Host 白名单。Origin 校验继续使用既有允许名单。

## 密钥与自动部署

`deploy/runtime.json` 引用本服务专属 GitHub Actions Secrets：

| Secret | 用途 |
| --- | --- |
| `MCP_ZENDESK_KG_MCP__ZENDESK_KG_MCP_API_KEY` | 调用本 MCP 的独立认证密钥 |
| `MCP_ZENDESK_KG_MCP__ZENDESK_KG_MCP_UPSTREAM_API_KEY` | 用户提供的知识库检索 API Key |

真实值不进入源码、镜像、测试、日志或 artifacts。推送本目录到 `main` 后，现有 CI 自动发现并只部署本服务，无需修改公共名单、工作流或原有 8 个 MCP。首次部署自动分配主机空闲端口并生成独立 Nginx 路由；容器固定监听 `0.0.0.0:8000`，以 UID 10001 运行，不挂载主机数据。后续更新复用分配端口。

构建依赖来自 `uv.lock`，运行清单用 `uv export --locked --no-dev --no-emit-project --no-hashes --format requirements-txt --output-file requirements.runtime.txt` 生成。部署与回滚规范见根目录 `AGENTS.md` 和 `deploy/README.md`。

协议实现参考 [官方 MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)，上游接口契约来自本任务中用户提供的 retrieval API 文档。
