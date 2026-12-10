# DMIT Sniper

[![CI](https://github.com/Colorfulshadow/dmit-sniper/actions/workflows/ci.yml/badge.svg)](https://github.com/Colorfulshadow/dmit-sniper/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Colorfulshadow/dmit-sniper)](https://github.com/Colorfulshadow/dmit-sniper/releases)
[![GHCR](https://img.shields.io/badge/GHCR-dmit--sniper-2496ED?logo=docker&logoColor=white)](https://github.com/Colorfulshadow/dmit-sniper/pkgs/container/dmit-sniper)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![License](https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-blue)](./LICENSE)

自托管的 DMIT 特殊套餐（隐藏 / 限量 PID）库存监控与自动锁单工具，支持 Linux Docker 与 Windows 原生部署。

## 功能特性

- **直连探测与新 PID 发现**：直接轮询 `cart.php?a=add&pid=<PID>` 判断现货、缺货、空号与验证拦截状态；支持向后扫描未分配连号区间以发现预上架套餐，并自动提取官网公告中的隐藏 PID。
- **持久化真实浏览器会话**：基于 `nodriver` 复用 Chrome / Chromium 用户目录，支持带认证的 HTTP / SOCKS5 代理。遇到登录过期或安全验证时自动暂停轮询并推送提醒；Windows 可直接唤起本机浏览器窗口处理，Linux 容器内置受管理员鉴权保护的 `Xvfb + noVNC` 远程桌面。
- **规则匹配与自动结账**：支持单 PID 盯盘抢购，或按机房地区、线路类型（如 `CN2 GIA` / `CMIN2`）、硬件配置与折算年付预算配置条件规则。提供 `dry_run` 结账演练、非信用卡支付网关自动选择、账户余额抵扣或生成待付账单（`viewinvoice.php`），内置单规则购买上限与 24 小时全局下单限额。
- **多渠道通知与远程控制**：支持 Telegram Bot、Bark、Webhook（适配飞书、钉钉、Discord、Slack、ntfy 与通用 JSON）以及只读 RSS 订阅（`/feed.xml`）。Telegram Bot 支持白名单双向指令、暂停/恢复全局监控及转发链接快速探测。
- **单端口 Web 控制台**：基于 FastAPI + SQLite (WAL) 与 React + TypeScript 构建，单端口同时提供 API、SSE 实时状态流与静态前端界面，支持深浅色主题与规则 JSON 导入导出。

## 快速开始

### Docker 部署（推荐）

#### 方式一：使用 GHCR 预构建镜像

```bash
mkdir dmit-sniper && cd dmit-sniper
curl -fsSLO https://raw.githubusercontent.com/Colorfulshadow/dmit-sniper/main/.env.example
cp .env.example .env
# 编辑 .env，设置 ADMIN_PASSWORD 等配置项

docker run -d \
  --name dmit-sniper \
  --init \
  --shm-size=512mb \
  --restart unless-stopped \
  -p 127.0.0.1:8090:8090 \
  --env-file .env \
  -e APP_HOST=0.0.0.0 \
  -e DATA_DIR=/data \
  -e BROWSER_USER_DATA_DIR=/data/chrome-profile \
  -v dmit-data:/data \
  ghcr.io/colorfulshadow/dmit-sniper:latest
```

#### 方式二：使用 Docker Compose 从源码构建

```bash
git clone https://github.com/Colorfulshadow/dmit-sniper.git
cd dmit-sniper
cp .env.example .env
# 编辑 .env，设置 ADMIN_PASSWORD 等配置项

docker compose up -d --build
```

> [!IMPORTANT]
> 服务默认仅绑定宿主机回环地址 `127.0.0.1:8090`（容器内部 `5900`/`6080` VNC 端口仅绑定容器回环并由 Web 端鉴权反代，切勿直接映射到公网）。在远程服务器上部署时，建议通过 SSH 端口转发（`ssh -L 8090:127.0.0.1:8090 root@<SERVER_IP>`）或配置启用 HTTPS 与 WebSocket 转发的 Caddy / Nginx 反向代理进行访问。

### Windows 原生运行

前置环境：Python 3.12+、[`uv`](https://docs.astral.sh/uv/)、Chrome 或 Edge 浏览器。若从源码首次构建前端需安装 Node.js 20+；若使用 [Releases](https://github.com/Colorfulshadow/dmit-sniper/releases) 页面提供的 `fullstack.zip` 预编译包，则无需安装 Node.js。

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start-windows.ps1
```

- 首次运行会自动根据 `.env.example` 生成 `.env`，并创建 20 位随机管理员密码输出到终端。
- 默认访问地址：`http://127.0.0.1:8090`（健康检查：`http://127.0.0.1:8090/health`）。
- 附加参数：`-RebuildFrontend` 可强制重新编译前端静态资源；`-CheckOnly` 仅执行运行环境自检。

## 使用指南

### 初始化登录与开启下单

1. 登录 Web 控制台后进入 **设置 (`/settings`)**，点击唤起登录 / 验证接管窗口：
   - **Windows**：自动前置打开本机 Chrome / Edge 并访问 `clientarea.php`，在浏览器窗口内完成 DMIT 账号登录。
   - **Linux Docker**：在网页弹窗内打开内置 `noVNC` 远程桌面，在容器内的 Chromium 窗口中完成登录或验证。
2. 登录完成后点击核验登录态与余额，顶栏状态变为 `healthy` 并显示账户余额即表示会话就绪。
3. 系统默认关闭真实下单（`ENABLE_LIVE_ORDERS=false`）。建议先选一款有货套餐执行 `dry_run` 演练，在 `/orders` 页面确认清车、核价与网关选择无误后，再开启 `ENABLE_LIVE_ORDERS=true`。请勿在多个实例上对同一 DMIT 账号同时开启自动下单，以免购物车冲突或重复下单。

### Telegram Bot 交互

在设置页或 `.env` 中配置 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID` 与 `TELEGRAM_ALLOWED_IDS`（逗号分隔的 Telegram 数字 User ID 白名单）后，可通过机器人执行以下操作：

| 指令 | 说明 |
| :--- | :--- |
| `/status` | 查看浏览器健康状态、DMIT 账户余额、活跃规则数与 24 小时剩余下单额度 |
| `/probe <PID或购买链接>` | 立即插队探测指定套餐库存、各账期价格与性价比评分 |
| `/watch <PID>` | 将指定 PID 加入高频补货提醒池 |
| `/snipe <PID> <预算USD> [账期]` | 创建并启用自动抢购任务，例如 `/snipe 186 55.00 annually` |
| `/pause [monitor\|all\|<PID>]` | 暂停全局后台监控轮询或指定规则（也可在 Web 顶栏一键暂停） |
| `/resume [monitor\|all\|<PID>]` | 恢复全局后台监控轮询或指定规则 |

直接向机器人转发包含 `dmit.io/cart.php?a=add&pid=...` 的消息，也会自动触发直连探测并返回盯盘与抢购快捷按钮。

### 入站 Webhook 触发接口

配置 `INBOUND_WEBHOOK_TOKEN` 后，可通过 `X-Trigger-Token` 请求头调用入站接口触发探测或抢购（可配合 iOS 快捷指令或外部自动化脚本；未提供 `max_order_usd` 时默认按 `watch_only` 仅探测并推送报价）：

```bash
curl -X POST http://127.0.0.1:8090/api/v1/triggers/snipe \
  -H "Content-Type: application/json" \
  -H "X-Trigger-Token: <YOUR_INBOUND_WEBHOOK_TOKEN>" \
  -d '{
    "pid": 186,
    "action": "auto_buy",
    "max_order_usd": "55.00",
    "preferred_cycles": ["annually", "biennially"],
    "payment_policy": "credit_or_manual"
  }'
```

## 主要配置项

完整参数说明可参考 [`.env.example`](./.env.example)。所有敏感凭据（Bot Token、Bark Key、Webhook 地址、代理密码等）在入库时均使用 Fernet 加密存储于 `DATA_DIR` 下。每次启动执行 Alembic 数据库迁移前，系统会自动在 `<DATA_DIR>/backups/` 生成 SQLite 快照备份（保留最近 5 份）。

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `APP_HOST` / `APP_PORT` | `127.0.0.1` / `8090` | 后端与 Web 控制台监听地址及端口 |
| `BIND_ADDRESS` / `PUBLIC_PORT` | `127.0.0.1` / `8090` | Docker Compose 宿主机绑定地址与端口 |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / 自动生成 | Web 控制台管理员账号与初始密码 |
| `DMIT_PROXY_URL` | 空 | 访问 DMIT 使用的上游代理（支持带认证的 HTTP / SOCKS5） |
| `SCHEDULER_PAUSED` | `false` | 启动时是否默认暂停后台监控轮询 |
| `SNIPE_POLL_SECONDS` | `60` | 高频盯盘与前向新连号探测周期（秒，最低 `15`，带随机抖动） |
| `ENABLE_FRONTIER_EXPLORER` | `true` | 是否开启未分配连号新 PID 前向嗅探（窗口大小由 `FRONTIER_WINDOW_SIZE` 控制） |
| `ENABLE_LIVE_ORDERS` | `false` | 真实提交订单总开关（关闭时仅允许监控与 `dry_run` 演练） |
| `GLOBAL_DAILY_ORDER_LIMIT` | `1` | 全局 24 小时最大自动下单笔数上限 |
| `DEFAULT_PAYMENT_GATEWAY` | `auto` | 自动按 `alipay -> wechat -> stripe -> paypal -> cryptomus` 选择非卡网关 |
| `TELEGRAM_BOT_TOKEN` | 空 | Telegram 机器人 Token（配合 `TELEGRAM_CHAT_ID` 与 `TELEGRAM_ALLOWED_IDS` 使用） |
| `BARK_URL` / `WEBHOOK_URL` | 空 | iOS Bark 推送地址 / 出站 Webhook 推送地址 |
| `INBOUND_WEBHOOK_TOKEN` | 空 | 入站抢购触发接口 `/api/v1/triggers/snipe` 鉴权令牌 |

## 本地开发

```text
├── backend/          # FastAPI 后端、nodriver 浏览器适配、分级调度与自动结账服务
├── frontend/         # React 19 + TypeScript + Vite + Tailwind CSS v4 前端控制台
├── scripts/          # Windows 启动脚本与 Linux 容器入口脚本
├── tests/            # 单元测试、集成测试与离线模拟 WHMCS 端到端测试
├── Dockerfile        # 多阶段构建镜像（前端静态打包 + Python/Chromium/Xvfb/noVNC 运行时）
└── compose.yaml      # Docker Compose 部署编排
```

启动开发环境与运行测试：

```bash
# 同步 Python 依赖并启动后端 (http://127.0.0.1:8090)
uv sync
uv run uvicorn backend.main:app --reload --host 127.0.0.1 --port 8090

# 启动前端开发服务器 (http://127.0.0.1:5173，自动代理 /api 到 8090)
cd frontend
npm ci
npm run dev

# 运行单元与集成测试
uv run pytest tests/unit tests/integration
```

## 许可证

本项目基于 [PolyForm Noncommercial License 1.0.0](./LICENSE) 开源，允许个人学习、技术研究与非商业自托管使用，严禁用于任何商业经营、付费代抢/代监控或收费托管服务。
