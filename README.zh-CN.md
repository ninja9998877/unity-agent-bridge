# unity-agent-bridge

**让 AI agent 自己把 Unity 游戏开到出问题的那一幕，读完状态再回来改代码。**

[English](README.md) | [简体中文](README.zh-CN.md)

`Unity 2019+` · `AI Agent` · `场景级复现` · `MIT`

---

> **🤖 你是 AI agent？** 直接跳到 [**给 AI agent**](#给-ai-agent) —— 那是你的工作规则，读完再动手。
>
> **👤 你是人？** 往下读。

---

# 给人类

## 30 秒理解

复现一个场景级 bug，最难的一步不是修，是**到达现场**：登录、选服、点进某个界面、等一场战斗打到第 N 回合。
这步通常只能靠人手点，AI 只能在旁边等。

这个项目把那一步自动化了：

```
  AI / 脚本                        Unity 编辑器
      │                                 │
      │  写 Temp/xxx_cmd.json           │
      ├────────────────────────────────►│  AgentBridge 轮询(0.5s)
      │                                 │  反射分发到 [BridgeAction] 方法
      │  读 Temp/xxx_result.json        │
      │◄────────────────────────────────┤  同步执行，回写结果
      ▼                                 ▼
   拿到 state → 断言 → 下一步       游戏已在目标现场
```

**核心设计：框架固定，场景库随问题生长。**

不预置一堆 API，而是让 AI 遇到具体问题时，**按那个问题的代码逻辑现场加一个最直达的 action**。
加一个方法就是一个新能力，编译后立刻可用。

## 向运行中的编辑器或 Android 开发包下发任务

Agent 可以先查询目标支持的动作，再把整条路线交给目标执行，最后读取断言和采样结果。编辑器沿用 `actions`、`send` 和 `recipe run`。Android 通过 USB ADB 与开发包的私有目录通信，可接入仓库提供的运行时桥或项目自己的适配器。

```powershell
python tools/bridge.py --project <Unity工程> actions
python tools/bridge.py --project <Unity工程> recipe run <路线文件>
python tools/bridge.py device --serial <设备序列号> --package <开发包应用ID> describe
python tools/bridge.py --timeout 105 device --serial <设备序列号> --package <开发包应用ID> --payload <任务文件.json> plan
```

Android 命令固定输出一个 JSON 对象。`--enable` 写入私有目录的 `enabled` 标记，适配器决定何时读取标记。应用使用自定义目录时指定 `--channel`。适配器可通过 `describe` 公布动作与条件，并接收 JSON 路线。

适配器从 `files/<channel>/command.json` 读取命令并认领。命令对象最多 64 KiB，含宿主生成的 `id` 和 `action`。适配器执行结束后，以原子写入的方式回传 `files/<channel>/<id>.json`，其中要带上相同的 `id`、`action` 和布尔值 `ok`。适配器可用 `describe` 公布自身的动作和参数。

同台电脑上的多个 Agent 会话可以共享设备。CLI 按 ADB 序列号独占一次调用，项目跑测器可用 `AndroidBridge.reserve()` 独占整条路线，避免相互干扰。

支持事件的 Android 适配器可以向 `UnityAgentBridge` logcat 标签发送 JSON。消息包含 `protocol: 1`、应用 `package`、`channel`、本次进程的 `session`、递增的 `sequence` 和 `type`。状态变化使用 `state`，路线进度使用 `step`，结果文件写入完成后使用带请求 `id` 的 `response`。事件不包含账号、密码或原始日志。只有实现该协议的开发包可以使用 `--events`，旧包继续使用原有方式。

```powershell
python tools/bridge.py --timeout 100 device --adb <adb路径> --serial <设备序列号> --package <开发包应用ID> --channel <通道> --events <动作>
python tools/bridge.py --timeout 30 device-wait --adb <adb路径> --serial <设备序列号> --package <开发包应用ID> --channel <通道> --session <status返回的eventSession> --after-sequence <status返回的eventSequence> --type state --state <状态>
```

跨多个步骤的 Agent 应使用 `with bridge.events() as events:` 保持订阅，先读 `status` 获取当前状态、`eventSession` 和 `eventSequence`，再用 `events.wait_for(...)` 按会话和序号等待后续状态或步骤。`bridge.send(..., event_stream=events)` 用结果事件唤醒并读取一次结果文件。短命令行等待依赖设备日志的有限缓存，长流程应保持订阅，重启后以新会话重新建立基线。

## 编辑器接入

这是刻意设计的 —— 你不需要为了调试而改动任何生产代码：

| 维度 | 做法 |
|---|---|
| **业务代码** | **一行不改。** 读私有成员、调私有方法一律走反射 |
| **场景 / Prefab / 配置表** | 不动，也**不用往场景里挂 GameObject**（靠 `[InitializeOnLoad]` 常驻） |
| **工程设置** | 不动。`ProjectSettings/` 一个字节都不写 |
| **正式包** | 放 `Assets/Editor/` 下 → 编辑器专用编译，**打包自动排除** |
| **版本控制** | 指令与结果文件在 `Temp/`，不入库 |

唯一的「侵入」就是**新增两个 `.cs` 文件**。不想要了直接删掉，工程立刻回到原样。

---

## 三条「不需要」

和另外两条常见路线比：

| | OS 层自动化（截图 + 坐标点击） | Unity 官方测试框架 | **本工具** |
|---|---|---|---|
| **无需 OS 级操作** | ❌ 要鼠标注入、坐标标定 | ✅ | ✅ |
| **无需装包 / 配 asmdef** | ✅ | ❌ 要装包、要配置 | ✅ |
| **无版本门槛** | ✅ | ❌ 绑定包版本 | ✅ |
| **能验证 UI 手感 / 渲染** | ✅ | ❌ | ❌ 那是 OS 层的地盘 |

- **不需要 OS 级操作。** 不做坐标点击、不注入鼠标事件 —— 所以不受分辨率、窗口位置、DPI 标定的影响，
  也不会出现"点了但没点对地方"这类问题。
- **不需要 Unity 提供 API。** 不用装包、不用配 asmdef、不依赖测试框架。
  只用到 `EditorApplication.update` + 反射 + `System.IO` —— 这些是十几年没动过的稳定接口。
- **没有版本上限。** 没有任何一处依赖新版 Unity 才有的能力。

> 编辑器桥可复现场景和检查状态。接入 Android 适配器的开发包还可在设备上执行已登记的操作并采集性能。截图和实际触屏可用于补验渲染与手感。

---

## 为什么值得用

| 没有它 | 有它 |
|---|---|
| 人点 10 分钟到现场，AI 才能开始查 | AI 自己 1 分钟到现场 |
| 每次复现都要重走一遍热身流程 | 跑通的链路存成 recipe，下次直接回放 |
| AI 只能对着代码猜 | AI 能读到真实运行时状态 |
| 改完代码，验证还得靠人 | AI 自己改 → 自己复现 → 自己验证 |

## 快速开始

### 1. 把 Unity 侧脚本放进工程

复制 `unity/Assets/Editor/AgentBridge/` 到你工程的 `Assets/Editor/` 下。

> 放 `Editor/` 下 → 只在编辑器编译，**不会进正式包**。
> 依赖 `Newtonsoft.Json`（Unity 2018+ 一般已内置；没有就 Package Manager 装 `com.unity.nuget.newtonsoft-json`）。

编辑器 Console 出现这行就是好了：

```
[AgentBridge] 已就绪 (prefix=agentbridge)。监听: <工程>/Temp/agentbridge_cmd.json
```

### 2. 用命令行驱动它

```bash
export AGENTBRIDGE_PROJECT=/path/to/UnityProject   # 省得每次都写 --project

python tools/bridge.py actions                     # 看有哪些 action
python tools/bridge.py send ping
```

```json
{
  "ok": true,
  "action": "ping",
  "state": { "message": "pong", "unityVersion": "2020.3.27f1" }
}
```

### 3. 交给你的 AI agent

把 [`AGENTS.md`](AGENTS.zh-CN.md) 喂给你的 agent（Claude Code / Cursor / 自建 agent 都行）。

## 日常长什么样

假设要给"某场战斗第 5 回合的 buff 显示错乱"写个复现：

```bash
# agent 读代码，发现入场入口是 LoginManager，于是在 BridgeActions.cs 里加：

#   [BridgeAction("enter_battle")]
#   public static JObject EnterBattle(int battleId, int round, int seed = 0) { ... }

# 编译完后驱动：
python tools/bridge.py compile                             # 必须先过，否则驱动到的是旧代码
python tools/bridge.py session clear                       # 开始记录（含返回值摘要）
python tools/bridge.py send play
python tools/bridge.py send login --arg account=test01 --arg password=xxx
python tools/bridge.py send select_server --arg serverId=1001
python tools/bridge.py send enter_battle --arg battleId=100001 --arg round=5 --arg seed=12345
```

```json
{
  "ok": true,
  "action": "enter_battle",
  "state": {
    "round": 5, "leftHp": 48200, "rightHp": 51300,
    "buffs": [ { "id": 34, "stack": 2, "remainMs": 3200 } ]
  }
}
```

拿到状态就能断言，配合 `bridge.py log` 读编辑器日志定位。

**跑通之后别浪费**：

```bash
python tools/bridge.py recipe save battle-100001-r5             # 固化这条链路
python tools/bridge.py recipe run battle-100001-r5              # 以后一条命令回放
python tools/bridge.py recipe run battle-100001-r5 --from 4     # 或只复用后半段
```

## 配套建议：用代码图谱找代码，用本工具到现场

两者分工很干净：

- **代码图谱负责「找到」** —— 这个面板谁在打开、这个 VO 定义在哪、谁调用了这个方法
- **本工具负责「到达」** —— 把游戏开到那个状态，再读回运行时数据

**为什么需要它**：本工具的价值，取决于 agent 能不能快速搞清「现场是怎么到达的」，
而那一步全靠读代码。在大型 Unity 工程里 `grep` 是陷阱：`Assets/` 巨大、同名类遍地、
字符串匹配经常被注释和字面量命中 —— 一次搜索吐回几十个文件把上下文吃光，还未必找对。

### 推荐：[codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp)

把代码库索引成**持久知识图谱**，而不是每次现搜：

- 基于 tree-sitter AST 覆盖 160+ 种语言，再用 **Hybrid LSP** 做语义类型解析（**包含 C#**）
- 产出函数、类、调用链、HTTP 路由、跨服务引用的图谱
- 15 个 MCP 工具：搜索、调用链追踪、架构总览、影响面分析、Cypher 查询、死代码检测
- **原生二进制、零依赖**（不需要 Docker / 语言运行时 / API key），全部本地处理
- 自带 3D 图谱可视化（`localhost:9749`）

官方基准称：5 次结构查询约 **3,400 token**，而逐文件搜索约 **412,000 token**。

装上之后，agent 的第 ① 步（读代码搞清路径）就从「翻半天文件」变成「查一次图谱」，
省下的全是 token 和时间。

> 这只是**建议**。如果你把 `AGENTS.md` 交给了 agent，它被要求在相关时会主动向你提这一条，
> **装不装由你决定** —— 它不该擅自安装，也不该因此卡住不动。

---

## 这东西算什么？（Skill / MCP / 本工具）

**一句话：MCP 是「你先把工具做好给 agent 用」；本工具是「agent 自己造工具」。**

| 维度 | Skill | MCP | **本工具** |
|---|---|---|---|
| 本质 | 知识 / 规程 | 工具协议 | 工具 + 规程 |
| **能力由谁定义** | 写 skill 的人 | 写 server 的人 | **agent 自己，运行时生长** |
| **加一个能力要做什么** | 改 `SKILL.md` | 改 server 代码 → 重新部署 → 客户端重连 | **写一个 C# 方法 → 等编译** |
| **能力集何时定型** | 加载时 | server 启动时 | **事先不定型，跟着问题走** |
| 能否执行 | ❌ 不能，只教怎么做 | ✅ | ✅ |
| 传输方式 | 加载进上下文 | JSON-RPC（stdio / HTTP） | 文件协议 + 命令行 |
| 宿主门槛 | 支持 skill 的客户端 | 支持 MCP 的客户端 | 任何能跑命令的 agent |
| 典型用途 | 传授判断力与流程 | 稳定、通用的工具（查库 / 发 HTTP / 读文件） | 项目内、随问题变化的探查能力 |

### 为什么「agent 自己加 action」是本质差别

调试 bug 时要到达的状态**事先无法枚举** —— 你不可能预先把「某场战斗第 5 回合、带 2 层光环 buff、左边血量低于 30%」写成一个 MCP 工具。

**MCP 的工具集是固化的**：想加一个工具，就得改 server 代码、重新部署、让客户端重连。而这里 agent 读完代码就能写一个方法，Unity 编译完能力就有了 —— **工具集是活的**。

这也是为什么本项目里 `AGENTS.md` 花了大量篇幅讲「怎么加 action」而不是「有哪些 action」。

### 那 MCP 什么时候更合适

能力集**已知且稳定**、并且**跨项目复用**的场景：读数据库、发 HTTP、操作文件系统。
这些正适合固化成工具。另外 MCP 不依赖 shell，在禁用命令行的沙箱里反而是唯一选择。

### Skill 呢

Skill 不执行任何东西，它的价值在传授**判断力**：什么时候该加 action、为什么不能模拟点击、
卡住了先量 `frame` 而不是猜网络。本项目的 `AGENTS.md` + `docs/` 就是这部分 ——
它是 skill 的现成素材，可以直接打包成一个 skill。

**建议**：常态用 CLI；想把判断力交给 agent 就打成 skill；
只有遇到「必须固化 + 跨项目复用 + 无 shell」的场景才上 MCP。

## 适合 / 不适合

**适合**：编辑器内的场景级复现、状态断言、批量回归、给 AI 提供"能到达现场"的能力。

**不适合**：真机验证、UI 交互手感、渲染表现、需要真实点击/输入的体验测试。
那些属于 OS 层自动化（截图 + 坐标点击）的范畴，两者互补而非替代。

## ⚠️ 一个必须知道的坑

**Unity 编辑器一旦失去 OS 焦点，播放循环会「完全停摆」**——不是降速，是彻底不走帧。

实测：失焦 115 秒内 `Time.frameCount` 一直是 **2**；重新聚焦后 6 秒到 203。

后果很隐蔽：所有靠 `MonoBehaviour.Update` 驱动的异步系统（资源加载、协程、网络回调）会一起卡死，
**表象极像网络问题或资源加载失败**。文件驱动的 agent 天然处于失焦状态，必踩。

两个反直觉点（都实测过）：

- `PlayerSettings.runInBackground = true` **对编辑器播放循环无效**
- `Application.isFocused` **不可靠**——失焦时它仍返回 `true`

`play` 动作已内置自动抢焦点作为对策。完整分析见 [`docs/pitfalls.md`](docs/pitfalls.zh-CN.md)，
踩坑全过程（含实测数据、误判经过）见 [`articles/`](articles/unity-editor-focus-play-loop-stall.zh-CN.md)。

**还有第二个**：**原生模态框**（最常见是场景脏了之后的「Save Changes?」）会把编辑器冻得一样彻底
—— 桥完全没响应，每条指令都只是超时。

```bash
python tools/bridge.py unblock     # 找到它并点「不保存」—— 绝不点「保存」
```

`send` 超时后会自动跑这个检查。但通用规则更简单：

> **超过一分钟没有任何反馈，就去看屏幕，不要接着等。**

## 目录结构

```
unity-agent-bridge/
├── README.md                       # 英文版（开源默认）
├── README.zh-CN.md                 # 你正在看的（人类部分 + agent 部分）
├── AGENTS.md                       # ⭐ 交给 AI agent 的完整规则（英文）
├── AGENTS.zh-CN.md                 # 同上，中文版
├── docs/                           # 每篇都有 xxx.md（英文）+ xxx.zh-CN.md（中文）
│   ├── architecture.md             文件协议、分发机制、与 batchmode 的关系
│   ├── adding-actions.md           ⭐ 怎么动态加 action
│   ├── recipes.md                  链路保存与复用
│   ├── pitfalls.md                 踩过的坑（失焦停摆排第一）
│   └── open-sourcing.md            加项目内容前的脱敏清单
├── articles/                       # 对外发布用的技术文章（可自由转载）
│   └── unity-editor-focus-play-loop-stall.md   失焦停摆的完整复盘
├── unity/Assets/Editor/AgentBridge/
│   ├── AgentBridge.cs              骨架：轮询 / 分发 / 自动抢焦点
│   └── BridgeActions.cs            ⭐ agent 实时编辑的文件（只放通用能力）
└── tools/
    ├── bridge.py                   命令行驱动
    └── recipes/                    链路库
```

> **关于语言**：文档约定与 GitHub 惯例一致 —— 主名放英文，中文加 `.zh-CN.md` 后缀。
> 每篇文档标题下都有一行切换链接。

## 常见问题

**Q：一定要用 Python 吗？**
不用。`bridge.py` 只是把文件协议包成了好用的命令。协议本身就是两个 JSON 文件，
任何语言、甚至手工 `echo` 都能驱动。

**Q：能跟别的工具/agent 并存吗？**
能。`--prefix`（或环境变量 `AGENTBRIDGE_PREFIX`）隔离各自的指令文件。

> ⚠️ **prefix 对不上时表现为「Unity 没响应（超时）」**，很容易被误判成弹窗/失焦。
> `bridge.py` 默认 `--prefix agentbridge`；如果你项目里的桥（比如 `TestBridge.cs`）
> 写死了 `testbridge`，就必须显式带 `--prefix testbridge`，否则两边读写的是不同文件。
> 先看 `Temp/` 下真实的文件名再定 prefix。

**Q：项目专有的 action 会进这个仓库吗？**
不会。`BridgeActions.cs` 只放通用能力，项目专属请另建文件（同样打 `[BridgeAction]` 就会被发现），
这样两边能各自独立升级。

**Q：和 EditMode 测试什么关系？**
互补。编辑器**关着**时跑 EditMode 测试（快、适合纯逻辑）；编辑器**开着**时用本项目（能到场景现场）。
两者互斥，不能同时开。

---

# 给 AI agent

> 完整规则见 [`AGENTS.md`](AGENTS.zh-CN.md)。这里是精简版，够你开工。

## 硬性规则

1. **不要模拟人的点击。** 加 action 要「一步到位」直达现场，不是 `click(100,200)` 点过去。
   点坐标属于 OS 层自动化的活。
2. **加 action 前先读代码。** 搞清"这个现场正常玩是怎么走到的"，照那条真实路径写。
   **猜出来的路径会把你带到错误状态，比到不了更糟。**
3. **涉及随机的场景必须支持传随机种子。** 不然 bug 复现不出来。
4. **返回关键状态。** 返回值是你的断言依据，比看截图可靠。
5. 使用反射调用链时记录步骤和结果，复用已验证的游戏路径。
6. **项目专有的 action 单独放文件**，别混进 `BridgeActions.cs`。

## 标准工作流

```
① 读代码      → 搞清「怎样才能到达那个现场」
② 加 action   → 在 BridgeActions.cs 里写一个最直达的方法
③ 编译        → Unity 自动编译，几秒
④ 驱动        → bridge.py send <action> --arg k=v ...
⑤ 读状态+日志 → bridge.py send ... / bridge.py log --tail 100
⑥ 定位→改代码 → 回到 ③
⑦ 跑通了      → bridge.py recipe save <名字>
```

## 加一个 action

```csharp
/// <summary>直接到达「某场战斗的第 N 回合」</summary>
[BridgeAction("enter_battle")]
public static JObject EnterBattle(int battleId, int round, int seed = 0)
{
    // 1. 按项目里真实的入场路径把游戏送到目标现场
    // 2. seed != 0 时固定随机，保证可复现
    // 3. 返回关键状态供断言
    return new JObject { ["ok"] = true, ["round"] = round, ["leftHp"] = ..., ["buffs"] = new JArray(...) };
}
```

- `public static`，返回 `JObject`；参数支持 `int`/`float`/`bool`/`string`，名字对应 `--arg k=v`
- `[BridgeAction("名字")]` **自动被发现，不需要注册**
- 命名：`动词_对象`（`enter_battle`、`set_hero_level`）

> **找真实路径的技巧**：很多项目自带开发者/调试面板（快速登录、跳关、发道具），
> 它们已经帮你找好了最短路径，**照抄它们的调用方式**最省事也最正确。

## 卡住了？先量循环活没活

```bash
python tools/bridge.py send frame      # 隔几秒再发一次，比对 frameCount
```

- `frameCount` 在涨 → 循环正常，是**逻辑问题**，去读日志
- `frameCount` 不动 → **循环被挂起了**（编辑器失焦 / 暂停 / 正在编译）。
  此时所有异步系统都不推进，**你看到的一切"异常"都是假象**

> **别在没有 `frame` 证据的情况下断言"是网络问题 / 资源问题"。**

而**所有指令都不回话**时，按这个顺序排查：

```bash
python tools/bridge.py unblock        # ① 是不是弹了原生模态框？（编辑器会整个冻住）
python tools/bridge.py send frame     # ② 循环还活着吗？
python tools/bridge.py compile        # ③ 是不是编译挂了、Unity 还在跑旧程序集？
```

> **超过一分钟没反馈 → 看屏幕，别接着等。**

## 复用跑通的链路

```bash
python tools/bridge.py session clear                   # 开始前清一次
# ... 正常驱动 ...
python tools/bridge.py recipe save my-flow             # 跑通后固化
python tools/bridge.py recipe run my-flow              # 整条回放
python tools/bridge.py recipe run my-flow --from 3     # 只复用后半段
```

排查时这两条最省事（session 会记下每步的返回值摘要与耗时）：

```bash
python tools/bridge.py session tail -n 20              # 最近 20 步 + 返回值摘要 + error
python tools/bridge.py session stats                   # 按 action 汇总：次数 / 失败 / 平均耗时
```

保存后手工补两样（自动生成给不了）：**`wait`/`expect` 等待条件**、**seed 固定随机**。
写法见 [`docs/recipes.md`](docs/recipes.zh-CN.md)。

> ⚠️ **recipe 是私有资产**，里面有账号、服务器 ID、业务流程 —— **不要提交到公开仓库**。

> `session` 记录超过 8 MB 会自动轮转成 `_session.jsonl.1`（只留一代），不会无限涨。
> 每条指令带递增的 `seq`，同名 action 连发也能分清是哪一次的返回。

## 失败了怎么办：看错误码

每条失败都带码，可以按码分流，不用读整段文字：

```bash
python tools/bridge.py explain              # 列出全部错误码
python tools/bridge.py explain ZB-ACT-001   # 查一个码的含义和处理办法
```

| 段 | 含义 | 该做什么 |
|---|---|---|
| `ZB-CLI-0xx` | 命令行/环境不对，请求根本没发出去 | 改命令、补 `--project` |
| `ZB-BRIDGE-0xx` | 发出去了但没通（超时/编译拦截/模态框） | 修环境，别重试 |
| `ZB-ACT-0xx` | Unity 执行了但失败（找不到类型/实例为空/面板没开…） | 修链路顺序或 action 参数 |

结果 JSON 里同样带 `code`：

```json
{ "ok": false, "code": "ZB-ACT-001", "error": "找不到类型: XXX" }
```

> ⚠️ `ZB-ACT-*` 是从 C# 侧的自由文本**归类**出来的，只保证类别对；
> 认不出来的不给码（宁缺勿错）。详见 `docs/pitfalls.zh-CN.md` 第 13 条。

## 别做这些

- ❌ 为了让"一步到位"而绕过真实业务路径硬塞状态 —— 复现出来的不是真 bug
- ❌ 把项目专有逻辑写进 `BridgeActions.cs`
- ❌ 没有 `frame` 证据就说"是网络/资源问题"
- ❌ 把带凭据的 recipe 推到公开仓库

---

## License

[MIT](LICENSE)

## 编辑器反射调用链与事件

安装桥并完成一次编译后，可以在当前播放会话中提交 JSON 调用链，使用 `saveAs` 保存对象，后续用 `targetRef` 或 `{"ref":"名称"}` 引用。`parameterTypes` 可指定重载。游戏异步操作发起后，用 `waitForEvent` 接收完成或失败事件并继续；等待由编辑器更新循环驱动。

```json
{
  "steps": [
    {"type":"UIPanelManagerLocal","member":"Instance","operation":"get","saveAs":"manager"},
    {"targetRef":"manager","member":"OpenPanel","parameters":["City/UIBagPanel",[]],"parameterTypes":["System.String","System.Object[]"]},
    {"waitForEvent":{"name":"panel.opened","key":"City/UIBagPanel","failureName":"panel.failed"},"timeoutSeconds":30}
  ]
}
```

```bash
python tools/bridge.py --project <Unity工程> chain path/to/chain.json --timeout 60
```

桥可自动记录 Unity 的 `scene.loaded`，项目可以通过 `reflect_event_attach` 订阅静态 `Action<string,string,string>` 事件，三个参数依次为事件名、资源键、详情。查询使用 `send reflect_events --arg after=0`。`reflect_chain_start`、`reflect_chain_status` 和 `reflect_chain_cancel` 可供其他客户端直接调用。失败事件和超时会结束调用链并返回原因。事件缓冲区容量为 4096，任务及对象引用保存在当前编辑器域内，重新编译或域重载后需重新发起。相同资源的并发请求目前按事件名和资源键匹配，尚无单次请求 ID。

示例中的界面管理器和事件名称需要替换为项目实际类型和回调。


## 安卓真机反射调用链

将 `unity/Assets/AgentBridge/Runtime` 复制到 Unity 工程，确保项目包含 Newtonsoft.Json 和 Android JNI 模块，然后构建开发包。安卓端使用应用私有目录中的 `agentbridge` 通道，只有存在 `enabled` 标记才会启动。下面的命令可以创建标记，创建后需要重启应用。热加载程序集的项目需要在加载后的游戏启动路径调用 `AgentBridgeRuntime.AndroidReflectionBridge.Attach()`。

```bash
python tools/bridge.py device --serial <设备> --package <开发包应用ID> enable
python tools/bridge.py --timeout 60 device --serial <设备> --package <开发包应用ID> --payload chain.json reflect_chain
```

`chain.json` 的 `steps` 与编辑器调用链格式一致，可以调用、读取或设置成员，通过 `saveAs` 保存对象供 `targetRef` 使用，并等待条件或事件。响应中的 `chain` 包含每步结果，失败时返回出错步骤和原因。游戏可以调用 `ReflectionChain.Publish` 发布事件，也可通过 `attach_event` 动作和 `type`、`eventName` 参数订阅签名为 `Action<string,string,string>` 的静态事件。场景加载事件自动记录。事件缓冲区最多保存 4096 条，对象引用仅在本次链路内有效。IL2CPP 下的反射能力取决于项目保留的元数据和代码。

例如，以下 `chain.json` 可读取运行中应用的版本和帧号：

```json
{"steps":[
  {"type":"UnityEngine.Application","member":"version","operation":"get"},
  {"type":"UnityEngine.Time","member":"frameCount","operation":"get"}
]}
```

调用链提交后在设备端执行，每个等待步骤可以设置 `timeoutSeconds`。宿主等待超时不会取消设备上正在执行的链路，请根据任务设置足够的宿主超时和步骤超时。

**iOS 和鸿蒙尚未验证**，仓库目前没有这两个平台的设备通信适配器。
