# kairos

![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-red?style=flat-square) ![Node >= 20](https://img.shields.io/badge/node-%3E%3D20-brightgreen?style=flat-square) ![Runtime dependencies: 0](https://img.shields.io/badge/runtime%20dependencies-0-orange?style=flat-square)

[English](README.md) | **中文**

![KAIROS —— 思考 · 记忆 · 发起对话](docs/images/banner-zh.jpg)

**KAIROS**（Autonomous Initiative and Response Orchestration System 内核）是一个小型、零依赖的 agent 运行时，用于构建能**主动发起**对话而不仅是被动应答的智能体。内核提供自治 agent 所需的共享服务——类型化事件总线、内存态会话/消息存储、带重叠保护的间隔调度器、可插拔 LLM Provider、故障隔离的插件注册表——并把所有行为委托给插件；首个内置插件是**主动性对话**插件，决定 agent 何时应该主动开口。

它既可独立运行，也可作为两种宿主的主动性对话引擎：**Alma**（`src/alma-bridge/`）与 **Hermes**（`src/hermes-bridge/`，legacy）。

## 目录

- [架构](#架构)
  - [生命周期](#生命周期)
- [环境要求](#环境要求)
- [安装](#安装)
- [运行](#运行)
- [测试](#测试)
- [校准报告](#校准报告)
- [基线仿真](#基线仿真)
- [以 Alma 宿主运行](#以-alma-宿主运行)
  - [Alma 前置要求](#alma-前置要求)
  - [启动](#启动)
  - [命令行参数](#命令行参数)
  - [`almaBridge` 配置项](#almabridge-配置项)
- [QQ 桥](#qq-桥)
  - [环境要求](#环境要求-1)
  - [运行](#运行-1)
  - [配置项](#配置项)
- [Hermes 宿主（legacy）— 安装 hermes-agent 插件](#hermes-宿主legacy--安装-hermes-agent-插件)
  - [投递模式](#投递模式)
  - [前置要求](#前置要求)
  - [安装步骤](#安装步骤)
  - [验证](#验证)
  - [注意事项](#注意事项)
- [配置](#配置)
- [发送时机是怎么算出来的](#发送时机是怎么算出来的)

---

## 架构

```
kairos/
├── src/
│   ├── config/               # loadConfig()：环境变量默认值 + 可选 hermes.config.json
│   ├── core/                 # 类型定义、类型化事件总线、会话管理器、JsonStore、runtime 装配
│   ├── alma-bridge/          # Alma 宿主入口（会话适配 + 主动消息推送）
│   ├── hermes-bridge/        # 供 hermes-agent 插件使用的 HTTP sidecar 入口
│   ├── llm/                  # 基于 fetch 的 OpenAI 兼容 provider + 测试用确定性 mock
│   ├── plugins/              # Plugin / PluginContext 类型、故障隔离注册表
│   ├── scheduler/            # setInterval 任务，跳过重叠执行
│   └── builtins/
│       └── proactive-chat/   # 主动性对话插件（详见其 README）
├── qq-bridge/                # Python QQ 机器人 <-> Alma 守护进程 + POST /push 监听
└── hermes-plugin/kairos/     # hermes-agent 原生插件（桥接 sidecar）
```

> 内核刻意保持精简：零运行时依赖、通过全局 `fetch` 访问 LLM，对持久化、传输、UI 不做任何假设——这些都可以由部署环境（或后续插件）按需叠加。proactive-chat 插件的内部实现见 [`src/builtins/proactive-chat/README.md`](src/builtins/proactive-chat/README.md)。

### 生命周期

1. `loadConfig()` 从环境变量（`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`）解析 LLM 配置，并合并仓库根目录可选的 `hermes.config.json`。
2. `new HermesRuntime({ config, llm })` 创建事件总线、会话管理器（接入总线以发布 `message:appended`）、调度器、`JsonStore` 与插件注册表。
3. `runtime.register(plugin)` 注册插件（引导脚本会注册内置的 proactive-chat 插件）。
4. `runtime.start()` 启动调度器，然后按顺序执行各插件的 `init(ctx)`；某个插件抛错会被记录并跳过，不影响其他插件。
5. `runtime.stop()` 按相反顺序卸载插件并停止调度器。

`PluginContext.send(sessionId, content)` 是插件发声的唯一合法通道：追加 `agent` 角色消息并向总线发布 `message:outbound`。任何角色经会话存储追加的消息都会发布 `message:appended`；插件还会拿到 `PluginContext.storage`（`JsonStore`），用于把 JSON 状态持久化到 `storage.dataDir`。

## 环境要求

- Node.js >= 20（开发环境为 v24）——不依赖 bun
- npm（Node 20+ 自带任意版本即可）

## 安装

```bash
npm install
```

## 运行

```bash
npm run dev      # tsx src/index.ts —— 启动运行时，输出 "kairos runtime started"
npm run build    # tsc → dist/   （运行：node dist/index.js）
```

按 `Ctrl+C` 停止；SIGINT/SIGTERM 处理器会优雅停机。

## 测试

```bash
npm test         # vitest run（测试与源码同目录，*.test.ts）
```

## 校准报告

```bash
npm run report                    # 读取 .hermes-data/，写出 .hermes-data/reports/calibration-*.{json,md}
npm run report -- --data-dir DIR  # 指定数据目录
```

## 基线仿真

```bash
npm run sim                   # 用真实的心跳代码跑脚本化的周；数字漂移则退出码为 1
npm run sim -- --scenario G1  # 只跑一个场景
```

每个场景都带着它当初写定时产生的数字——一周发几条、首发落在何时、gate 被问了几次——决策代码的改动一旦改变了这些数字，会先在这里失败。时钟固定在 UTC，所以这些数字在任何时区的机器上都一样。场景的说明见[发送时机是怎么算出来的](#发送时机是怎么算出来的)。

---

## 以 Alma 宿主运行

`src/alma-bridge/` 启动同一套内核与 `ProactiveChatPlugin`：通过 `AlmaSessionAdapter` 把 Alma 的消息行规范化后喂给会话管理器，通过 `createAlmaDeliveryHandler` 把主动消息 POST 给 `alma-qq-bridge`。它不依赖 `src/hermes-bridge/` 或 `hermes-plugin/`，`hermesBridge.enabled` 可以保持关闭。

### Alma 前置要求

- Node.js >= 20 + npm（若要编译产物 `dist/`，先执行 `npm install && npm run build`）
- 通过 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 或 `hermes.config.json` 配置可用的 LLM
- `alma-qq-bridge` 已启动并接受 `POST /push`（请求体 `{qq, text}`，默认 `http://127.0.0.1:23102/push`）

### 启动

```bash
npm run alma                                      # 常驻运行：按插件配置的心跳间隔评估
npm run alma -- --run-once                        # 只评估一次后退出
npm run alma -- --enable --qq <qq-openid>         # 不改 hermes.config.json 直接启动
```

按 `Ctrl+C`（Windows 下也支持 SIGINT / SIGTERM / SIGBREAK）优雅停机。

### 命令行参数

所有参数均可选。出现任一已知参数，或带 `--enable` / `--run-once`，即表示本次启动启用 `almaBridge.enabled: true`。优先级：命令行参数 > `hermes.config.json` > 内置默认值。

| 参数 | 用途 | 默认值 |
| --- | --- | --- |
| `--config PATH` | 配置文件路径 | `<cwd>/hermes.config.json` |
| `--data-dir DIR` | 插件状态目录，开头的 `~` 会展开 | `~/.config/alma/kairos-data` |
| `--push-url URL` | `alma-qq-bridge` 推送地址 | `http://127.0.0.1:23102/push` |
| `--qq ID` | 会话 id 本身不是 QQ id 时使用的固定 QQ openid | `""`（直接把会话 id 当作 `qq`） |
| `--enable` | 本次启动启用 Alma 桥接 | `false` |
| `--run-once` | 启动后强制执行一次 `plugin.runOnce()` 并退出 | `false` |

### `almaBridge` 配置项

在 `hermes.config.json` 中设置：

```json
{
  "almaBridge": {
    "enabled": true,
    "dataDir": "~/.config/alma/kairos-data",
    "pushUrl": "http://127.0.0.1:23102/push",
    "qq": ""
  }
}
```

| 字段 | 默认值 | 用途 |
| --- | --- | --- |
| `enabled` | `false` | `npm run alma` 是否启动；显式命令行参数会在本次启动时覆盖它 |
| `dataDir` | `~/.config/alma/kairos-data` | proactive-chat 的 JSON 状态目录（情绪、HOLD 队列、发送时间戳） |
| `pushUrl` | `http://127.0.0.1:23102/push` | 接受 `{qq, text}` 的本地推送端点 |
| `qq` | `""` | 固定 QQ openid；留空则直接使用会话 id 作为 `qq` |

主动消息时机与内容仍由 proactive-chat 插件自身的 `delivery.mode` 与 `decision` 配置决定，见[配置](#配置)。

---

## QQ 桥

`qq-bridge/` 是一个 Python 异步守护进程，把 QQ 机器人接到本机 Alma 守护进程，并与 kairos 的主动消息投递形成闭环：

- 入站：QQ 机器人 WebSocket（`api.sgroup.qq.com`）→ 本机 Alma REST API（默认 `http://127.0.0.1:23001`）的 `POST /api/threads` 与 `POST /api/threads/:id/send`，用户与 Alma 会话的对应关系保存在 `MAPPING_FILE`。
- 出站：kairos 的 `src/alma-bridge/` 通过 `POST /push`（默认 `http://127.0.0.1:23102/push`）把 `{qq, text}` 发给桥，由桥回发到 QQ。
- 回复完整性：Alma（Go 版）以多个 part 流式返回（开场文本、工具调用、最终文本）。桥会等待最后一个终态 `text` part 连续 `ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS`（默认 `4.0` 秒）不再变化才回复 QQ，避免把开场白当成最终答案提前发出。

### 环境要求

Python >= 3.10、`httpx`、`aiohttp`；运行桥的测试还需要 `pytest`。

### 运行

```bash
pip install httpx aiohttp
python3 qq-bridge/main.py --env-file /path/to/.env --check-config   # 只校验配置，不联网
python3 qq-bridge/main.py                                          # 启动守护进程
python3 -m pytest qq-bridge/tests                                  # 桥的测试
```

`qq-bridge/alma-qq-bridge.service` 是 systemd unit 示例，安装前按实际主机修改 `WorkingDirectory`、`ALMA_QQ_BRIDGE_ENV_FILE` 和 `ExecStart` 路径。`--check-config` 只输出脱敏后的配置摘要，绝不打印或回显密钥。

### 配置项

凭据从环境变量读取，默认还会读取 `ALMA_QQ_BRIDGE_ENV_FILE`（`/root/.hermes/.env`）；命令行参数优先级高于 env 文件。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `QQ_APP_ID` | *（必填）* | QQ 机器人 AppID |
| `QQ_CLIENT_SECRET` | *（必填）* | QQ 机器人 client secret |
| `QQ_ALLOWED_USERS` | *（必填）* | 允许访问的 QQ openid 列表（逗号或空白分隔）；fail closed，为空则拒绝启动 |
| `QQBOT_HOME_CHANNEL` | `""` | 机器人默认归属频道 |
| `ALMA_QQ_BRIDGE_ENV_FILE` | `/root/.hermes/.env` | 只读 dotenv 文件 |
| `ALMA_BASE_URL` | `http://127.0.0.1:23001` | 本机 Alma REST 根地址 |
| `PUSH_HOST` / `PUSH_PORT` | `127.0.0.1` / `23102` | 本地 `POST /push` 监听地址（须与 `almaBridge.pushUrl` 一致） |
| `MAPPING_FILE` | `/root/alma-qq-bridge/threads.json` | QQ 用户 → Alma 会话映射文件 |
| `QQ_TOKEN_URL` | `https://bots.qq.com/app/getAppAccessToken` | QQ access-token 接口 |
| `QQ_API_BASE` | `https://api.sgroup.qq.com` | QQ REST/WebSocket API 根地址 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `ALMA_QQ_BRIDGE_TOOLS` | `mcp-search-proxy__web-search-prime_web_search_prime mcp-search-proxy__web-reader_webReader` | 新建 QQ 会话时通过 `PUT /api/threads/:id` 挂载的 MCP 工具键；置空则不挂载 |
| `ALMA_QQ_BRIDGE_REPLY_STABLE_SECONDS` | `4.0` | 最终回复文本保持不变多久后才发往 QQ（秒） |

命令行参数：`--env-file`、`--alma-base-url`、`--push-host`、`--push-port`、`--mapping-file`、`--check-config`。

---

## Hermes 宿主（legacy）— 安装 hermes-agent 插件

本仓库自带一个 [hermes-agent](https://github.com/NousResearch/hermes-agent) 原生插件（`hermes-plugin/kairos/`），把 proactive-chat 的主动性对话能力以 hermes 插件形式接入：插件自动拉起并监管 kairos sidecar（`src/hermes-bridge/`），把 hermes 的会话活动喂给 KAIROS 门控，在合适时机通过 `ctx.inject_message()` 主动发起对话。

### 实拍效果

来自我们 hermes-agent 测试环境的真实会话——晚上聊到 ONE OK ROCK…

| …次日清晨，kairos 自己打开了话题 |
| --- |
| ![晚上：关于 ONE OK ROCK 的对话](docs/images/chat-conversation.png) |
| ![次日清晨：主动问候](docs/images/chat-proactive.png) |

*（清晨消息记得昨晚的话题，推荐了《DETOX》专辑里的曲目，还附了一条行情提示——内容由 hermes 的 LLM 生成，时机由 KAIROS 门控决定。）*

> English guide: [README.md](README.md#install-as-a-hermes-agent-plugin)。

### 投递模式

`deliveryMode` 配置决定主动消息由谁执笔：

|  | `turn`（默认） | `verbatim` |
| --- | --- | --- |
| 消息由谁撰写 | hermes —— agent 重新进入对话并亲自撰写回复 | kairos —— sidecar 已生成最终文本 |
| 投递路径 | `ctx.inject_message()` | `hermes send --to <hermesSendTarget>` |
| 适用场景 | 希望 agent 先思考再开口 | 即发即忘的外发；需配置 `hermesSendTarget` |

### 前置要求

- hermes-agent（Python >= 3.11）已安装且 `hermes` 命令可用
- Node.js >= 20 + npm（sidecar 运行时）
- hermes 已配置可用的 LLM（`~/.hermes/config.yaml` 的 `model:` 段）

### 安装步骤

1. 构建本仓库（产出 `dist/hermes-bridge/main.js`）：

   ```bash
   npm install && npm run build
   ```

2. 拷贝插件目录到 hermes：

   ```bash
   # Linux / macOS
   cp -r hermes-plugin/kairos ~/.hermes/plugins/kairos
   # Windows (PowerShell)
   Copy-Item -Recurse hermes-plugin/kairos "$env:USERPROFILE\.hermes\plugins\kairos"
   ```

3. 告诉插件 sidecar 的位置 —— 设置环境变量（启动 hermes 前生效，推荐写进系统环境变量或 hermes 的 `.env`）：

   ```bash
   KAIROS_DIST="<本仓库绝对路径>/dist/hermes-bridge/main.js"
   ```

   > [!IMPORTANT]
   > 插件拷贝到 `~/.hermes/plugins/` 后，默认的相对路径 `~/.hermes/dist/...` 并不存在——**必须设置 `KAIROS_DIST`**；也可以改为在 `plugins.entries.kairos.settings` 里配置 `sidecarCommand` 数组。

4. 在 `~/.hermes/config.yaml` 中启用并放行注入（gateway 模式必需）：

   ```yaml
   plugins:
     enabled:
       - kairos
     entries:
       kairos:
         allow_gateway_injection: true   # gateway 模式主动注入必需
         settings:
           deliveryMode: turn            # turn=hermes 组织语言; verbatim=kairos 生成内容经 hermes send 直投
           port: 8671
           callbackPort: 8672
           # token 留空 = 每次启动自动生成随机 token（推荐）
   ```

### 验证

1. 确认注册：

   ```bash
   hermes plugins list            # kairos 应显示 enabled
   hermes plugins doctor kairos   # 应显示 registration passed、3 hook(s)
   ```

2. 启动 `hermes gateway`（或进入 CLI 会话），日志出现以下内容即安装成功：

   ```text
   [kairos] sidecar is healthy
   [kairos] kairos plugin ready
   ```

3. 触发检查——任意平台收到用户消息后，kairos hook 会把活动转发给 sidecar，心跳门控（默认 60s 一次）自动评估是否主动开口；`turn` 模式下通过 `ctx.inject_message()` 让 hermes 主动发起新话题。与 hermes 对话一轮后，可强制一次评估：

   ```bash
   curl -X POST http://127.0.0.1:8671/trigger -H "authorization: Bearer <token>"
   ```

   日志确认：`[kairos] inject_message -> True` 表示主动消息已被 hermes 接受。

### 注意事项

> [!WARNING]
> `turn` 模式的主动消息只会路由到**已存在**的会话（该平台/渠道此前有过入站消息）；对从未聊过的全新会话会记录 `no session_key observed` 提示。

> [!CAUTION]
> sidecar 默认只绑定 `127.0.0.1`；token 默认自动生成，显式设 `token: "none"` 才会关闭鉴权（**不推荐**）。

- 插件自身状态（情绪 / HOLD 队列 / 冷却计数）持久化在 `storage.dataDir`（默认 `.hermes-data/`），重启自动恢复。
- **sidecar 与插件要一起更新**（先 `npm run build`，再重新复制 `hermes-plugin/kairos`）。在 `turn` 模式下，hermes 会把每条 directive 当作一个用户回合来执行，并通过 `pre_llm_call` 把这个回合回传；directive 带有一行标记（`[kairos-proactive:…]`），插件和 sidecar 都会丢弃这条回声，所以一次主动外联不会被当作用户回复。只有两边都是新版本时防护才生效（契约版本 3）。每个结束的回合也会以 `turn-end` 到达 sidecar，并带上 `origin`（`reply`/`outreach`/`unknown`），sidecar 因此能区分回复与外联。
- 完整参考（路由细节、verbatim 模式、故障排查表）：[`hermes-plugin/kairos/README.md`](hermes-plugin/kairos/README.md)

---

## 配置

环境变量：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容 API 根地址 |
| `LLM_API_KEY` | *（空）* | Bearer 令牌 |
| `LLM_MODEL` | `gpt-4o-mini` | 模型名 |
| `JEV_API_KEY`（或 `CMD_API_KEY`） | *（空）* | Jev 判定 API 密钥（启用 KairosGate） |

`storage.dataDir`（默认 `.hermes-data`）是插件持久化 JSON 状态的目录；首次写入时懒创建，已被 git 忽略。

仓库根目录可选的 `hermes.config.json` 可覆盖以上任意默认值以及插件默认值，例如：

```json
{
  "llm": { "model": "gpt-4.1-mini", "requestTimeoutMs": 30000 },
  "plugins": {
    "proactiveChat": {
      "enabled": true,
      "decision": { "noSendAfterActivityMinutes": 5 }
    }
  }
}
```

会话/消息保留在内核内存中（持久化属于部署层面的事）。但 proactive-chat 插件会把自身的会话状态（情绪、HOLD stub、发送时间戳）快照到 `storage.dataDir`，重启后自动恢复。完整的插件行为、持久化语义与配置参考见
[`src/builtins/proactive-chat/README.md`](src/builtins/proactive-chat/README.md)。

设置 `JEV_API_KEY`（或 `CMD_API_KEY`）并将 `plugins.proactiveChat.decision.gate.mode` 设为 `"jev"` 即可启用 Jev 门控；详见插件 README。

有两个设置对所有模式都生效，另有一个选择发送策略：

- `decision.gate.minIntervalMinutes`（默认 `15`）——会话状态不变时，一次 gate 裁决被沿用多久。用户一说话或发出一次外联，gate 就会立即重新询问；状态变化后隔一个间隔再问；什么都没变则一小时后再问。设为 `0` 则每个可询问的 tick 都问。按默认值，沉默的一周约花 16 次 gate 调用，而不是每个心跳一次。
- `timezone.user`（默认：服务器自己的时钟）——读取安静时段和时窗所用的 IANA 时区，例如 `Asia/Shanghai`。只要服务器和用户不在同一个时区，就应该设置。
- `decision.policy`（默认 `"score"`）——**可选**的发送策略。`score` 不变，也就是下文所有数字所描述的策略。`utility-shadow` 是反馈驱动的 `utility` 策略的空跑：它评估并把"本会发送"的记录写进 `policy-shadow.jsonl`，但什么都不发（`score` 路径也不执行）。`utility` 让它直接决定（根据用户对外联的回应自适应沉默阈值、前瞻、抖动；阶段 1 只有 `resume` 意图）。完整行为见插件 README。

> 注意：你最后一条用户消息中最多 200 个字符会发送给门控提供方（Jev，或在 `llm` 模式下为你配置的 LLM），并保存在 `jev-audit.jsonl` 中用于校准 —— 如需抹除用户文本，请清理该文件。
>
> 每次成功外发还会向 `jev-outcomes.jsonl` 追加一行不含隐私的结果记录（仅 id、时间戳与概率，绝不含消息文本）；用户之后回复即记为 `engaged`，否则超过 `outcomes.engagementWindowHours`（默认 24 小时）后被周期性清扫记为 `ignored`。

## 发送时机是怎么算出来的

主动消息什么时候发？打分公式是：

```
score = intensity × timeFitness × silenceFactor × frequencyLimit
intensity      = (valence + arousal + 3 × socialNeed) / 5
timeFitness    = 07–09:1.0, 09–12:0.8, 12–18:0.7, 18–22:1.0, 22–23:30:0.5, 其余为 0
silenceFactor  = <60min:0.3, 60–360min:0.5, >360min:0.9
frequencyLimit = max(0.1, 1 - sentThisHour / maxPerHour)
```

`score ≥ sendThreshold`(默认 0.6)即触发发送；四个因子都随时间动态变化。
以下数字均由真实 `decide()` / `evolveEmotion()` 代码路径实测得出(非手算),
初始状态为"用户刚回复完"(`valence 0.7, arousal 1.0, socialNeed 0.1`)。

**关键机制 1 —— 静默阶梯主导首发时机。** `silenceFactor` 是阶梯函数
(硬编码常量,不可配置):沉默 <1 小时 = 0.3,1–6 小时 = 0.5,>6 小时 = 0.9。
它连乘在整体分数上,所以 1–6 小时区间内无论怎么调参,分数都被压住:

| 时段适应度 | 1–6h 静默内分数峰值 | 峰值时刻 |
| --- | --- | --- |
| 1.0(07–09、18–22) | ≈ 0.40 | 沉默约 4h |
| 0.8 / 0.9 | ≈ 0.32–0.36 | — |
| 0.7 | ≈ 0.28 | — |

默认阈值 0.6 之下,**沉默 1–6 小时期间不可能首发**。首发实际发生在静默跨过
6 小时阶梯之后:此时 fitness=1.0 的时段里 `score ≈ 0.73–0.76`,跨过 6h 后
遇到的第一个高分时段即触发。体感规律:中午聊完 → 约 6.25 小时后首发
(落在下一个 1.0 时段,如 18:15);下午 16 点后聊完 → 静默延续到次日早晨
(07:00 首发)。

**关键机制 2 —— 什么会重置静默阶梯。** `silenceMs` 是"会话最后一条消息
（任意角色）至今的时间"。delegate 的 directive 本身不会碰它，但有两样东西会：
`self` 模式下插件自己的发送会追加一条 agent 消息；在 hermes 下，宿主会把每个
结束的回合（包括外联自己触发的那个回合）报告为一次活动。所以在真实部署中，
每次外联都会让阶梯重新开始，下一次要再等 6 小时那一级：按默认参数，**每天
两条，18:00 和 07:00 各一条**，不管用户做不做反应。只有在"delegate 投递且宿主
不报告活动"的情况下，会话才会停留在 0.9 档，由 `cooldownMinutes` 和
`frequencyLimit`（`1 − sentThisHour / maxPerHour`）把重复发送控制在约每小时一条。
`npm run sim` 用场景 A 和 B 把这两种形态都固定了下来。

**关键机制 3 —— 用户回复重置情绪时钟。** 用户一条消息会把 arousal 抬升、
`socialNeed` 重置到 0.1,分数瞬间跌回接近零、再花数小时爬升。所以会话
"热聊中"永远不会触发主动消息(另有 `noSendAfterActivityMinutes` 护栏兜底)。

**调参指南。** 对**首发**时机而言,调 `sendThreshold` 或情绪参数影响很小
(阶梯主导),真正有效的旋钮是:

1. **`decision.timeWindows`** —— 哪些时段 fitness 够高。首发落在静默跨过
   6h 之后的第一个高分时段。
2. **`emotion.socialNeedGrowthPerHour`** —— 唯一能抬高 1–6h 静默区峰值的
   旋钮:从 0.2 提到 0.4,峰值从 ≈0.40 升到 ≈0.45,配合更低的
   `sendThreshold`(如 0.45)即可让 2–6 小时静默内的首次主动消息成为可能。
3. **`decision.maxPerHour` / `cooldownMinutes`** —— 控制连发密度，但只在静默
   阶梯没有被重置的情况下起作用（见机制 2）。
4. **`decision.maxPerDay`** —— 每日硬上限；预算吃紧时插件会把额度集中在
   高分时段，耗尽后当天静默。

作为参考，`npm run sim` 从周一 09:00 的一次对话起，用默认配置跑一周。阶梯
不重置时（场景 A）插件发 42 条，每天 6 条，落在 18:00、19:00、20:00、21:00、
07:00 和 08:00。宿主报告每个回合时（场景 B）发 14 条，每天 18:00 和 07:00 各
一条——而且无论用户是全部忽略，还是每条都在十分钟内回复（场景 F 和 G），这一周
都一模一样。这个分数感知不到用户做了什么；可选的 `decision.policy: "utility"`
策略能（见 [`docs/proactive-optimization-design.md`](docs/proactive-optimization-design.md)），
`npm run sim` 的 U1/U2 场景把它固定下来：从不回复的用户 4 周只收到 2 条，
每次都回复的用户每天至多 3 条，间隔 ≥8h。
