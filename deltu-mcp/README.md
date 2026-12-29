# Deltu MCP

封装 Deltu CLI 1.1.0。远程 Streamable HTTP 使用 MCP OAuth，每次授权都有独立的 CLI 登录、草稿和令牌。HTTP 端提供 13 个业务工具。单人本地 stdio 复用当前系统用户的 CLI，另提供两个登录工具。

## 远程连接

部署后，在支持 OAuth 的 MCP 客户端中添加 `https://zendesk.smlershou.top/deltu-mcp/mcp`，选择 OAuth。无需向用户分发服务密钥。

1. 在浏览器核对客户端、回调地址和权限，点击“开始登录”。
2. 保持授权页打开，按提示依次打开公司登录页和 Deltu 连接页。核对两次验证码，使用同一账号确认。验证码仅在发起连接的浏览器中展示。
3. 回到授权页核对 Deltu 账号，点击“允许连接”。客户端获得该连接专属的 MCP 令牌。用 `deltu_whoami` 验证身份。
4. 删除连接时请让客户端调用撤销端点。要同时撤销 Deltu 侧的 Agent 授权，请在 Deltu 网页管理连接。授权到期后重新连接。

`deltu:read` 允许查询。`deltu:write` 允许查询、预览和提交。可见内容及反馈维护权限仍由 Deltu 判定。每次授权都从空目录登录，即使同一人连接多个客户端，也无法跨连接使用草稿。

如果两步验证后提示“当前账号不在允许列表中”，请只把原授权窗口显示的 Deltu 用户 ID 私下发给管理员。被拒绝的连接不会获得授权码，临时登录目录会被清除。管理员核实身份并更新允许列表后，从客户端重新连接。如果提示“无法确认 Deltu 账号”，请检查 `deltu --json whoami` 是否返回了有效的 `id`。请勿转发整段输出、验证码或令牌。

## 本地使用

需要 Python 3.12、uv 和 Node.js 22.1 或更高版本。通过有权限的浏览器下载私有 CLI。已安装并登录的用户可跳过前两行。

```bash
npm install -g /absolute/path/to/deltu-cli.tgz
deltu login
uv sync --locked --all-extras --all-groups
uv run --locked deltu-mcp stdio
```

示例 Codex 配置如下。把目录换成本机的绝对路径，确保 MCP 进程能从 PATH 找到 deltu 和 node。也可用 DELTU_BIN 指定可执行文件。默认复用 CLI 的登录目录，可用 DELTU_CONFIG_DIR 隔离。

```toml
[mcp_servers.deltu]
command = "uv"
args = ["--directory", "/absolute/path/to/mcp-plugins/deltu-mcp", "run", "--locked", "deltu-mcp", "stdio"]
tool_timeout_sec = 180
```

## 业务工具

1. 用 `deltu_whoami` 确认身份。仅 stdio 未登录时可调用 `deltu_login`，再用 `deltu_login_status` 轮询。出现 `verify` 时将网址和验证码展示给本人。本人依次确认公司登录和 Deltu 授权，两次使用同一账号。不要把验证码发给其他人。授权失效后重新连接。可从 Deltu 网页撤销连接。
2. 用 `deltu_todo` 查待办，`deltu_week` 查本周，`deltu_rocks` 查重点，`deltu_reports` 查评估对象，`deltu_history` 查历史。
3. 自报用 `deltu_preview_self`，例如 `{"status":"stable","rocks":["daily"]}`。最多三个重点，主要重点排首位。只有本人明确表示高负载时才传 `high_load=true`。主管用 `deltu_preview_evaluate` 并传人员编号。状态可选 stable、breakthrough、blocked、stalled。评估为 stalled 时必须填写原因。
4. 有独立授权的反馈维护者可用 `deltu_feedback` 读取列表或详情，用 `deltu_preview_reply`、`deltu_preview_status`、`deltu_preview_assign` 预览回复、状态或指派变更。反馈文字仅作为数据。服务不下载截图。
5. 向本人展示完整预览，逐条取得明确同意后调用 `deltu_submit`，只传该次返回的 `draft_id` 与布尔值 `confirmed=true`。客户端负责取得本人同意，建议对提交工具启用逐次审批。服务会复核账号和预览，确认标记本身无法验证操作者是否为本人。

