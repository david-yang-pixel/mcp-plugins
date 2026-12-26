# zendesk-mcp

从腾讯云当前 `zendesk-mcp` 运行容器整理的独立 MCP 项目。端口：`8100`。全部业务代码位于本目录 `src/zendesk_mcp/`，不依赖兄弟目录。

## 开发和测试

```bash
uv sync --locked --extra dev
uv run --locked --extra dev python -m pytest
cp .env.example .env
# 填写本地凭证后启动
uv run --locked zendesk-mcp
```

使用 Python 3.12。

## Zendesk 认证（OAuth）

Zendesk 将在 2027-04-30 停用 Support API token。生产环境使用 `ZENDESK_AUTH_MODE=oauth`，授权流程内置在 MCP 中，只需在首次部署后登录一次：

1. 调用工具 `zendesk_auth_start`，得到 Zendesk 授权链接（10 分钟内有效）。
2. 在浏览器打开链接，用本 MCP 要代表的 Zendesk 账号登录、完成双重验证并允许访问。
3. 浏览器会跳到 `http://127.0.0.1:8765/callback?code=...&state=...`，页面打不开属于正常现象。复制地址栏中的完整地址。
4. 调用 `zendesk_auth_complete`，参数 `callback_url` 填入该地址。成功后返回授权的用户 ID 和姓名。
5. 用 `zendesk_auth_status` 或 `/health` 确认 `authorized` 为 `true`。

实现说明：

- 使用团队公开 PKCE 客户端 `dify_zendesk_cli`（回调地址 `http://127.0.0.1:8765/callback`，与 `zd auth login` 相同），不需要 client secret、CLI 或 GitHub Secret。PKCE 校验码只保存在服务器，复制出来的授权码一次性、几分钟内过期，单独泄露也无法换取令牌。
- 申请的 scope 仅限工具所需：`read tickets:read tickets:write users:read hc:read ticket_views:read groups:read ticket_attachments:read`（可用 `ZENDESK_OAUTH_SCOPE` 覆盖）。
- 令牌保存在持久化目录 `/var/lib/mcp/oauth/credentials.json`（服务器 `/opt/mcp-plugins/data/zendesk-mcp/oauth/`，权限 0600）。每次刷新都轮换 refresh token；重新部署不影响已保存的授权。
- 后台每小时检查一次，超过 `ZENDESK_OAUTH_KEEPALIVE_HOURS`（默认 24）未刷新即主动刷新，避免空闲 30 天后 refresh token 过期。授权失效时，Zendesk 工具会返回"请调用 `zendesk_auth_start`"的错误，重新登录即可。
- 首次授权的 Zendesk 用户会被锁定，之后重新授权必须是同一用户；确需更换时设置 `ZENDESK_OAUTH_EXPECTED_USER_ID` 为新用户 ID 并部署。每次成功授权都写入审计日志（只记录用户 ID）。
- 访问令牌只发送到 `https://<子域名>.zendesk.com`，附件 CDN 等其他主机不会收到；遇到 401 会强制刷新一次再重试。工具结果、日志和 `/health` 不包含任何令牌、授权码或校验码。

所有工单修改都以授权人的 Zendesk 身份记录。

OAuth 模式不读取 `ZENDESK_API_TOKEN`，也不需要 `ZENDESK_EMAIL`；`deploy/runtime.json` 已不再映射 `ZENDESK_API_TOKEN`。`/health` 的 `zendesk_configured` 只取决于 OAuth 授权状态。需要临时回退到 API token 时，把 `deploy/runtime.json` 中 `ZENDESK_AUTH_MODE` 改为 `api_token`，在 `secrets` 中重新加入 `ZENDESK_API_TOKEN`（GitHub Secret `MCP_ZENDESK_MCP__ZENDESK_API_TOKEN`）并部署；注意 Zendesk 会自动停用连续 30 天未使用的 API token。

## 工具注解与禁用工具

