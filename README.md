# aistudio-api

<p align="center">
  <a href="https://github.com/kasugan0-haruka/aistudio-api"><img src="https://img.shields.io/badge/API-OpenAI%20%2Fv1%20%2B%20Gemini%20v1beta-4285F4?style=flat-square&logo=google" alt="Dual Protocol API"></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/Framework-FastAPI-009688?style=flat-square&logo=fastapi" alt="FastAPI"></a>
  <a href="https://vuejs.org/"><img src="https://img.shields.io/badge/Frontend-Vue%203%20%2B%20Vite-4FC08D?style=flat-square&logo=vuedotjs" alt="Vue 3"></a>
  <a href="https://docs.astral.sh/uv/"><img src="https://img.shields.io/badge/Python-3.11%2B%20%7C%20uv-261230?style=flat-square&logo=python" alt="Python uv"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="License"></a>
</p>

<p align="center">
  Google AI Studio 多号池聚合反向代理网关 —— 原生支持 <b>OpenAI <code>/v1</code> + Google Gemini <code>/v1beta</code> 双协议</b>，内置模型抗截断变体、单号独立出口隔离、多渠道分发抽奖控制面、WebGL 公益领卡门户与正交风控证据引擎。
</p>

<p align="center">
  <a href="./README_EN.md">English Documentation</a>
</p>

---

## 目录

