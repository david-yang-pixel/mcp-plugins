# zendesk-browser-relay

从腾讯云当前 `zendesk-browser-relay` 运行容器整理的独立 MCP 项目。端口：`8097`。全部业务代码位于本目录 `src/zendesk_browser_relay/`，不依赖兄弟目录。

## 开发和测试

```bash
uv sync --locked --extra dev
uv run --locked --extra dev python -m pytest
cp .env.example .env
# 填写本地凭证后启动
uv run --locked zendesk-browser-relay
```

使用 Python 3.12。本地首次使用浏览器前运行 `uv run python -m playwright install chromium`；浏览器登录资料与状态目录由配置指定，不属于源码。

## 构建

```bash
docker build -t zendesk-browser-relay:local .
```

Dockerfile 使用本目录完整源码和容器实际依赖版本，不依赖服务器上的旧镜像标签。生产配置、API 密钥、浏览器资料和业务数据应单独挂载，不能放入构建上下文。

## 版本来源

- 原镜像：`zendesk-browser-relay:multilingual-footer-20261003`。
- 镜像 ID：`sha256:069bd86ab5f622691eb8ff36f2a911bcb6f73830056ffb9c8bbdf2a1ced9e991`。
- `baseline/runtime.json` 记录实际依赖与容器来源；`baseline/source-manifest.json` 记录原始文件哈希。
- `requirements.runtime.txt` 固定运行依赖；`pyproject.toml` 通过 constraints 保持同样版本。原锁文件和部署文本保存在 `baseline/`，不作为当前部署入口。
- 原功能说明见 [baseline/README.original.md](baseline/README.original.md)。

项目声明补齐线上代码实际导入的 `httpx` 运行依赖；版本保持与容器一致。

## 公开回复后缀

| 发送入口 | 省略 `append_footer` 时的行为 |
| --- | --- |
| MCP 工具 `send_zendesk_native_message`（包括 OpenConnector） | 不添加后缀 |
| 首尔 SaaS Agent 使用的 `POST /send` | 自动添加后缀 |

两个入口都可以用布尔参数 `append_footer` 覆盖默认值。设为 `true` 时，Relay 根据正文语言添加一份日文、中文或英文的 Dify AI Agent 声明和转人工说明。设为 `false` 时，Relay 仍会整理段落并移除识别到的旧后缀。

## 工单页预热（prewarm）

`zendesk-saas-agent` 调查工单期间可调用 `POST /prepare`（Bearer 鉴权，body `{"ticket_id": 123}`）让 Relay 在共享的持久化浏览器上下文中预先打开该工单页，并完成原生消息渠道和 composer 切换。随后的 `POST /send` 若发现同一工单的预热页仍有效（未关闭、未过期、URL 仍是该工单、未跳转登录、composer 可见），直接复用而不再 `page.goto`；否则或复用页在填写前阶段（`channel`/`composer`/`fill`/`freshness`/`send_button`）失败时，丢弃预热页并回退到原有的全新导航流程。

- 预热严格只读：只导航、处理登录恢复、切换渠道与 composer 模式，不填写文本、不点击发送、不修改工单。
- `/send` 优先：预热只在获取上下文和新建标签页时短暂持有浏览器锁，慢速导航不持锁；同一工单的 `/send` 会在有限时间内接管进行中的预热，超时则取消它并走全新导航。
- 预热池按 `ticket_id` 管理，超出 `ZENDESK_PREWARM_MAX_TABS`（默认 3，1–10）时关闭最久未用的标签页；超过 `ZENDESK_PREWARM_TTL_SECONDS`（默认 180 秒）未使用的标签页由后台清理任务和后续请求关闭。单次预热最长 `ZENDESK_PREWARM_TIMEOUT_SECONDS`（默认 60 秒）。
- 为减少 Agent Workspace 中 Relay 账号“正在查看”的残留，`/send` 成功后会关闭该工单的标签页；人工接手或任务中止时调用 `DELETE /prepare/{ticket_id}` 立即释放（幂等，返回 `released`）。上下文始终保留一个 `about:blank` 锚点页，关闭工单页不会结束持久化上下文。
- 设置 `ZENDESK_PREWARM_ENABLED=false` 时 `/prepare` 返回 `status="disabled"` 且不打开任何标签页。

## 浏览器回收

正常回收会复用 Playwright 驱动。上下文关闭超时、异常、中断或启动未完成时，Relay 会停止该驱动，下次请求再创建。Linux 下启动前检查同一配置目录的进程。如果旧进程仍在退出，会记录 `browser_relay_profile_busy` 并拒绝本次启动，下次请求重新检查。若持续出现此日志，请检查驱动退出日志和该目录的占用情况。Relay 不会按进程名批量终止浏览器，也不会删除登录资料。
