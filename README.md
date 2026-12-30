# Dexter Studio — `dsh-plugin-sash-dexter`

把 **DeepSeek Harness (`dsh 0.3`)**、**Lumine2 SASH 双窗记忆（网页精简上窗）** 与 **Dexter-1 0.8B 本地视觉小脑** 封装成一个开箱即用的 `dsh` 插件与可视化工作台。

你用一句中文交代目标，AI 大脑按需规划，0.8B 视觉小脑在本地 GPU 上以 ~0.8 秒完成真实网页定位点击，运行中随时回车打断改道；涉及小红书、公众号等外部平台时，默认只传图填草稿、**自动停在「发布」按钮前等待人工确认**。

---

## 1. 为什么这样设计（核心产品价值）

传统 Browser-Use 每走一步就把完整 5.5K Token 的网页 DOM 和整张截图塞进历史上下文，跑 30～50 步既慢又贵；而只用纯无头服务器访问小红书等平台又极易触发风控。

本插件采用「**慢思考大脑 + 双窗记忆 + 本地视觉小脑 + 本机可见 Chrome**」四层分工：

| 层次 | 组件 | 职责 | 实测表现 |
| --- | --- | --- | --- |
| **大脑（规划与验收）** | 独立 `dsh 0.3` (`deepseek-flash`) | 拆解多步任务、处理异常、验收结果 | 小红书 14 步实测缓存命中 **93.0%** |
| **记忆（双窗省流）** | `sash_web_compact_upper` | 上窗只保留「精简 URL/状态 + Thought + Action」（~73–93 tok/步）；下窗只留最近 2 帧实时画面 | 50 步网页 5.5K DOM 省 **86.8%**（Lumine2 原版 68.0%；3～5 步思考间隔达 85.4%～87.9%） |
| **小脑（视觉点击）** | `Dexter-1 0.8B`（OpenAI 兼容网关） | 直接看 `1280×800` 画面输出精确点击坐标 `(x, y)` | 双卡 RTX 4000 (8GB) 实测 **~770–790ms / 次**，支持双卡轮询并发 |
| **执行器与工作台** | `mac_chrome_mcp.py` + `Dexter Studio` | 接管本机常规网络下的可见 Chrome，在 `http://127.0.0.1:8090` 实时展示直播画布、虚拟光标、省流洞察与一键手动接管 | 彻底规避无头机房 IP 300012 风控，支持图文上传与代码级安全护栏 |

### v0.3.0 双引擎架构：Blood Browser 轻快通道 + Mac Chrome & Dexter-1 0.8B 重交互通道