- [核心特性](#核心特性)
- [快速接手与模块移植指引（PG 反代自用 / 风控系统拆解）](#快速接手与模块移植指引)
- [技术架构与文档](#技术架构与文档)
- [快速开始](#快速开始)
  - [Android (Termux)](#android-termux)
  - [Windows](#windows)
  - [Linux / macOS](#linux--macos)
  - [Docker 部署](#docker-部署)
- [账号凭据 (Cookie) 获取与导入指引](#账号凭据-cookie-获取与导入指引)
- [第三方客户端配置指引 (NextChat / Cherry Studio 等)](#第三方客户端配置指引-nextchat--cherry-studio--one-api-等)
- [配置与环境变量](#配置与环境变量)
- [API 调用示例](#api-调用示例)
  - [cURL 调用](#curl-调用)
  - [Python SDK (google-genai)](#python-sdk-google-genai)
  - [工具调用 (Function Calling)](#工具调用-function-calling)
- [Web 管理控制台](#web-管理控制台)
- [开发与测试](#开发与测试)
- [借物表与致谢](#借物表与致谢-credits--acknowledgments)
- [开源协议](#开源协议)

---

## 核心特性

| 功能模块 | 说明 |
|---|---|
| **OpenAI + Gemini 双协议** | 同时提供无状态 **OpenAI 兼容接口**（`/v1/chat/completions`、`/v1/models`、`/v1/images/generations`）与原生 **Gemini 接口**（`/v1beta/...`、`/v1/...`，含 Thinking、多模态、Function Calling、`countTokens`、`decisions`、`interactions`、`cachedContents`、`:predict`、Gemini Live WebSocket） |
| **流式变体与结构化抗截断** | 自动派生 `-流式`、`-假流式`、`-抗截断`（基于官方 `responseSchema` 流式抗截断，客户端自带工具或结构化输出时自动让渡）；无状态工具 `thoughtSignature` 往返保真；空回与安全拦截直走标准错误通道 |
| **多号轮转与单号出口隔离** | 按订阅层级（`Free` / `Plus` / `Pro` / `Ultra` / `Ultra_20X`）与模型配额智能调度；同号同模型连续两次上游 429 自动锁至配额日重置；支持按账号绑定独立 HTTP/SOCKS5 代理（HTTP/2 连接池物理隔离）与 7 分钟周期 Cookie 自动续期 |
| **分发控制面与多渠道聚合** | 支持「一户一固定 Key」叠加额度包、多奖池定时/手动转盘抽奖、公共池按模型限额申领、外部 OpenAI 兼容 API 捐赠上游挂载（`external_channel.py`）以及同机 `ge-vps`（`ge/*`）渠道聚合 |
| **WebGL 领卡门户与 5+1 后台** | 内置 `/claim` 公益领卡门户（Discord OAuth2 身份组核验 + 4K Liquid Glass 雨滴折射交互界面）与统一 Vue 3 管理后台（号池、渠道、分发抽奖、调用日志、风控比对、热重载设置） |
| **正交风控证据引擎** | 位于 `src/aistudio_api/distribution/evidence/`，**纯只读审阅、零准入误杀**——融合零权限前端环境探针（`probe.js`）、三通道设备信标、ASGI 流式响应旁路拼装、`K=64` Winnowing 长跨度生成差集指纹、`R1~R3`/`M1~M3` 六条正交规则及 Hirschberg 线性空间 LCS 1v1 对话回声比对 UI |
| **无浏览器 WAA 原生签名** | 脱离重型浏览器，通过本地 Go 进程 (SpiderMonkey 159) 经 `stdin`/`stdout` 多路复用 IPC 生成证明并支持 `rpc.send` 受保护 uTLS 代发，严格对齐 Firefox 159 TLS/请求头特征，支持 5 级 403 自愈重试 |

---

## 快速接手与模块移植指引

无论你是想**直接部署 PG 反代自用/开站**，还是让自己的 Coding Agent **单独拆解移植风控系统**，按下面对应清单即可快速落地：

### 场景 A：直接部署使用本项目的 PG 反代

1. **纯个人 / 小团队自用（零改造开箱即用）**：
   - 复制 `.env.example` 为 `.env`（模板中已默认设置 `AISTUDIO_GE_BASE_URL=off` 与 `AISTUDIO_GE_CONFIG_PATH=off`，关闭同机 `ge-vps:8800` 旁路探测；其余 Discord 领卡项留空即可）。
   - 执行 `install.sh` + `start.sh`（Windows 执行 `install.bat` + `start.bat`，或直接 `docker build -t aistudio-api .`），打开 `http://localhost:8080` 导入 AI Studio Cookie 即可通过 OpenAI `/v1` 或 Gemini `/v1beta` 双协议调用。
2. **开启 `/claim` 公益领卡与抽奖门户（轻量改名指引）**：
   - 在 `.env` 中填入 6 项 `AISTUDIO_DISCORD_*` 与 `AISTUDIO_CLAIM_SESSION_SECRET` 环境变量；公网反代（如 Nginx / Cloudflare Tunnel）仅需暴露 `/v1`、`/v1beta`、`/models`、`/claim` 路径，将 `/` 管理后台留作内网访问，并配置 `FORWARDED_ALLOW_IPS` 传递真实客户端 IP。
   - 门户前端位于 `src/aistudio_api/static/portal/index.html`：当前默认标题与背景立绘带有 `Kasugano` 站点定制资源，且标题字体 `assets/fonts/marcellus.woff2` 仅子集化了 `KASUGANO` 8 个大写字母——改成你自己的站名时，替换该 HTML 内的标题/背景图并将 `.wordmark` 字体改为完整字体或系统衬线体即可。

### 场景 B：单独参考或移植「正交风控证据引擎」

本仓库的风控系统采用**观察与准入彻底解耦**的设计（仅生成管理员审阅证据与关联告警，不干涉请求放行与扣费），核心代码高度内聚在以下 4 处，可直接让 AI 按模块读取移植：

| 模块职责 | 源码精确路径 | 关键实现与移植耦合点说明 |
|---|---|---|
| **1. 零权限前端环境探针** | `src/aistudio_api/static/portal/probe.js` | 纯原生无依赖 JS（约 1600 行）：Canvas/Audio 抗噪复测、WebGL/字体/扩展/钱包检测、WebRTC/国内直连 IP/IPv6 `/64` 前缀/多路 Trace 测度、三通道持久信标（Cookie + Storage/IDB/Cache + ETag）及移动端防掉帧静默调度。**几乎零耦合，改上报 URL 即可独立复用**。 |
| **2. 正交证据核心引擎** | `src/aistudio_api/distribution/evidence/` | 纯 Python 标准库（`sqlite3` + `zlib` + `blake2b`）：`schema.py`（原子倒排表 `ev_atom`/`ev_posting` 与触发器稀有度计数）、`text.py`（骨架归一化与 `K=64` Winnowing 长跨度生成差集锚点）、`capture.py`（ASGI 流式响应旁路拼装 `Delivered`）、`network.py`（家宽/机房/校园网/蜂窝分类）、`rules.py`（`R1~R3` / `M1~M3` 六条只读规则）、`alignment.py`（Hirschberg 线性空间 LCS 对话回声对齐）、`retention.py`（从新往旧容量淘汰与证据 Pin 保护）。 |
| **3. 探针接收与审阅 API** | `src/aistudio_api/api/routes_evidence.py` | 公网 `/claim/etag`、`/claim/probe` 采集端点，以及管理端 `/api/distribution/evidence/*`（单玩家画像、双人环境快照比对、双人 RP 载荷回声对齐、人工裁定记录）。 |
| **4. 后台画像与 1v1 比对 UI** | `web/src/views/PlayersView.vue`<br/>`web/src/views/PlayerCompareView.vue`<br/>`web/src/views/IssuanceHubView.vue` | Vue 3 + Tailwind 管理界面：玩家多维关联列表、1v1 环境与 RP 剧本逐轮回声高亮对齐视图、公共池申领时间线与短间隔暴击红旗标记。移植至异构网关（如 Go + MySQL + React 的 NewAPI）时，主要工作量在于**流式输出旁路抓包钩子**、**SQLite Schema 跨库改写（或保留为独立 Python 旁路微服务）**及**前端视图重写**。 |
> [!NOTE]
> **内存占用参考**：脱离重型浏览器后，服务常驻物理内存仅约 35 - 50 MB，冷启动毫秒级，即使在入门级 Android 手机（Termux）或轻量服务器上亦可稳定高效常驻。
## 技术架构与文档

```
┌────────────────────────────────────────────────────────┐
│               Client (cURL / Python SDK)               │
└───────────────────────────┬────────────────────────────┘
                            │ /v1beta/models/...
┌───────────────────────────▼────────────────────────────┐
│              FastAPI HTTP Gateway (Port 8080)          │
├───────────────────────────┬────────────────────────────┤
│    Account Rotator        │    Chat & Wire Codec       │
│  (Sticky & 429 Isolation) │   (Protobuf-JSON / WAA)    │
└───────────────────────────┼────────────────────────────┘
                            │ Proof Mint & HTTP/2 Stream
┌───────────────────────────▼────────────────────────────┐
│       Browserless WAA Engine (waa-signer via stdio IPC)│
└───────────────────────────┬────────────────────────────┘
                            │ HTTPS / RPC
┌───────────────────────────▼────────────────────────────┐
│         Google AI Studio (alkalimakersuite-pa)         │
└────────────────────────────────────────────────────────┘
```

详细的设计与协议分析文档：

- [系统架构设计 (ARCHITECTURE.md)](./docs/ARCHITECTURE.md)：分层架构、请求生命周期、Wire Codec 编解码与并发控制模型。
- [Wire 协议逆向技术规范 (WIRE_SPECIFICATION.md)](./docs/WIRE_SPECIFICATION.md)：Protobuf-JSON 数组映射、字段索引、多模态 Part 结构与 Schema 编码。
- [BotGuard 验证链路机制 (BOTGUARD_VERIFICATION_CHAIN.md)](./docs/BOTGUARD_VERIFICATION_CHAIN.md)：WAA 挑战握手、内容哈希计算、快照签名与服务端校验流程。
- [WAA 虚拟机内部架构与签名协议规范 (WAA_VM_ARCHITECTURE.md)](./docs/WAA_VM_ARCHITECTURE.md)：多态指令集 (ISA)、五阶段 ARX 流密钥派生、环境探针与 `!proof` TLV 字典。
- [开发与协作规范 (AGENT.md)](./AGENT.md)：类型系统要求、代码质量检查与开发指南。

---

## 快速开始

除了 Docker 容器外，所有原生平台均提供统一的一键安装与启动入口，自动处理环境依赖、`uv`、Python 3.11+、Go、Zig 与本地 WAA 签名引擎编译。

### Android (Termux)

> [!TIP]
> **下载提示**：请务必从 [F-Droid](https://f-droid.org/packages/com.termux/) 或 [GitHub Releases](https://github.com/termux/termux-app/releases) 安装 Termux。**切勿使用 Google Play 商店版本**（Play 商店版本已停止维护，更新环境会报错）。

打开 Termux，依次执行：

```bash
pkg update -y && pkg install -y git
git clone https://github.com/kasugan0-haruka/aistudio-api.git
cd aistudio-api
bash install.sh
bash start.sh
```

启动成功后：
1. 手机浏览器访问 **`http://localhost:8080`** 进入 Web 管理控制台；
2. 参考下方 [账号凭据获取指引](#账号凭据-cookie-获取与导入指引) 导入 Google Cookie；
3. **后台保活提示**：下拉手机通知栏点击 Termux 通知上的 `Acquire Wakelock`，并在系统设置中关闭 Termux 电池优化。

---

### Windows

前置：已安装 [Git](https://git-scm.com/)（可直接下载项目 ZIP 解压使用）。

双击根目录 **`install.bat`**（或在终端执行 `.\install.bat`）即可全自动完成依赖与本地 `waa-signer.exe` 编译；完成后双击 **`start.bat`**（或执行 `.\start.bat`）启动服务。

```bat
git clone https://github.com/kasugan0-haruka/aistudio-api.git
cd aistudio-api
.\install.bat
.\start.bat
```

服务启动后，浏览器访问 **`http://localhost:8080`** 进入管理控制台。

---

### Linux / macOS

```bash
git clone https://github.com/kasugan0-haruka/aistudio-api.git
cd aistudio-api
bash install.sh
bash start.sh
```

> 支持常用参数：`bash install.sh --start`（安装后直接启动）、`bash install.sh --proxy http://127.0.0.1:7890`（指定代理）、`bash install.sh --rebuild`（强制重新下载依赖并重编）。

服务启动后，浏览器访问 **`http://localhost:8080`** 进入管理控制台。

---

### Docker 部署

> [!NOTE]
> 本项目 `Dockerfile` 采用多阶段构建，在镜像构建时会**全自动下载依赖并编译** `waa-signer` 二进制服务内置于容器内，容器启动时自动拉起本地原生签名引擎，开箱即用，无需手动构建。

```bash
git clone https://github.com/kasugan0-haruka/aistudio-api.git
cd aistudio-api
docker build -t aistudio-api:local .
docker run -d \
  --name aistudio-api \
  --restart unless-stopped \
  -p 8080:8080 \
  -e AISTUDIO_GE_BASE_URL=off \
  -e AISTUDIO_GE_CONFIG_PATH=off \
  -v aistudio-api-data:/app/data \
  aistudio-api:local
```
使用 Docker Compose 启动：

```bash
docker compose up -d
```
启动后访问 **`http://localhost:8080`**（或服务器 IP 端口）进入管理控制台。

---

## 账号凭据 (Cookie) 获取与导入指引

本服务不会保存你的 Google 密码，仅通过 Web 端 Session 凭据进行 API 调用，且内置自动化 Cookie 续期轮换机制。

### 步骤 1：获取 AI Studio Cookie

1. 在电脑或手机浏览器中访问并登录 [Google AI Studio](https://aistudio.google.com/)，确保能够正常进入对话工作台；
2. 安装浏览器扩展 **Cookie-Editor**（可在 Chrome 应用商店、Edge 扩展中心或 Firefox 附加组件中心免费安装）；
3. 在 `aistudio.google.com` 标签页下，点击浏览器的 Cookie-Editor 图标；
4. 点击右下角 **Export** 按钮，选择 **Export as JSON**（亦可选择 Export as Header）；数据将自动复制到剪贴板。

### 步骤 2：导入至管理控制台

1. 访问本服务 Web 控制台（默认 `http://localhost:8080`）；
2. 点击左侧导航栏的 **「账号管理」**；
3. 点击右上角 **「+ 导入凭据」** 按钮；
4. 将剪贴板中的 Cookie 数据直接粘贴到输入框中，点击 **「确认导入」**；
5. 系统将自动完成连通性校验，并自动递归探测多登子账号（`u/0`, `u/1`...）完成多身份入库！

---

## 第三方客户端配置指引 (SillyTavern / Cherry Studio / NextChat 等)

> [!TIP]
> **原生支持 OpenAI `/v1` 与 Google Gemini `/v1beta` 双协议**！
> - **SillyTavern（酒馆）/ RisuAI / 通用 OpenAI 客户端**：选择 `Custom (OpenAI-compatible)`，地址填 `http://localhost:8080/v1`，可直接选用基础模型或 `-流式`、`-假流式`、`-抗截断` 变体。
> - **Google Gemini 原生 SDK / 客户端**：选择 `Google Gemini`，地址填 `http://localhost:8080`（或 `http://localhost:8080/v1beta`）。

| 接入协议 | 模型提供商类型 | API Base URL / 代理地址 | 适用场景与特性 |
|---|---|---|---|
| **OpenAI 兼容协议** | **OpenAI / Custom OpenAI** | `http://localhost:8080/v1` | SillyTavern、Cherry Studio、One API 等；支持流式/假流式/抗截断变体、工具调用与生图 |
| **Google Gemini 原生** | **Google Gemini** | `http://localhost:8080`（或 `/v1beta`） | `google-genai` SDK、酒馆 AI Studio 原生模式、Gemini Live WebSocket 等官方全特性 |
| **API Key / 密钥** | — | 个人密钥或任意非空字符串 | 未配置 `api_keys` 且未启用分发限额时任意非空字符串可用；开启密钥管理或分发控制面后按单 Key 校验授权模型与额度 |

## 配置与环境变量

服务启动后可访问 `http://localhost:8080` 进入 Web 控制台完成可视化管理。

### 环境变量支持

| 变量名 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `AISTUDIO_PORT` | int | `8080` | API 服务监听端口 |
| `AISTUDIO_WEB_PASSWORD` | string | `""` | Web 控制台访问密码（亦可设置 `AISTUDIO_ADMIN_PASSWORD`） |
| `AISTUDIO_PROXY` | string | `""` | 出口代理地址，支持 `http://`、`https://` 或 `socks5://` |
| `AISTUDIO_DATA_DIR` | string | `data/` | 主数据持久化根目录（Docker 下为 `/app/data`） |
| `AISTUDIO_ACCOUNTS_DIR` | string | `data/accounts` | 账号持久化凭据目录 |
| `AISTUDIO_STATS_FILE` | string | `data/stats.json` | 模型调用与 Token 使用量统计持久化文件 |
| `AISTUDIO_ROTATOR_STATE_FILE` | string | `data/rotator_state.json` | 账号调度与 429 冷却状态持久化文件 |
| `AISTUDIO_CALL_HISTORY_FILE` | string | `data/call_history.jsonl` | API 调用记录持久化文件（供 `/api/call-records` 查询） |
| `AISTUDIO_CONFIG_FILE` | string | `config.yaml` | 模型规则与默认工具配置文件路径 |
| `AISTUDIO_PERSIST_STATS` | bool | `true` | 是否持久化模型调用与 Token 统计（1=开启，0=关闭） |
| `AISTUDIO_PERSIST_ROTATOR` | bool | `true` | 是否持久化账号 429 冷却与调度状态（1=开启，0=关闭） |
| `AISTUDIO_DEFAULT_TEXT_MODEL` | string | `gemini-3.7-flash` | 默认文本模型 |
| `AISTUDIO_TIMEZONE` | string | 自动探测 | Wire 协议交互时区（默认 `America/Los_Angeles`） |
| `AISTUDIO_LOCALE` | string | `en-US` | 浏览器环境语言（亦兼容 `WAA_LOCALE`） |
| `AISTUDIO_DISABLE_IPC_TRANSPORT` | bool | `false` | 设非空时禁用 `waa-signer` 的 `rpc.send` 代发，强制走 Python `httpx` HTTP/2 连接池 |
| `AISTUDIO_FIRST_BYTE_TIMEOUT` | float | `900` | 上游首字节响应等待超时秒数 |
| `AISTUDIO_SSE_KEEPALIVE_INTERVAL` | float | `15` | 下游 SSE / 慢响应保活心跳间隔秒数（`<=0` 关闭） |
| `AISTUDIO_FAILURE_SLOTS_PER_CALLER` | int | `5` | 每位调用方保留的失败现场快照上限 |
| `FORWARDED_ALLOW_IPS` | string | `127.0.0.1,::1` | 反代信任网段（用于提取 `X-Forwarded-For` / `CF-Connecting-IP` 真实客户端 IP） |
| `AISTUDIO_DISCORD_CLIENT_ID` | string | `""` | `/claim` 公益领卡门户 Discord OAuth2 Client ID（可选） |
| `AISTUDIO_DISCORD_CLIENT_SECRET` | string | `""` | `/claim` 门户 Discord OAuth2 Client Secret（可选） |
| `AISTUDIO_DISCORD_REDIRECT_URI` | string | `""` | Discord OAuth2 回调地址（如 `https://example.com/claim/callback`） |
| `AISTUDIO_DISCORD_GUILD_ID` | string | `""` | 领卡身份核验目标 Discord 服务器 ID（可选） |
| `AISTUDIO_DISCORD_VERIFIED_ROLE_ID` | string | `""` | 领卡要求具备的 Discord 身份组 Role ID（可选） |
| `AISTUDIO_CLAIM_SESSION_SECRET` | string | `""` | 领卡会话与设备信标 Cookie HMAC 签名密钥（启用领卡时配置） |
| `AISTUDIO_GE_BASE_URL` | string | `http://127.0.0.1:8800` | 同机 `ge-vps` 旁路聚合地址；**单跑纯 PG 反代请设为 `off`** |
| `AISTUDIO_GE_CONFIG_PATH` | string | `/srv/ai-gateways/ge-vps/config.json` | 同机 `ge-vps` 托管密钥同步路径；**单跑纯 PG 反代请设为 `off`** |
| `AISTUDIO_DUMP_REQUESTS` | bool | `false` | 是否在终端转储每次 API 交互报文详情（亦兼容 `DEBUG=1` / `AISTUDIO_DEBUG=1`） |
| `AISTUDIO_DUMP_FILE` | bool | `false` | 是否将请求与响应报文详情落盘保存（亦兼容 `AISTUDIO_DUMP_TO_FILE`） |
| `AISTUDIO_DUMP_DIR` | string | `dumps/` | 报文转储保存目录 |
---

## API 调用示例

支持以下鉴权方式：
- Query 参数：`?key=YOUR_API_KEY`
- 请求头：`x-goog-api-key: YOUR_API_KEY`、`x-api-key: YOUR_API_KEY` 或 `Authorization: Bearer YOUR_API_KEY`

### cURL 调用

<details>
<summary><b>1. 查询模型列表</b></summary>

```bash
curl http://localhost:8080/v1beta/models \
  -H "x-goog-api-key: your-api-key"
```
</details>

<details>
<summary><b>2. 文本生成 (Non-streaming)</b></summary>

```bash
curl http://localhost:8080/v1beta/models/gemini-3.7-flash:generateContent \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [
      {
        "role": "user",
        "parts": [{"text": "用简短的一句话介绍量子计算。"}]
      }
    ]
  }'
```
</details>

<details>
<summary><b>3. 流式生成 (Server-Sent Events)</b></summary>

```bash
curl http://localhost:8080/v1beta/models/gemini-3.7-flash:streamGenerateContent?alt=sse \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [
      {
        "role": "user",
        "parts": [{"text": "介绍一下 Python 协程的工作原理。"}]
      }
    ]
  }'
```
</details>

---

### Python SDK (google-genai)

使用 Google 官方 `google-genai` SDK 直连本代理服务：

```python
from google import genai

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://localhost:8080",
    },
)

# 1. 流式响应
response = client.models.generate_content_stream(
    model="gemini-3.7-flash",
    contents="解释一下什么是反应式编程？",
)
for chunk in response:
    print(chunk.text, end="", flush=True)

# 2. 非流式响应
result = client.models.generate_content(
    model="gemini-3.7-flash",
    contents="用 Python 写一个快速排序算法。",
)
print(result.text)
```

---

### 工具调用 (Function Calling)

```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://localhost:8080",
    },
)

# 定义工具声明
weather_tool = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="get_current_weather",
            description="获取指定地点的实时天气状况",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "location": types.Schema(
                        type="STRING",
                        description="城市或地区名称，例如 'Beijing' 或 'Tokyo'",
                    ),
                    "unit": types.Schema(
                        type="STRING",
                        enum=["celsius", "fahrenheit"],
                        description="温度单位",
                    ),
                },
                required=["location"],
            ),
        )
    ]
)

response = client.models.generate_content(
    model="gemini-3.7-flash",
    contents="今天杭州天气怎么样？",
    config=types.GenerateContentConfig(tools=[weather_tool]),
)

if response.function_calls:
    for call in response.function_calls:
        print(f"触发工具调用: {call.name}")
        print(f"调用参数: {call.args}")
```

---

## Web 管理控制台

系统内置静态打包的 Web 前端管理控制台（访问 `http://localhost:8080`）：

- **仪表盘 (Dashboard)**：实时展示服务健康状况、各模型请求量、成功率及 429 冷却指标。
- **账号管理 (Accounts)**：支持 Cookie 单条与凭据包批量导入、自动探测多账号、业务分组与预设方案一键切换、手动切换活跃账号或重置冷却状态。
- **调用记录 (Logs / `/logs`)**：展示最近 API 调用明细、状态、首字耗时与 429 冷却原因，支持按状态/模型/账号/关键字筛选与清空。
- **系统设置 (Settings)**：在线编辑与热重载 `config.yaml`、查看本地 WAA IPC 引擎状态、管理 API Key 以及动态调整日志级别与请求转储开关。
- **访问鉴权**：设置环境变量 `AISTUDIO_WEB_PASSWORD` 后自动开启登录鉴权守卫。

---

## 开发与测试

前端源码位于 `web/`，采用 Vue 3 + TypeScript + Vite + Tailwind CSS：

```bash
# 启动前端开发调试服务
cd web
bun install
bun run dev          # 启动开发服务（localhost:3000，代理至 8080）
bun run type-check   # 执行 TypeScript 类型校验
bun run lint         # 执行 ESLint 代码规范检查
bun run build        # 生产构建，产物输出至 src/aistudio_api/static
```

Python 端质量检查与测试：

```bash
# 执行代码风格与 Lint 检查
uv run ruff check .
# 执行静态类型检查
uv tool run pyright src tests
# 执行 Python 单元测试套件
uv run pytest
# 执行 Go WAA 签名器单元测试
bash waa-signer/build.sh --test
```

---

## 借物表与致谢 (Credits & Acknowledgments)

本项目在逆向工程、签名算法与协议实现过程中，参考并借鉴了以下优秀的开源项目与社区成果，在此致以诚挚的感谢：

- **[DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api)**：本仓库的上游基线项目，构建了干净的分层架构、Wire 编解码管道与无浏览器 `waa-signer` 集成底座。
- **[Mag1cFall/AIStudio2API](https://github.com/Mag1cFall/AIStudio2API)**：提供了嵌入式 SpiderMonkey 159 运行时与 Firefox 159 DOM / WebIDL 宿主现场实现，以及基于 uTLS 的网络栈设计，`waa-signer` 服务基于其核心逻辑适配抽离。
- **[Lianues/aistudio-pg-bridge](https://github.com/Lianues/aistudio-pg-bridge)**：开创了脱离本地浏览器的轻量化 WAA 证明签名服务思路，并确立了 `/v1/proof/mint` 接口规范。
- **[spinsnow](https://waa.spinsnow.fun)**：提供了公开稳定的 Node.js VM WAA 签名中继服务与环境参考。
- **[Camoufox](https://github.com/daijro/camoufox)** 与 **[go-browserforge](https://github.com/brainplusplus/go-browserforge)**：提供了真实浏览器环境指纹数据与反指纹追踪生成算法。

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 许可协议开源。
