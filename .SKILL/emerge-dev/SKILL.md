---
name: emerge-dev
description: EMERGE-Policy 2.0 的开发说明：项目要做成什么、代码怎么分层、在这个仓库里写代码的规矩和动手流程。在 EMERGE-Policy 2.0 仓库里写代码、改代码、做设计之前先读。
---

# EMERGE-Policy 2.0 开发说明

回复和思考用中文。代码里的标识符、docstring、注释、commit message 用英文，跟现有代码一致。

## 1. 这个项目是什么

EMERGE-Policy 2.0 是一个以 **Graph Engineering** 为核心的多本体（多台异构机器人）协同框架。

- **主 Agent 不直接解任务**。它把用户目标画成一张 Graph，启动它，看 Graph 传回的消息，再分阶段续画或修改这张图。
- **节点（Node）承载具体功能**，形式不限：Agent、小模型、函数都行。节点负责操作机器人、加工观测、校验结果、在线写代码等。每个节点声明自己可能的结局（outcome），收请求的还声明收什么请求（`Request`）。主 Agent 还能现场写新的节点类型。
- **边有两种**：
  - 连接：两个节点互发消息，不分方向，决定谁能看到什么。操作节点经它向替它干活的节点发请求、收回结果，也经它把攒下的情况直接交给接手的节点（对方还没启动，消息就排队等它）。
  - 启动边：等别的节点以指定结局结束才启动，表达先后、等待和按结局分叉。
- **图只往前长**。结束的节点连同结局永远留在图里，节点不重启；要重做就新增节点。
- 项目的完整打算、哪些已有、哪些还没拍板：读 `references/vision.md`。

## 2. 代码地图

```
emerge/
  config events exceptions callbacks   基础
  models/          模型层：OpenAI responses / chat_completions、Anthropic messages；流式、重试
  graph/           Node 基类与 NodeContext 协议、消息与引用、边、注册表、校验、patch、图文件 spec
  storage/         SQLite，一个对话一个库
  runtime/         supervisor（启停节点）、bus（消息盖章）、节点子进程、改图提交、关闭与接着跑、反馈、转录与节点日志（transcript）
  agent/           通用 Agent 模块：messages、tool、middleware、state、context、loop、skills、permissions、memory
                   主 Agent：agent、session、inbox、control、tools/、prompts/
  tools_library/   共享工具库，任何 agent 都能挑：robot.py、files.py（read_file、glob、grep）、images.py、compute.py、
                   memory.py（单任务 memory 的三个工具，按各 agent 自己的 memory 生成）
  nodes/           emerge 自带的节点类型，每个对话都注册：robot_agent/（操作本体的节点 Agent：node、agent、tools/、prompts/、skills/）、
                   grasp_preview/（操作节点要时才算抓取、画在图上的普通代码节点：node）、
                   action_review/（操作节点每个动作结束后自己对比前后两拍、发回给它的普通代码节点：node、review）、
                   verify/（只靠看判断场景里一件事成不成立：node、prompts/）；deps.py（节点里 agent 共用的 deps）、
                   gripper.py（body.json 里的夹爪：查碰撞、画虚影、量两指间距，grasp_preview 和 action_review 共用）
  application.py cli.py   把上面组装成一个应用
  workspace_template/     新工作区整个复制它：config.json、AGENTS.md、USER.md、memory/（全局 memory：ego 动作的示例图和说明）
robot/             机器人层，和 emerge 平级
  base/            protocol（文件格式、manifest）、client（RobotClient）、simulation（时钟循环、driver 接口、写盘线程）
  robodojo/        RoboDojo 驱动、manifest.json、config.json
model_services/    模型服务，和 emerge 平级：SAM3、GraspNet 各一个服务进程；protocol、server、client、launch（启停）、
                   config.json（端口、卡、权重）、<名>_server.py
tui/               终端界面，为每个对话启动机器人底层，打开时启动模型服务、退出时关掉
web/               网页前端，和 TUI 并存：hub（最多 10 个对话，每个一个 worker 进程，跑一个 Application 和它的仿真）、
                   feed（每个标签页只发变化）、app（HTTP + WebSocket）、frontend/（React + React Flow，npm 构建到 dist/）
third_party/RoboDojo  third_party/sam3  third_party/graspnet-baseline   子模块
checkpoints/       模型服务的权重，不进版本管理
```

**依赖方向，必须守住：**

- `graph` 不依赖 runtime、storage。
- `agent` 的通用模块不依赖 runtime、storage、graph，也不依赖主 Agent 的 inbox、control、session。主 Agent 和 robot_agent、verify 节点都用它们组装自己，以后的节点 Agent 也一样。
- `nodes` 不 import runtime、storage：节点在自己的进程里只经 `NodeContext` 和运行时打交道。
- `tools_library` 不 import runtime、graph、storage，因为节点进程要直接加载它。
- `agent/__init__.py` 延迟导入主 Agent 的名字，导入通用模块时不拖进 runtime。
- emerge 只通过 `RobotClient` 和对话文件夹下的 `robot/` 文件跟机器人打交道，不碰驱动。
- `web` 和 `tui` 一样是前端：只用 `Application`、运行时的流和转录、`tui/state.py` 的 `ViewState`、机器人文件和模型服务启停器，不改它们；emerge 不 import web。
- `model_services` 不 import emerge、robot、tui；服务进程才导入 torch 和模型包，客户端只导入服务模块拿 `DESCRIPTOR`。emerge 只经它的客户端调模型服务，TUI 只经它的 `ModelServices` 启停。