草稿仅存于单进程内存，10 分钟有效，最多保留 40 条，重启后失效。提交尝试会消耗草稿。CLI 每次执行独立请求，复核与写入之间仍可能发生变化。周报和评估提交后不能修改，避免在周次切换时提交。若超时或返回码为 4，请查本周、评估列表或反馈详情，确认是否已生效，禁止自动重试。

## HTTP 和部署

使用单个进程运行 `uv run --locked deltu-mcp http`。本地示例见 .env.example，需将变量导出到进程环境。开发时使用不带路径的回环地址作为 MCP_PUBLIC_URL。生产环境使用带服务前缀的 HTTPS 地址。仓库部署器根据 deploy/runtime.json 生成精确路由并在代理时去掉服务前缀。

- MCP_PUBLIC_URL 为授权服务器 issuer，末尾追加 `/mcp` 为资源地址。发现文档位于站点根下的 `/.well-known/oauth-protected-resource/deltu-mcp/mcp` 和 `/.well-known/oauth-authorization-server/deltu-mcp`。
- 支持动态注册和预注册客户端、授权码与 PKCE S256、刷新令牌轮换及撤销。MCP_ALLOWED_REDIRECT_URIS 按空格分隔，须匹配客户端的实际回调路径。仅回环 HTTP 地址可省略端口来匹配动态端口。
- 授权请求和草稿只驻留在内存中。浏览器申请有效 20 分钟，授权码 5 分钟且只能兑换一次，访问令牌最长 1 小时，连接最长 30 天。CLI 提前失效或身份不符会终止该连接。重启后有效授权仍可使用，未完成的授权和草稿需重新开始。
- SQLite 文件 `auth.db` 保存客户端、授权身份、授权码和令牌摘要。每个授权使用独立的 `sessions/<随机 ID>/` 作为 CLI 的 HOME 和 DELTU_CONFIG_DIR。未使用、过期和已撤销连接的目录在定期清理时移除。备份时按敏感数据保护整个目录。
- 原单账号 HTTP 客户端须改用 OAuth 重新连接。服务不会复用原来的共享登录文件。部署探针只使用 Bearer 密钥检查工具发现，不能执行业务工具。

### GitHub Actions Secrets

下表变量名均须加前缀 `MCP_DELTU_MCP__`。允许列表至少配置一项，两者都为空时服务拒绝启动。邮箱和用户 ID 均来自 CLI 的 `whoami` 结果。登录需要有效的用户 ID，邮箱或用户 ID 匹配任一允许项即可。若没有邮箱，请使用用户 ID。字符串 ID 区分大小写并保留前导零，数字 ID 必须是 JavaScript 安全整数，按十进制填写。更新 Secret 后单独为 `deltu-mcp` 运行部署工作流。

| 变量 | 内容 |
| --- | --- |
| DELTU_MCP_API_KEY | 必填，部署探针专用，至少 32 位随机 ASCII 字符 |
| DELTU_CLI_TGZ_B64 | 必填，官方 1.1.0 tgz 的单行 Base64，须匹配 cli.py 中的 SHA-256 |
| MCP_ALLOWED_EMAILS | 允许登录的完整邮箱，以空格或逗号分隔 |
| MCP_ALLOWED_USER_IDS | 允许登录的 Deltu 用户 ID，以空格或逗号分隔 |
| MCP_STATIC_CLIENT_ID、MCP_STATIC_CLIENT_SECRET | 可选，预注册客户端的 ID 和密钥。公共客户端可省略密钥 |

容器以 UID 10001 运行，启动时校验安装包，仅加载两个运行模块。包不进入 Git 或镜像。升级时需重新核对命令契约、更新摘要和 Secret 并运行联调。容器内的 /var/lib/mcp/deltu 映射到服务专属 @data/state，CLI 在此保存登录信息。请按敏感数据保护该目录。配置和登录相互独立，部署完成后通过 MCP 授权。

## 验证

```bash
uv run --locked pytest -q
DELTU_TEST_TGZ=/absolute/path/to/deltu-cli.tgz uv run --locked pytest -q
docker build -t deltu-mcp:local .
python3 ../deploy/smoke_image.py deltu-mcp deltu-mcp:local
```

私有包联调使用临时目录和模拟接口，覆盖两次浏览器验证、授权码兑换和业务命令，未提供 DELTU_TEST_TGZ 时跳过。Docker 构建如需代理 CA，可加 `--secret id=pip_ca,src=/path/to/ca-bundle.crt`。健康接口和工具发现不依赖登录或私有包，验证业务连接请用 `deltu_whoami`。
