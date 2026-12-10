# DMIT Special PID Monitor & Sniper (v1.0)

面向个人自托管、跨 **Windows 10/11** 与 **Linux Docker** 运行的 **DMIT 特殊套餐（隐藏/限量 PID）实时补货监测、未上新连号特价发现与高性价比自动锁单抢购控制台**。

---

## 1. 核心架构与合规安全红线（`DEC-01` ~ `DEC-06`）

- **`DEC-01` · 特殊 PID 直连页第一真相源**：彻底摒弃依赖 `/pages/pricing` 判断特殊款的旧逻辑。所有内置经典种子款、自定义特殊 PID、命中高性价比规则候选款及连号前向嗅探新 PID 一律通过 `cart.php?a=add&pid=<PID>&language=english` 直连分级探测（精确识别 `in_stock` / `out_of_stock` / `not_found` / `gated` 四态）。
- **`DEC-02` · 浏览器会话与轮询恢复**。系统通过 `nodriver` 复用持久化 Chrome/Chromium Profile，Linux 下使用 `Xvfb` 提供虚拟显示。遇到安全验证时暂停轮询，复检仍受阻时推送告警。需要登录或验证时，可打开同一浏览器窗口处理，随后恢复轮询。
- **`DEC-03` & `DEC-05` · 全异步单端口全栈架构**：后端采用 `Python 3.12+` + `FastAPI` + `SQLAlchemy 2.0 Async (SQLite WAL)`；前端采用 `React 19 + TypeScript + Tailwind CSS v4`（深浅双主题 + SSE 毫秒级局部增量同步），静态编译产物由 FastAPI 单端口托管，生产运行零 Node.js 进程开销。
- **`DEC-04` · DMIT 访问通道唯一收口**：对 `dmit.io` 的全部页面探测与结账请求 **100% 走 `nodriver` 持久化浏览器实例**（支持本地回环代理桥透明转发带账密 HTTP/SOCKS5 上游代理），严禁 `requests`/`httpx` 直连 `dmit.io`。
- **`DEC-06` · 敏感凭据静态加密与防重单硬熔断**：所有 Bot Token、Bark Key、Webhook URL、代理密码与入站触发令牌均经 `Fernet` 加密存入 SQLite；单规则默认 `max_orders = 1` 成交即停火，全局 24 小时默认最多自动成交 `1` 笔（`GLOBAL_DAILY_ORDER_LIMIT = 1`）；结账提交后若遇超时或重启一律转入 `needs_review`，**绝不自动重试二次提交**。

---

## 2. 快速部署指南

### 2.1 Windows 10/11 原生一键启动

前置依赖：已安装 `Python 3.12+`、`uv`（`pip install uv`）、本机 `Chrome` 或 `Edge`（首次构建前端需 `Node.js 20+`）。

```powershell
# 在项目根目录运行一键自检、前端打包与启动脚本
powershell -ExecutionPolicy Bypass -File .\scripts\start-windows.ps1
```

- 首次运行会自动从 `.env.example` 创建 `.env`，生成 **20 位高强度随机管理员密码**并打印在终端（默认 `ENABLE_LIVE_ORDERS=false` 处于安全保护态）。
- 浏览器访问：`http://127.0.0.1:8090`（健康探针：`http://127.0.0.1:8090/health`）。
- 需强制重新编译前端时可附加 `-RebuildFrontend`；仅执行环境检查可附加 `-CheckOnly`。

### 2.2 Linux VPS Docker Compose 一键部署

```bash
cp .env.example .env
# 编辑 .env 设置高强度 ADMIN_PASSWORD（及可选的 DMIT_PROXY_URL / TG / Bark / Webhook）
docker compose up -d --build
docker compose logs -f
```

- **安全访问方式**：`compose.yaml` 默认仅绑定宿主机回环 `127.0.0.1:8090`（**严禁将 `5900`/`6080` VNC 端口映射到宿主机网卡**）。
  - **推荐方式 A（SSH 本地端口转发）**：在本地电脑执行 `ssh -L 8090:127.0.0.1:8090 root@<VPS_IP>`，随后本地浏览器打开 `http://127.0.0.1:8090`。
  - **推荐方式 B（HTTPS 反向代理）**：使用 Caddy / Nginx 启用 TLS 证书后反代至 `127.0.0.1:8090`（务必同时开启 WebSocket Upgrade 支持以承载内置鉴权 `noVNC` 与 SSE）。

---

## 3. 首次登录 DMIT 会话与人工验证可视化接管

系统启动后，需要先在持久化浏览器 Profile 中完成一次 DMIT 官方账号登录：

1. 登录 Web 控制台，进入 **「连接与系统设置 (`/settings`)」** 页面，点击 **`[唤起人工登录 / 验证接管窗口]`**：
   - **Windows 原生部署**：系统自动导航至 `clientarea.php` 并将本机 Chrome/Edge 窗口置顶到前台，直接在窗口内亲手登录 DMIT 账号即可。
   - **Linux Docker 部署**：控制台直接弹出经管理员 Cookie 鉴权保护的内置 **`noVNC` 远程浏览器桌面**（内部反代容器回环 `127.0.0.1:6080`），在网页画布内的 Chromium 窗口中直接完成登录或安全验证。