改 runtime、agent、工具、机器人层之前，读 `references/architecture.md`。

## 3. 写代码的规矩

用户对代码要求很严。**写任何代码之前，先读 `references/code-style.md`**（命名与术语、函数结构、类型、错误处理、docstring、注释），写完按它最后一节逐条自查。下面是总的原则：

1. **在开发，不是在打补丁。** 改一件事之前，先盘点这类信息现在写在哪几处、各被谁读。方案的目标是收成**单一来源**，不是让几处变得一致。
2. **不留兼容。** 旧接口、旧文件、旧常量直接删掉，不留别名、兼容层，也不写"以后再删"。一个文件没人读了，就不再写它。
3. **一起改到位。** 代码、docstring、注释、`docs/robot-interface.md`（包括开头的更新记录）、提示词、`__init__` 的导出列表一起改。改完用 grep 确认旧名字、旧说法一处不剩。
4. **简洁。** 只被调用一次的小逻辑直接内联，不要单独抽函数。不过度防御：不为不会发生的情况加检查、兜底、重试。
5. **内部的事内部做。** 比如 robot 的 base 内部换实现，不要为此改 `RobotDriver` 接口或去动具体驱动。必须改 driver 接口时，先说理由、征得同意；同意后按新接口改彻底。
6. **说"缺 X"之前先查。** 先 grep `emerge/` 和 `robot/`，再看 `docs/robot-interface.md`。措辞要分清是"X 不存在"，还是"X 在 A 层有、B 层没接上"。例：本体档案早就在 `robot/robodojo/manifest.json` 里，缺的是 emerge 一侧把它接上。
7. **设计 agent 机制先对照主流做法。** 工具、上下文、记忆、技能这类机制，先说清 OpenAI/Anthropic tool use、MCP、LangChain 一般怎么做，再落到代码，不自己发明一套。工具说明只写在工具定义（docstring）里，不另写提示文件。
8. **用户定下的名字和字段，不要自作主张删改。** 例：`TurnContext` 的 `workspace`、`run_id`、`intent_counter` 是用户要求保留的。
9. **用户认同"某处不对"的点要做进实现。** 讨论中用户同意某处有问题，就算你之前说过"不用改"，也要一起改掉。

## 4. 动手流程

1. 读相关代码和文档（第 6 节）。
2. **盘点**：把要改的这类信息现在写在哪几处、各被谁读，列成表给用户看全貌。
3. **提方案**，用户同意了再写。架构级的决定一定先问。
4. 按 `references/code-style.md` 实现，同步文档、提示词和导出列表。
5. grep 确认旧说法清干净了，再按 `references/code-style.md` 最后一节自查。
6. 按 `references/verify.md` 验证。汇报时如实说跑了什么、结果是什么、哪一步没跑。

不要擅自做的：

- `references/vision.md` 里"还没拍板"的设计，不要顺手实现。
- 没被要求时，不修导读里列的已知问题。
- 不提交、不推送，除非用户要求。

## 5. 和用户配合

- 用户要命令时，先给能直接粘贴的命令，少解释。
- 讲机制时一次讲一步：先给通俗例子，再对到代码的 `文件:行`。公式里每个符号旁边写清含义。
- 构思阶段只给连贯的思路和开放问题，不列实验清单、评审清单、决策清单。

## 6. 去哪查细节

| 想知道 | 看 |
|---|---|
| 全貌、依赖方向、设计规则落在代码哪里、跨模块流程、已知问题 | `docs/emerge-code-walkthrough/README.md` |
| 某一层的细节 | `docs/emerge-code-walkthrough/parts/01`～`07`（建议顺序 03 → 05 → 06 → 07；01、02、04 按需查） |
| 机器人层的文件格式、`RobotClient`、驱动接口 | `docs/robot-interface.md` |
| 构思稿 | `docs/emerge2-idea.html` |
| 共享工具库的规矩 | `emerge/tools_library/__init__.py` 的模块 docstring |
| 全局 memory 和单任务 memory | `emerge/agent/memory.py` 的模块 docstring，`references/architecture.md` 的 Memory 一节 |
| 主 Agent 的提示词 | `emerge/agent/prompts/` |
| emerge 自带节点（robot_agent、grasp_preview、action_review、verify）的组成和规矩 | `emerge/nodes/robot_agent/`、`emerge/nodes/grasp_preview/`、`emerge/nodes/action_review/`、`emerge/nodes/verify/` 各模块的 docstring，提示词在各自的 `prompts/` |
| 模型服务的协议、启停、每个服务的输入输出格式 | `model_services/` 各模块的 docstring，`references/architecture.md` 的模型服务一节 |

导读里的行号是按 2026-11-21 的代码写的，代码改动后会偏移，以当前代码为准。
