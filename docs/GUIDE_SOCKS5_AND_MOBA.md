# 本地 SOCKS5 隧道连接 + 5v5 MOBA 实战图文指南

本指南用两张动态图（GIF）与可直接复制的命令，讲清两件事：
1. **如何在本地通过 SOCKS5 安全连接远端 GPU 服务**（无需公网暴露端口、无需开 Mac 防火墙）；
2. **如何启动 `dsh + Dexter-1 + 5Hz 视觉反射` 实机打赢 5v5 3D MOBA（Starglade Astra）**。

---

## 一、本地 SOCKS5 隧道连接远端 GPU 服务

当你的 GPU 服务器部署在公司内网、实验室机房或跳板机后，本机无法直连 `http://<gpu-ip>:8787/v1` 时，只需一条加密 SSH 命令，就能同时打通两条通道：
- **正向 SOCKS5（`-D 127.0.0.1:10808`）**：本地请求 `http://127.0.0.1:8787/v1` 经 SOCKS5 透传直达远端 GPU 的 Dexter-1 0.8B 网关；
- **反向 MCP 隧道（`-R 127.0.0.1:8001:127.0.0.1:8001`）**：远端 `dsh` 大脑通过 `127.0.0.1:8001/mcp` 反向操控你 Mac 本机可见 Chrome。

![一条 SSH 双向隧道：本地 SOCKS5 连远端 GPU](./assets/01-socks5-tunnel-flow.gif)

### 第 1 步：一条命令建立 SOCKS5 + 反向隧道（Mac 本机执行）

```bash
ssh -N -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes \
  -D 127.0.0.1:10808 \
  -R 127.0.0.1:8001:127.0.0.1:8001 \
  <user>@<gpu-server-ip>
```

> 若经过跳板机，只需追加 `-J <bastion-user>@<bastion-host>` 即可穿透多层内网。

### 第 2 步：让本机 Python / MCP / 终端走 SOCKS5

1. 安装 `httpx` 的 SOCKS5 扩展（只需装一次）：
```bash
uv pip install --python .venv/bin/python "httpx[socks]"
```

2. 编辑项目根目录 `.env`（`chmod 600 .env`）：
```ini
# 注意用 socks5h://（带 h 表示由远端解析 127.0.0.1 与内网域名）
ALL_PROXY=socks5h://127.0.0.1:10808
DEXTER_V1_URL=http://127.0.0.1:8787/v1
DEXTER_API_KEY=sk-dexter-你的密钥
DEXTER_SSH_HOST=<user>@<gpu-server-ip>
BROWSER_TARGET=mac
```

3. 1 秒验证 SOCKS5 链路已通：
```bash
curl --socks5-hostname 127.0.0.1:10808 \
  -H "Authorization: Bearer $DEXTER_API_KEY" \
  http://127.0.0.1:8787/v1/models
```
返回 `{"data":[{"id":"dexter-1-0.8b"}]}` 即代表本地 SOCKS5 已打通远端 GPU！

> **备选方案（纯本地端口映射）**：如果某些脚本或第三方客户端不支持 `ALL_PROXY=socks5h://`，在 SSH 命令里直接加上 `-L 127.0.0.1:8787:127.0.0.1:8787`，即可免代理直接访问 `http://127.0.0.1:8787/v1`。

---

## 二、如何用本机 Chrome 实机打赢 5v5 3D MOBA（Starglade Astra）

实测地址：`https://kevintngo.github.io/starglade-astra/`（纯网页 3D WebGL 5v5 MOBA，支持右键走位普攻、`Q/W/E/R` 技能、`P` 商店出装、`B` 回城与小地图调度）。

![5v5 MOBA 实战全流程：从 00:00 开局到 19:28 逆风翻盘 Victory](./assets/02-moba-5v5-match-demo.gif)

### 为什么分成「慢大脑进局 + 5Hz 纯视觉快小脑打团」？
- **只用 LLM（3～5 秒/步）打实时 MOBA 必死**：等大模型思考完一轮，英雄已经在敌兵和防御塔下吃了 4 秒伤害。
- **快慢分层（Skydive / Lumine2 思路）**：
  - **开局与全局（`dsh + Dexter-1 0.8B`）**：负责打开游戏、选英雄（Sola）、点 `Start match` 进局，以及 `browser_game_combo` 连招块调试；
  - **实时对线与团战（`examples/moba_pilot.py`，5Hz / 200ms 一帧）**：纯读 `1280×800` 实时画面像素 + 合法 CDP 键鼠事件（**零修改游戏代码或内存**），实现真正不送人头的逆风翻盘。

### 3 步复现 5v5 比赛实测

#### 第 1 步：启动本机可见 Chrome 与 Dexter Studio
```bash
START_URL="https://kevintngo.github.io/starglade-astra/" bash scripts/03_start_mac_studio.sh
```
打开浏览器访问 **http://127.0.0.1:8090**，即可在 Dexter Studio 实时观看游戏画布与省流曲线。

#### 第 2 步：让 `dsh + Dexter-1` 自动选人开局
在 **http://127.0.0.1:8090** 输入框直接发送：
```text
点击 Start match 进入 5v5 比赛，等加载完成看到英雄出现在泉水后汇报
```
（也可以直接在弹出的 Chrome 窗口手动点 `Start match` 直接开局。）

#### 第 3 步：启动 5Hz 纯视觉微操控制器冲击胜利
另开一个终端运行：
```bash
.venv/bin/python examples/moba_pilot.py
```

脚本会以每 200ms 一帧的频率自动执行以下纯视觉策略，直到推爆敌方水晶弹出 **`Victory`** 并自动保存结算截图到 `local-shots/starglade-victory.png`：

| 战术模块 | 纯视觉判读方式 | 合法键鼠动作 |
|---|---|---|
| **防送人头保命** | 扫描底部血条顶部无文字条带（`y=726`） | `HP < 46%` 立刻右键左下角拉扯 + 按 `E` 位移逃生；脱战后按 `B` 回城满血 |
| **自动滚雪球买装** | 复活或回城满血且读到金币 `≥ 800` | 自动按 `P` 开商店，依次购入 `Ember plate → Long edge → Swift band → Keen shard` 后按 `Esc` |
| **自动技能加点** | 检测 `Q/W/E/R` 上方（`y=658`）升级 `+` 图标 | 按 **`R > Q > W > E`** 优先级自动点击加点 |
| **兵线与推塔纪律** | 扫描场上红条（敌兵/敌将/敌塔）与蓝条（己方兵线） | 不空兵线单人扛塔；躲在蓝兵身后瞄准残血目标放 `R/Q/W` + 右键走 A，沿小地图中路直推水晶 |

### 实机验收参考成绩（Normal 难度）
- **赛果**：`Victory`（19 分 28 秒 · Tide 8 塔 vs Ember 7 塔，从 4:12 落后逆风翻盘）
- **英雄数据**：Sola 14 级 · `3/8/3` · `34` 补刀 · `7,577` 金币 · 自动买齐 5 件实战装
- **上下文成本**：Dexter Studio 同屏统计 52 步累计省下 **765.9 万 Token（省 87.9% · 缓存命中 95%）**