在不破坏原有「SASH 双窗 + Mac 可见 Chrome + Dexter-1 0.8B」链路的前提下，引入 26 MB 单文件无头浏览器 [`blood-browser`](https://github.com/context-dot-dev/blood-browser) 作为**轻快批量通道**，由 `index.js` 原生工具 `sash_engine_route` 确定性分流：

| 通道 | 底层引擎 | 适用场景 | 实测指标（Apple Silicon 本地冒烟） |
| --- | --- | --- | --- |
| **Fast Lane（轻快批量）** | `blood_browser` MCP (`127.0.0.1:9225/mcp`) | 公开文档/文章阅读、批量抓取转 Markdown/Links/Extract、本地开发页检查 | 启动 `7.3 ms`、内存 `~5.7 MB`、CDP 11/11 全过、截屏 `4.4 ms` |
| **Heavy Lane（重交互）** | `dexter_browser` (`mac_chrome_mcp.py` + `Dexter-1 0.8B`) | 小红书/公众号/X 等反爬或登录站、图文上传、Canvas/游戏、人工接管与 Guardian 审批 | 规避机房风控，绝不把 Cookie/密码交给无安全审计的 pre-alpha 无头内核 |

- **一键启动双引擎**：`bash scripts/03_start_mac_studio.sh` 默认同时拉起 `Mac Chrome MCP (8001)` + `Blood Browser MCP (9225)` 并透传 SSH 反向隧道（设 `ENABLE_BLOOD_FASTLANE=0` 可随时关闭）。
- **独立拉起 Blood Fast-Lane**：`bash scripts/04_start_blood_fastlane.sh`（默认 MCP `9225`；加 `--mode cdp` 可在 `9224` 作为 `headless_mcp.py` 的超轻量 CDP 平替，已内置 `PUT /json/new` 自动建页）。
- **端到端自测**：`python3 examples/test_04_blood_dual_engine.py`。

### v0.2 借鉴 Skydive 逆向原理落地的 6 项核心升级（全跨平台，不依赖 macOS 私有 API）
1. **实时低延迟画面流 + 帧代际栅栏 (`DisplayFrameFence`)**：`/frame.jpg` 与 `/stream.mjpg` 持续输出 `1280×800` 直播画面；页面跳转或用户手动抢占时立即递增 `frame_gen`，推理返回若发现画面已变更直接拦截过期点击（`StaleDisplayInput`）。
2. **精简 AX 语义树增量 Diff + 混合定位**：每步 `~16ms` 提取可见交互控件（带精确 `1280×800` 包围盒与焦点状态）并只传相对上一帧的增量 Diff；常规控件走 `Dexter-1 0.8B`（`~0.79s`）快点，窄输入框/无文字图标自动回退 `browser_click_node / browser_click_xy`，彻底消灭死循环重试。
3. **共享控制 (`Shared Control` + `input.nack` + `SecureInputFocus` + `ClickPacing`)**：用户点击停止/接管立即发送 `/nack` 推进帧代际并进入静默期；自动拦截密码框输入；命中「发布 / 删除 / 支付」等高危按钮时在代码层硬暂停，并在 Studio 弹出 **Guardian 审批浮窗** 等待人工放行或拦截。
4. **本地 SQLite (`user_version=4`) + 跨会话 VFS 记忆**：插件内置零依赖 `node:sqlite`，持久化 `state`（乐观锁 `state_revision`）、`files`（`preferences.md` / `memory.md` / `task/notes.md`）与 `history_blobs`，并直接向 `dsh` 暴露 `sash_vfs_list` / `sash_vfs_read` / `sash_vfs_write` / `sash_history_page` 原生工具。
5. **全链路分阶段耗时拆解 (`AVASTiming`)**：每步自动记录「截屏 → 0.8B 定位 → 帧栅栏校验 → 点击注入 → 页面稳定」毫秒级耗时，在「省流与记忆」视图一目了然。
6. **虚拟光标与矢量标注 (`Ink Overlay`)**：画布上以平滑插值虚拟光标与目标控件高亮框直观呈现 AI 的落点意图。

---

## 2. 第一步：一键部署 Dexter-1 0.8B 视觉小脑（GPU 服务器）

### 2.1 一键脚本部署（推荐）
在 Linux GPU 服务器（单张 8GB+ 显存，如 RTX 4000 / 3060Ti / 4090）拉取本仓库后直接运行：

```bash
# 单卡部署
bash scripts/01_deploy_dexter_gpu.sh

# 双卡并发轮询部署
DEXTER_DEVICES="cuda:0,cuda:1" bash scripts/01_deploy_dexter_gpu.sh
```

脚本会自动完成：创建虚拟环境 → 安装 PyTorch/FastAPI/Dexter-1 运行时 → 下载 `SteelmanLabs/Dexter-1-0.8B` 权重 → 自动生成 `chmod 600` 随机 API Key → 配置 `systemd --user` 常驻服务并开启开机自启。

### 2.2 手动核对与双卡扩容
`~/.config/systemd/user/dexter-openai.service` 与 `~/dexter-test/openai-gateway/.env` 均已就绪：
```bash
systemctl --user status dexter-openai.service
journalctl --user -u dexter-openai.service -f
```
> **一键双卡扩容**：把 `~/dexter-test/openai-gateway/.env` 中 `DEXTER_DEVICES=cuda:0` 改成 `cuda:0,cuda:1`，执行 `systemctl --user restart dexter-openai.service` 即可自动双卡轮询调度。

---

## 3. 第二步：一键安装并配置 `dsh` 插件（完全隔离，不污染现有环境）

在 GPU 服务器上运行（严格隔离到独立 `DSH_HOME`，不碰系统或他人 `~/.dsh`）：

```bash
DEEPSEEK_API_KEY="sk-你的DeepSeek密钥" bash scripts/02_install_dsh_plugin.sh
```

脚本会自动安装独立 `@deepseek-ai/dsh@0.3.0-rc.2`，通过 `dsh plugin --profile headless add` 挂载本插件，写入 `cordis.patch.yml`，并生成两个隔离启动脚本：
- `~/dexter-test/sash-dsh/run-dsh-mac.sh`（连接 Mac 可见 Chrome 反向隧道端口 `8001`）
- `~/dexter-test/sash-dsh/run-dsh.sh`（连接本机无头 Chromium 端口 `8000`）

插件注册进 `dsh` 后会自动生效 3 项能力：
1. **注入 SASH 双窗与安全护栏系统提示词**（`plugin:sash-dexter-browser`）：自动规范快慢思考节奏、2 次未命中自动退回 `browser_click_xy`、外部平台停在发布前。
2. **原生工具 `sash_dexter_health`**：在对话中一键检查 Chrome CDP 与 Dexter-1 连通性。
3. **原生工具 `sash_dexter_budget`**：按步数和思考间隔实时测算 SASH 双窗 Token 节省比例。

---

## 4. 第三步：一键启动 Mac 可见 Chrome 与 Dexter Studio

如果要操作小红书、微信公众号等带登录态与风控的真实后台，**强烈建议使用 Mac 本机常规网络下的可见 Chrome**，通过 SSH 反向隧道安全暴露给 GPU 服务器上的 `dsh`（无需在 Mac 开放公网/局域网端口）。

```bash
# 1. 复制并编辑本地配置（填入你的 GPU 服务器 IP、SSH 账号与 Dexter API Key）
cp .env.example .env && chmod 600 .env

# 2. 一键拉起：独立可见 Chrome (CDP 9223) + 本机 Chrome MCP (8001) + SSH 反向隧道 + Dexter Studio (8090)
bash scripts/03_start_mac_studio.sh
```

启动后打开 **http://127.0.0.1:8090** 即可进入 **Dexter Studio**（`Ctrl+C` 一键干净退出所有后台进程）：
- **默认视图（任务进度）**：左侧是实时浏览器画布与 Spotlight 命令栏，右侧是用人话呈现的步骤时间轴与安全停驻提示。
- **按需展开（省流与记忆）**：切换到右侧「省流与记忆」标签，可交互调节大脑思考频率（1～6 步），查看 SASH 省流曲线及上窗/下窗真实帧。
- **插件设置抽屉**：点击右上角「插件设置」，检查各组件在线状态、切换 `dsh 大脑规划 / 直连快测` 模式。

---

## 5. 第四步：运行 3 个递进实测例子

### 示例 1：体检 Dexter-1 0.8B 视觉定位网关（耗时 ~1 秒）
生成一张 `1280×800` 测试按钮图，验证 OpenAI 兼容接口与 GPU 视觉定位延迟：
```bash
export DEXTER_V1_URL=http://<GPU服务器IP>:8787/v1
export DEXTER_API_KEY=sk-dexter-你的密钥
python3 examples/test_01_dexter_api.py
```
预期输出：
```text
[1/2] /v1/models: ['dexter-1-0.8b']
[2/2] Grounding OK in 780.4ms -> coords=(960.0, 620.0) device=cuda:0
```

### 示例 2：验证 `dsh` 插件原生工具与浏览器联通（耗时 ~4 秒）
在 GPU 服务器上运行，验证 `dsh` 已加载 `dsh-plugin-sash-dexter` 并能调用 `sash_dexter_health`、`sash_dexter_budget` 与实时 `browser_state`：
```bash
bash examples/test_02_dsh_smoke.sh
```
预期输出：返回 Chrome CDP 已连接、Dexter-1 可用、`50 步 / 每 4 步慢思考` 节省 `86.8%`，并准确读回当前 Chrome 标签页 URL。

### 示例 3：真实小红书创作台图文草稿实测（安全停在发布前）
1. 在弹出的 Mac 可见 Chrome 窗口中，用手机小红书扫码登录创作服务平台（登录态会自动持久化到 `chrome-profile/`）。
2. 将一张 3:4 封面图放到 `uploads/xhs-demo-cover.png`。
3. 在 **http://127.0.0.1:8090** 点击 **「准备图文草稿」**，或命令行触发：
```bash
bash examples/test_03_xiaohongshu.sh
```
执行过程会自动完成：**切换上传图文 → `browser_upload` 装载封面 → `Dexter-1 0.8B` 视觉定位标题与正文框 → 填写中文标题与正文 → 截屏验收并安全停在「发布」按钮前**。运行中途你可以在命令行输入框随时打字回车，实时打断并改道。

### 示例 4：SOCKS5 内网隧道连接 + 5v5 3D MOBA 实战（含 GIF 动态图解）
完整图文教程与 5Hz 纯视觉微操脚本见：[docs/GUIDE_SOCKS5_AND_MOBA.md](docs/GUIDE_SOCKS5_AND_MOBA.md) · [examples/moba_pilot.py](examples/moba_pilot.py)

---

## 6. 目录结构

```text
dsh-plugin-sash-dexter/
├── package.json                       # dsh 0.3 Cordis 插件包描述
├── index.js                           # 插件主入口（SASH 提示词协议 + 原生工具 + 安全护栏）
├── .env.example                       # 本地配置模板（零密钥）
├── scripts/
│   ├── 01_deploy_dexter_gpu.sh        # 一键部署 Dexter-1 0.8B 单/双卡网关 + systemd
│   ├── 02_install_dsh_plugin.sh       # 一键安装独立 dsh 0.3 与本插件
│   └── 03_start_mac_studio.sh         # 一键拉起 Mac 可见 Chrome + MCP + 隧道 + Studio
├── studio/
│   ├── server.py                      # Dexter Studio 零依赖 HTTP + SSE 后端
│   └── static/index.html              # 产品级可视化工作台前端
├── mcp/
│   ├── mac_chrome_mcp.py              # Mac 可见 Chrome CDP -> Dexter-1 MCP 服务
│   └── headless_mcp.py                # Linux 无头 Chromium CDP -> Dexter-1 MCP 服务
├── deploy/
│   ├── dexter-gateway/                # Dexter-1 0.8B 双卡 OpenAI 网关 + systemd 模板
│   └── dsh-profile/cordis.patch.yml   # dsh 0.3 插件挂载配置模板
└── examples/                          # 3 个可直接运行的端到端测试例子
```