2. 登录完成后，点击控制台 **`[主动核验登录态与余额]`**，顶部守护条即会显示脱敏邮箱、USD 可用余额与 `healthy` 绿灯状态。
3. 日常运行期间若偶发 `challenge_gated` 或 `login_expired` 告警，自动轮询会立即熔断停火，按上述同一方式手动过验证并点击核验即可无缝恢复全部盯盘队列。

---

## 4. Telegram 双向机器人与移动端入站抢购触发

### 4.1 Telegram Bot 白名单双向指令
在 `/settings` 配置 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID` 与 `TELEGRAM_ALLOWED_IDS`（逗号分隔的个人 Telegram 数字 User ID；非白名单消息 100% 静默拒绝并记录审计事件）：
- `/status`：查看浏览器健康度、DMIT 账户余额、活跃规则数与 24h 自动限额余量；
- `/probe <PID或购买链接>`：立即插队（`priority=1`）驱动 `nodriver` 直连探测库存、账期与性价比评分；
- `/watch <PID>`：一键加入 `cart.php` 高频补货提醒池；
- `/snipe <PID> <最高预算USD> [账期]`：创建并激活指定预算上限的自动抢购任务（如 `/snipe 186 55.00 annually`）；
- `/pause [monitor|all|<PID>]` 与 `/resume [monitor|all|<PID>]`：一键暂停或恢复全局后台监控轮询（防日常空跑触发 CF 门禁，无需停止容器；Web 控制台顶部守护栏亦内置一键「暂停监控 / 恢复监控」持久化按钮）；
- **转发链接秒级识别**：直接将群友分享的含 `dmit.io/cart.php?a=add&pid=XXX` 消息转发给机器人，自动触发直连探测并附带 `[🔔 加入盯盘]`、`[⚡ 按参考价+5%自动抢购]`、`[🌐 打开购买页]` 内联按钮。

### 4.2 入站 Webhook 触发接口（iOS 快捷指令 / 自动化联动）
配置 `INBOUND_WEBHOOK_TOKEN` 后，可通过独立 `X-Trigger-Token` 触发探测或抢购（未传 `max_order_usd` 时自动按安全的 `watch_only` 探测并推送报价，绝不无上限盲买）：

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

---

## 5. 平滑切流防双单三步检查清单（上线必读！）

> **严重警告**：**严禁新旧两套监控系统同时开启真实自动下单（`ENABLE_LIVE_ORDERS=true`）**！否则补货瞬间可能产生双倍扣款，或因双方同时清空同一个 DMIT 账号购物车导致结账互踩失败。

1. **第一步 · 停用旧实例真实下单**：将旧版监控实例彻底停机，或确认关闭旧系统的真实自动购买开关。
2. **第二步 · 保守模式演练（`dry_run`）**：启动本系统并保持 `ENABLE_LIVE_ORDERS=false`，完成 DMIT 登录核验与三大通知渠道「一键测试」；挑选任意 1 款当前有货套餐执行一次 **`dry_run`（结账演练）**，在 `/orders` 确认“清车 → 核价 → 非卡网关优选 → 零提交退出”全流程 100% 绿灯。
3. **第三步 · 正式开启值守**：在 `/settings`（或顶部守护条）确认开启 `ENABLE_LIVE_ORDERS=true`，激活目标特殊 PID 规则或 4 大高性价比神机预设，正式进入 7×24 小时自动值守。

---

## 6. 数据库自动热备份与一分钟版本回滚

每次服务启动检测到待执行的 Alembic 数据库迁移前，系统会自动通过 SQLite 原生 `VACUUM INTO` 在 `<DATA_DIR>/backups/sniper_pre_<rev>_<timestamp>.db` 生成一致性单文件快照（自动保留最近 5 份）。此外，可在 `/settings` 随时导入/导出不含敏感密钥的规则 JSON 备份。

**一分钟回滚步骤**：
- **Linux Docker**：停机 `docker compose down` → 将数据卷内 `backups/sniper_pre_*.db` 覆盖回 `sniper.db` → 切回旧镜像版本执行 `docker compose up -d`（持久化 `chrome-profile` 登录态无需重登）。
- **Windows 原生**：按 `Ctrl+C` 停止服务 → `git checkout <prev_tag>` 并 `uv sync` → 将 `data\backups\sniper_pre_*.db` 复制覆盖回 `data\sniper.db` → 重新运行 `scripts\start-windows.ps1`。

---

## 7. 开源与非商业使用许可（Non-Commercial License）

本项目基于 **[PolyForm Noncommercial License 1.0.0](./LICENSE)** 开放源代码：

- **允许个人与非商业使用**：允许个人学习、个人自托管部署、技术研究、代码修改，以及仅限非商业目的的免费分发。
- **严禁任何商业化使用**：严禁将本软件或其任何衍生作品用于任何商业经营、付费代抢/代挂/代监控服务、SaaS 收费托管、商业捆绑销售或任何营利性业务活动。
- 完整条款请参阅项目根目录下的 [LICENSE](./LICENSE) 文件。