`tools/list` 为每个工具返回 MCP `annotations`（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint`）。只读工具集合唯一定义在 `src/zendesk_mcp/mcp_schema.py` 的 `READ_ONLY_TOOL_NAMES`，包括 `zendesk_auth_status`；`add_internal_note`、`update_ticket_status`、`update_ticket_metadata` 及 `zendesk_auth_start`、`zendesk_auth_complete` 标记为非只读。

`ZENDESK_MCP_DISABLED_TOOLS` 填写逗号分隔的工具名（允许空格，留空表示不禁用）。名称可带或不带 `zendesk_` 前缀，例如 `auth_start` 与 `zendesk_auth_start` 等价；无法识别的名称会被忽略。被禁用的工具不会出现在 `tools/list` 中，调用时返回与不存在的工具相同的 `unknown tool` 错误。生产配置当前禁用 `search_help_center,get_article`。

## 工单读取与附件

- `get_ticket`、`get_ticket_comments`、`get_ticket_conversation_log`、`list_tickets`、`search_tickets` 和 `get_view_tickets` 默认启用 `compact`。需要完整 Zendesk 字段时传 `compact=false`。带状态过滤的 `list_tickets` 在 `tickets` 和旧版 `results` 中提供相同的工单列表。
- `get_ticket(include_context=true)` 在 `data.context` 返回 Zendesk 同次请求带回的请求者、处理人、组织和组。可使用 `get_organization` 按 ID 单独读取组织。`comments_has_more` 表示还有评论页。
- 文本附件在 `data.text` 返回 UTF-8 文本，默认预览 50,000 字符，可用 `max_text_chars` 调整。`truncated` 和 `total_chars` 分别标明是否截断和原字符数。二进制默认通过 MCP 媒体或资源块返回，旧客户端可在 `download_attachment` 中传 `include_base64_in_json=true` 读取 `data.data_base64`。
- `get_ticket(include_attachment_files=true)` 默认尝试下载前 8 个附件。`max_total_attachment_bytes` 默认为 15 MiB，可按需调低。`data.attachment_files` 包含已下载的文件信息与文本预览，`data.attachment_file_errors` 记录下载错误或超出预算的附件。
- `ZENDESK_MCP_REQUEST_TIMEOUT_SECONDS` 为工具调用设置共享的上游请求截止时间。连接、读取和退避使用剩余预算。向 `ZENDESK_MCP_ALLOWED_CUSTOM_FIELD_IDS` 配置字段 ID 列表或 `*` 后可修改对应自定义字段。

### 重复读取与时效

单进程部署时，`get_ticket` 和 `get_ticket_comments` 默认复用最近 10 秒的原始 JSON。同一工单的相同请求只加载一次，组合查询可以复用单独读取的详情与评论首页。`include_context`、页码和每页条数独立区分，`compact` 在每次响应时应用。耗时较长的请求仍受工具调用的剩余时间限制。

- Zendesk 网页或其他服务的更新可能延迟最多 10 秒才可见。需要最新状态时传 `force_refresh=true`，这会清除同一工单的详情、评论和会话分页缓存。单独读取会话且未传版本时仍向 Zendesk 检查 `updated_at`。
- 状态、元数据和内部备注的写前检查（包括预演）总是读取实时工单。写入完成或发生异常后清除相关缓存，清除前已经发出的读取不能把旧数据重新写回。重新授权、凭据文件替换和权限错误会使旧结果失效。读取工单失败时不回退到过期结果。
- `ZENDESK_MCP_TICKET_CACHE_TTL_SECONDS` 可以缩短窗口，设为 `0` 可关闭详情及评论缓存。有效期也受通用 `ZENDESK_MCP_CACHE_TTL_SECONDS` 限制。多个 worker 无法互相清除本地副本，因此仅在 `ZENDESK_MCP_WORKERS=1` 时启用这两类缓存。
- 每进程的全部读取缓存共用 `ZENDESK_MCP_CACHE_MAX_ENTRIES`（默认 256 条）和 2 MiB 序列化内容预算。先淘汰过期条目，再按写入顺序淘汰。单项超过 256 KiB 时照常返回但不缓存。此预算不包括键、Python 对象开销和处理中的请求。附件文件和最终 MCP 响应不进入缓存。

## 请求耗时与离线对比

`tools/call` 在处理请求的工作线程里直接生成 JSON 响应，保留 MCP 的文本、结构化数据和附件块，省去 FastAPI 对结果的额外递归转换。需要同时读取评论和会话时，可用 `get_ticket(include_comments=true, include_conversation_log=true)`。服务先获取工单，再并行读取评论和会话，使用工单的 `updated_at` 校验会话缓存版本。

通过鉴权、工具名单与参数对象检查的请求会在 Uvicorn 的 INFO 日志中记录 `tool_call name=get_ticket success=True elapsed=0.123`。耗时按秒计算，包含排队、上游调用和响应编码，不含响应传输。计时日志不记录工单号、参数、结果或凭据。

在本服务目录运行以下命令。比较时将 `BASE_SRC` 指向旧版本的 `zendesk-mcp/src` 目录。两次运行使用同一份基准与依赖。

```bash
uv sync --locked --all-extras --all-groups
PYTHONPATH="$BASE_SRC" .venv/bin/python -B benchmarks/bench_http.py
PYTHONPATH="$PWD/src" .venv/bin/python -B benchmarks/bench_http.py
```

脚本通过 HTTPX 的进程内 ASGI 传输调用 `POST /mcp`，使用合成工单、100 条评论和 100 条会话事件替代 Zendesk 客户端的上游返回。每项预热 5 次，串行测量 100 次，输出来源文件、P50、P95、每秒请求数、响应字节数和 SHA-256。先核对来源路径和两版响应摘要，再比较性能。耗时包含鉴权、工具处理、字段精简和响应编码，未计入真实网络、Zendesk 等待和 Uvicorn 日志输出。

### 复测详情和评论

在 Linux 上从服务目录运行以下命令，`BASE_SRC` 指向对比版本的 `zendesk-mcp/src`。脚本使用合成工单和每页 100 条评论，在 HTTPX 的 ASGI 传输上调用 MCP，仅模拟 Zendesk 的上游 GET。默认每个 GET 等待 250 ms。追加 `--loopback` 可通过本机 Uvicorn 测量完整的 HTTP 往返。每组先测首查，再统计重复请求的 P50、P95 和上游调用数。可用 `--delay-ms 0` 单测框架和处理成本。对比前先核对输出中的源码路径、字节数与响应摘要。

```bash
BASE_SRC="$BASE_SRC" .venv/bin/python -B benchmarks/bench_ticket_reads.py --repeats 30
BASE_SRC="$PWD/src" .venv/bin/python -B benchmarks/bench_ticket_reads.py --repeats 30
BASE_SRC="$BASE_SRC" .venv/bin/python -B benchmarks/bench_ticket_reads.py --memory
BASE_SRC="$PWD/src" .venv/bin/python -B benchmarks/bench_ticket_reads.py --memory
```

`--memory` 在新进程中逐个读取 5,000 张不同工单的合成评论页，跳过网络等待，记录进程 RSS。该读数包含解释器、测试数据和工具处理开销。

## 审计日志

工单写操作和 OAuth 授权写入 `ZENDESK_MCP_AUDIT_LOG`（JSON Lines）。生产路径为 `/var/lib/mcp/logs/audit.jsonl`，对应持久化挂载 `@data/logs` → `/var/lib/mcp/logs`（服务器 `/opt/mcp-plugins/data/zendesk-mcp/logs/`），重新部署不会丢失。父目录不存在时自动创建；镜像以 root 运行，可写入部署器创建的 root 0700 目录。审计写入失败时，已经成功的操作返回 `audit_id: null`，服务记录一条警告。

## 构建

```bash
docker build -t zendesk-mcp:local .
```

Dockerfile 使用本目录完整源码和容器实际依赖版本，不依赖服务器上的旧镜像标签。生产配置、API 密钥、浏览器资料和业务数据应单独挂载，不能放入构建上下文。

## 版本来源

- 原镜像：`zendesk-mcp:accept-fix-20261012`。
- 镜像 ID：`sha256:08cf136ea5767039e6b7b7bcf3712793295f126b37817d8a2d28007088e682f3`。
- `baseline/runtime.json` 记录实际依赖与容器来源；`baseline/source-manifest.json` 记录原始文件哈希。
- `requirements.runtime.txt` 固定运行依赖；`pyproject.toml` 通过 constraints 保持同样版本。原锁文件和部署文本保存在 `baseline/`，不作为当前部署入口。
- 原功能说明见 [baseline/README.original.md](baseline/README.original.md)。
