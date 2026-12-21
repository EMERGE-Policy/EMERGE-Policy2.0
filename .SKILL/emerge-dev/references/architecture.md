# 运行时、工具和机器人层的定法

改 runtime、agent、工具或机器人层之前读这份。这里只写不变的规则；要看实现细节，查 `docs/emerge-code-walkthrough/`。

## 运行时

- **一个对话一个文件夹** `<工作区>/sessions/<session_id>/`：
  - `.emerge/state.db`：对话的库。
  - `trace.jsonl`：事件记录。
  - `global_memory/`：全局 memory 里的图，按内容复制进来，Agent 发请求时读的是这里的副本。
  - `task_memory/`：主 Agent 的单任务 memory（`memory.json` 和它留的图）。
  - `code/<节点名>/v<版本>.py`：生成的节点代码。
  - `runs/<run_id>/`：每次运行的 `graph.json`、trace 和节点产物；`nodes/<节点>/<实例>/` 下有这个实例的 `node.log`（它的日志）、`process.log`（它的进程绕过日志、直接写到 stdout/stderr 的东西），节点里有 Agent 时还有它的 `task_memory/`。
  - `robot/`：机器人文件。
  - `images/<tick>/`：agent 用 `image_process` 做出的图片，按源图片的拍号分开；再次加工沿用拍号，多拍拼图归最新来源拍，来源都没有拍号的放 `images/unassigned/`。文件名包含调用节点名、时间和随机串，从不覆盖。

  工作区顶层只放所有对话共用的东西：设置 `config.json`、`AGENTS.md`、`USER.md`，和全局 memory `memory/MEMORY.md`。
- **节点之间不直接通信。** 节点之间只有消息这一种通信，每条都发给一个节点（主 Agent 发的，或连着它的节点发的），先过 supervisor 的 `deliver` 检查，再由主进程的 bus 盖章：对方在跑就送进它的进程，还没启动就排队进库，它一启动先收到。全图只有一条时间线，只由 bus 盖章。
- **连接是两个节点互发消息的许可，也是唯一管"谁能看到什么"的边。** 图文件里的 `connected` 写在一头，两头都能发。没连着的、已经结束的发不过去，当场报错；还没启动的照收，消息排队等它，这就是跨阶段交接：干活的节点结束前把攒下的情况直接交给连着的接手节点，不经主 Agent 转述。写在已结束节点上的连接不能再改；没结束的节点可以连到已结束的节点（写在没结束的那头），从对方的结局和原因里知道它怎么结束的。节点知道连着谁、对方干什么、没启动/在跑/已结束、结束的结局和原因（`ctx.peers()`），supervisor 在启动时、图变了、对方启动或结束时推给它。节点类型声明了 `Request` 的，只收连着的节点的请求，送达前按它校验，主 Agent 不给它发消息。没有端口、没有数据边：12-01 删掉了。
- **改图只有一个入口。** 主 Agent 编辑 `runs/<run_id>/graph.json`，再调 `commit_graph`。patch 接口只留给程序调用，节点的 ctx 没有改图接口。
- **每个节点实例最多启动一次**，没有自动重启。要重做，由主 Agent 替换成新实例或新加节点。新实例的 id 是 `<id>@v<图版本>`，从头跑；旧实例发来的消息一律丢弃，只有它进程自己的过程事件（日志记录、agent 的每一步）照转，写进它自己的 `node.log`。
- **启动边只认节点自己返回、并且已经声明过的结局。** 发过停止的记 `stopped`；返回已声明 `Outcome` 的记 `finished`；其余记 `failed`。只有 `finished` 带结局。启动边不能成环，连接可以成环。
- **改图只碰 diff 里出现的节点。** 运行中、没被点名的节点保留进程和实例。
- **运行不会自己结束。** 全部节点结束后发 `graph_idle` 叫醒主 Agent；要结束运行，只能 `end_run` 或者停止整个运行。
- **主 Agent 只为要它拿主意的事醒来。** 叫醒它的只有：用户消息、控制命令、`graph_idle`，以及图里还有别的节点在跑（starting、running、paused）时某个节点的结束。没有别的节点在跑时的结束（紧接着就是图空闲，或者图按启动边往下走）、skipped、节点汇报（每条原文、不合并）都只进收件箱，等下次醒来一起读；其余状态变化不通知，看运行摘要；节点提问在旁路回答。哪些叫醒只在 `emerge/runtime/feedback.py` 定（`Feedback.wakes`），收件箱照着办。
- **每个节点实例一份日志 `node.log`，TUI 的节点视图和它内容一样。** 事件做成条目只在 `emerge/runtime/transcript.py` 一处：主进程的 `NodeLog` 按事件把条目追加进 `node.log`，TUI 用同一套条目。
  - 内容：节点 agent 的思考、回复、工具调用和结果、压缩；节点收到的（任务、连着谁的说明、主 Agent 和连着的节点发来的消息、主 Agent 的回答）和发出的（提问、汇报、发给连着的节点的消息）；节点进程的 logging、print、warnings、traceback；状态变化。
  - 节点进程的日志记录不写文件，都变成 `node.log` 事件经 bus 过来；WARNING 以上由 `EventLog` 再记进主进程日志。
  - 模型回复整段在 `agent.message` 里（正文和思考）。`model.token` 只给实时显示，trace 和 `node.log` 都不记。
- **关闭会话后再打开，接着跑。** 关闭时不写任何状态。打开时：
  - 已结束的节点保留。
  - 正在跑的换成新实例重跑。
  - `pending` 的照常等。
  - 没回答的提问作废。
- **用户发新消息或控制命令，意图计数加一。** 旧轮次里决定、但还没执行的工具调用由 `StaleCallGuard` 拦下。暂停和停止不经过模型。
- **请求前缀要稳定。** 每次请求的开头是固定开头（preamble）：system 文本，后面跟全局 memory 那条消息（`emerge/agent/context.py` 的 `ContextBuilder`）。主 Agent 把固定开头存在库里，重开对话原样用；工具列表在 `attach` 时固定；运行信息作为 user 消息追加，不改固定开头。只有压缩写摘要时会重建固定开头。Anthropic 的缓存断点打在固定开头末尾，同一种 Agent 在不同对话、不同实例之间共用这段缓存。每个 Agent 的请求带自己的缓存键（`PromptCacheKey`，`emerge/agent/middleware.py`）：主 Agent 是会话 id，节点里的 agent 是会话 id 加实例（`NodeAgentDeps.cache_key`）。同种 Agent 开头一样，不带键时 OpenAI 一类按开头分派的服务会把它们挤到一处，命中率掉到一半左右。
- **上下文压缩所有 Agent 统一一套，两层。** 主 Agent 和节点里的 agent 都挂 `CompactionMiddleware`（`emerge/agent/middleware.py`；压缩本身是 `emerge/agent/context.py` 的 `Compactor`），设置只有 `agent.compaction`（`at_tokens`、`min_freed_tokens`、`keep_steps`）。请求超过 `at_tokens` 时，改写最近 `keep_steps` 步之前的历史：先清旧观测（工具结果只剩一行说明，图换成路径），省不到 `min_freed_tokens` 再写摘要（当前请求末尾加 `prompts/compact.md`、关掉工具，开头那条消息和单任务 memory 原样留下）。固定开头和工具列表从不改。
  - 旧结果里还要留什么，写在工具自己的定义上：`@tool(old_result=...)`（现在是 `send_action`、`locate_pixels`）。压缩里不按工具名写特例。
- **主 Agent 的身份**是 `MAIN_AGENT_ID = "main_agent"`（`emerge/graph/node.py`）。节点不能用这个 id，校验错误码是 `RESERVED_ID`。

## 工具

- **工具说明只写在工具定义里。**
  - 整个 docstring 去掉 `Args:` 段，就是发给模型的 description。
  - `Args:` 里每一项是参数说明；嵌套模型的字段用 `Field(description=...)`。
  - 缺说明或缺参数说明的工具，`emerge/agent/tool.py` 在定义时就拒绝。
- **系统提示**（`emerge/agent/prompts/`）只写角色、通用原则、领域概念和策略，不写某个工具怎么用。某个工具的使用规则写进它自己的 docstring。主 Agent 需要的新信息，优先做成自带说明的工具，不在提示词里解释文件格式。
- **工具放哪，看签名里的 `TurnContext[X]`。**
  - `TurnContext[LibraryDeps]`：共享工具，放 `emerge/tools_library/`。`LibraryDeps` 只有 `session_dir`、`run_id`、`node_id` 三样。说明和报错里不提某个 agent 私有的工具。单任务 memory 的工具也在这里（`tools_library/memory.py`），但它们作用在各 agent 自己的 memory 上，所以不是模块级函数，而是 agent 启动时用 `make_task_memory_tools(它的 TaskMemory)` 生成，和 `make_use_skill_tool` 一个做法。
  - `TurnContext[MainAgentDeps]`：主 Agent 私有，放 `emerge/agent/tools/`。
  - `TurnContext[NodeAgentDeps]`：节点里 agent 的私有工具，跟着它的节点放：robot_agent 的在 `emerge/nodes/robot_agent/tools/`，verify 的 `verdict` 在 `emerge/nodes/verify/node.py`。`NodeAgentDeps` 在 `emerge/nodes/deps.py`，各节点共用。以后别的节点 Agent 也一样。
  - 每个 agent 自己挑要哪些 library 工具。不要问"某个 agent 要不要去掉某个 library 工具"这类问题。
- **检索、图像、计算工具**（`files.py` 的 `glob`、`grep`，`images.py` 的 `image_process`，`compute.py` 的 `compute`）：前三个的路径规则同 `read_file`（不出对话文件夹、不碰 `.emerge/`、符号链接不能逃出）；`compute` 不取上下文，每次调用从头算，只用调用者给的数。
- **机器人工具**（`emerge/tools_library/robot.py`）：
  - 就是 `RobotClient` 的方法，外加一个 `body` 参数，body 由 Agent 每次自己填。`send_action` 多做一件事：发完在工具里等动作结束（异步，节点一停就取消），连同本体同一拍的状态和观测（图片交给模型）一起交回，像 computer-use 的动作带回截图。`RobotClient` 本身从不等待。
  - Agent 不和拍号打交道：参数里没有 step、tick、ticks，读状态和观测只读最新一份、结果里不带 tick；`locate_pixels` 收图像路径，按图找回同一拍的深度和相机参数。
  - 交给模型的观测（`read_observation`、`send_action` 带回的）只有每个相机的 `image`、`depth` 路径和 `extra`，加上图片，不带相机内外参：内外参每次观测都跟着进历史、之后每次请求重发，模型却很少用。observation.json 照旧存完整的内外参。要矩阵时用 `read_camera_geometry(body, image)`，按图交回拍它那一拍的相机名、内参、外参，不带图。按图找回同一拍的相机、校验图属于这个本体只在 `RobotClient.read_camera` 一处，`locate_pixels` 和 `read_camera_geometry` 都用它。
  - 工具层不记任何状态。"一个 Agent 绑定一台本体"不是强约束，只取决于它调工具时 body 填了什么。
  - 没有单独的等待工具，agent 也不靠反复调 `read_action` 等：一次 `send_action` 就是发动作加看结果。调用者还占着没有动作的臂时（任一本体），底层在等它，`send_action` 立即返回、说动作还没开始。`read_action` 留给别人发的动作和这样没开始的动作。
  - 动手（`hold`、`release`、`send_action`）时的 run 和身份，取调用者 deps 里的 `run_id`、`node_id`，不由模型填。
  - 主 Agent 保留动作工具。
- **作用于真实世界的工具用 `needs_approval` 声明**（现在是 `send_action`、`commit_graph`）。`Approval` 中间件在 `ask` 模式下先问用户，没有界面可问时拒绝；`full` 模式不问。节点 Agent 不装 `Approval`：节点能动环境，在 `commit_graph` 的审批里就批过了。
- **skill 是内置的**：跟着 agent 的代码放在它旁边的 `skills/` 里（robot_agent 的在 `emerge/nodes/robot_agent/skills/`），进版本管理、随包发布；工作区里没有 skill。渐进披露：`use_skill` 的说明里只列名字和描述，用到再加载正文。`use_skill` 只有一份实现，`emerge/agent/skills.py` 的 `make_use_skill_tool`，各 agent 启动时按自己的文件夹做一个。主 Agent 现在没有 skill，也就没有 `use_skill`。

## 节点 Agent（robot_agent）

- **一个实例一个任务。** 本体写在 `params.body`，任务是主 Agent 写在 `params.task` 里的提示词；一个实例操作一个本体，多个本体就放多个实例。第一条消息除了任务，还带上全部本体的说明（`list_bodies`）和这个本体开工时的状态、画面（`read_state`、`read_observation`），由节点直接调库工具生成，不占模型调用。
- **结局由模型自己报。** 它调 `finish(outcome, reason)` 记下结局，提示词和 `finish` 的返回让它随后收尾；对不对交给图里后面的校验节点。没调 `finish` 就收尾，记为 failed。
- **和主 Agent 双向通信。** 它能 `ask_main_agent`（等回答）、`report_to_main_agent`（不等，也不叫醒主 Agent）；主 Agent 用 `send_to_node` 发来的消息，在工具结果回齐后的边界上进它的对话。
- **停止要快。** 一停就取消正在进行的模型调用或工具调用，不等下一个边界：模型思考可能超过停止时限，进程被强杀就放不了臂。不管怎么结束，teardown 都放掉它占着的臂。
- **Memory 和主 Agent 一样。** 固定开头是 `prompts/system.md` 加全局 memory；单任务 memory 在实例文件夹的 `task_memory/`，实例从头跑，它也从空开始。压缩也和主 Agent 一样（见"运行时"里的上下文压缩），整个任务是一轮也照样压缩：按步切，不按轮切。
- **事件经 `ctx.emitter` 走 bus。** TUI 主对话只显示主 Agent 自己的事件和节点的开始、结束；`/view <节点>` 看节点的转录，和主对话一样详细，内容同它的 `node.log`。
- **连着的节点替它干活，或在它之后接手。** 主 Agent 把加工节点、接手节点和它连上，它用通用工具 `send_to_node(node, request, text)` 发请求或交接，工具立刻返回；要等对方的消息时用 `wait_for_message(seconds)`：有消息来、或连着的节点开始或结束就返回，最多等 `seconds` 秒，不占模型调用；等的期间先松开它占着、但没有动作的臂，免得仿真停下来等它、对方的动作跑不起来，等完再占回来（底下是 `NodeContext.wait_for_message`）。连着谁、各干什么、启动了没有、请求填什么、已结束的以什么结局结束和原因，由边界上的一条 `[Connected to you]` 说明告诉它，有变化再来一条，这条也进 `node.log`。回来的消息和主 Agent 的消息在同一个信箱（`take_messages`），在上一轮工具结果回齐后的边界上按到达顺序追加进对话，标题 `[From <节点>]`，ref 目录里的图一并附上。以后别的加工节点接进来，只写节点类型和它的 `Request`，robot_agent 不用改。

## 抓取预览节点（grasp_preview）

- **普通代码节点，只在被问时干活。** 不调大模型；收到一个请求（`Request`：body、arm、image、target；image 只收这条臂腕部相机的图，按 body.json 相机描述里的 "on the wrist of <臂>" 认）就给发请求的节点回一条消息，按顺序一个个答；连着它的节点都结束了，就以 `done` 结束。
- **找目标、提候选、按真夹爪筛。** SAM3 按词分割目标，轮廓在深度跳变处切开、只留最大的一块；同一拍深度的点云交给 GraspNet，抓取点离目标的点 1.5 cm 以内才算抓在目标上；按 body.json 的夹爪网格（全开）查每个候选，GraspNet 估的宽度（服务已去掉它解码时加的 20%）超过两指张开间距的、连同从预抓取位姿直着进来的一路撞到深度里看得到的东西的、合上抓不到目标的都去掉；碰撞按零件真实形状查（y-z 平面 2 mm 一格，每格沿 x 的范围），不用包围盒，近似的只留最好的一个，最多 3 个。本体自己的夹爪按那一拍的状态画出来、从深度里扣掉，不算障碍。
- **回复。** 文字给编号、末端在本体系的抓取位姿和预抓取位姿（move_ee 直接能用）、分数；图（这一拍的原图，每个候选一格：目标品红勾边、夹爪蓝色虚影）写进 ref 目录 `previews/<请求的 seq>/preview.png`，写好不再改。图不是这条臂的腕部相机拍的、臂不对、服务没起、找不到目标、没有候选留下，也照样回一条说明原因，操作节点不会空等。
- **用图片路径说是哪一拍。** 请求和回复都写快照图的路径，agent 不和拍号打交道。

## 动作前后对比节点（action_comparison）

- **只读、自动、不调模型。** 与同一本体的 `robot_agent` 连上就工作，不收请求，不占臂；收到的文本会被取走丢弃，不回复。它读当前 run 中的完成动作记录，只保留相连节点发出的那些；完成记录带 `execution_id`、`execution_size`（该本体 history 里的批次条数），节点等这一批收齐再按 `(发起节点, before_tick, after_tick)` 合并一次执行里的多臂记录，把文字、结构化 `data` 和 `comparisons/<动作 id>/comparison.png` 的 ref 发回发起节点。所有相连节点结束后以 `done` 退出。
- **动作历史给出身份与拍号。** `RobotClient.send_action` 把调用者写进 `Action.node`。仿真在结束时给实际完成一次执行的动作记录写 `before_tick`、`after_tick`，与快照一起落盘；被中断的多拍执行在下一执行前补发当前状态快照。被替换、被停止等没有成对快照的记录没有这两个值，节点不比较。`RobotClient.read_history(after)` 只读换行结尾的完整行并返回下一偏移。每个实例从历史开头读当前 run，因此替换实例可能重复报告该 run 的早先动作。
- **精确的状态测量与粗场景估计分开。** 位移、最短转角、目标残差只从状态和动作参数算：`move_ee` 的 `pose`；`ego_*` 从动作前实测位姿按驱动方向推出目标；`move_joints` 的 `joints`；`go_home` 的零关节；夹爪开度看前后状态。合爪提示只看命令是否合到 `empty_gripper_max` 以下及读数是高于还是低于它，读数只是接触线索，不能断言抓稳。场景仅在固定相机（内外参没变）上比 RGB 和深度，有深度时在消失的旧表面上用前向光流估位移；腕部相机随臂动时不比较，没有深度时只报颜色变化，不宣称某物体移动。

## 模型服务（model_services/）

- **一个模型一个进程一个端口。** 服务只收数组、回数组（相机坐标系），不知道本体、拍号和节点；把节点手里的东西变成请求、把回复变成位姿是节点的事。每个服务模块（`<名>_server.py`）用 `DESCRIPTOR` 说明自己是谁、收发什么格式，模块顶层不导入 torch，客户端导入它只拿描述。
- **协议照 1.0。** 同一个端口上 `GET /healthz` 交出描述（starting、ready、failed、draining）；websocket 第一条消息是同样的描述，客户端核对服务名和格式、确认 ready 才发请求；消息是 msgpack，numpy 数组保留 dtype 和形状；出错回 `{"ok": false, "error": {"code", "message"}}`。服务先绑端口再加载模型，加载、推理、关闭都在同一个线程上依次做。
- **`config.json` 是唯一来源。** 有哪些服务、各自的端口、卡（`gpu`，写 UUID）和权重路径只写在这里；启动器、客户端都读它。
- **和 emerge 同一个环境。** TUI 打开时启动全部服务，退出时只关自己启动的；端口上已有同名服务就直接用。`python -m model_services` 是不开 TUI 时的同一套启停。

## 网页前端（web/）

- **和 TUI 并存，只用不改。** 网页和 TUI 一样是前端：用 `Application`、运行时的 `values` 流和转录（`runtime/transcript.py`）、`tui/state.py` 的 `ViewState`、机器人文件（`robot/base/protocol`）和 `ModelServices`。事件做成条目仍只在 `runtime/transcript.py`，网页发给浏览器的条目带着 `entry_heading`/`entry_body` 的原话。
- **一个对话一个 worker 进程，最多 10 个**（`web/hub.py` 的 `MAX_OPEN`）。worker（`web/worker.py`）照 TUI 的做法开对话、起仿真、跟当前 run、经 hub 问审批；和 hub 之间是 socket pair 上的 JSON 行（`web/protocol.py`）。worker 在自己的 session 里，服务器终端的 Ctrl+C 不会直接打到它和它的仿真、节点上，由 hub 按 TUI 退出的方式关。
- **hub 保存每个打开对话要显示的东西**：`ViewState`、最新的 `values`、图文件的未提交改动、等审批的调用、每个节点在干什么。打开时，`hello` 带着已存的对话，之前的节点事件由 hub 读 run 的 trace 补回，和 TUI 一样以 `since` 为界。已结束、运行时不再持有的 run，worker 从存储读图和节点状态（`picture`）。
- **每个标签页同时拿着所有打开的对话**（`web/feed.py`），像 1.0 每 0.5 秒推全部实例那样：切到别的对话不停、不重拉，切回来原样就在。各段只在对话的 `revision` 变了、JSON 也变了时才发；转录按条目键发增量，键在对话打开期间稳定（`EntryKeys`）；对话关了再开是新的 `epoch`，浏览器整份重来。正在看的那个对话的机器人画面发得勤些，节点转录只发正在看的那一个节点。
- **图按阶段和本体排**（`web/frontend/src/components/graph/stages.ts`）。阶段是主 Agent 的一次提交：节点的阶段取它实例名里的版本（`<id>@v<n>`），等的节点在更晚阶段时跟过去；阶段里的列只看本阶段的启动边。本体带取 `params.body`，不绑本体的在中间一行。指向更早阶段的启动边是"看到结果后画的"，不当等待画；连到更早阶段的连接只在选中节点时画。类型声明了 `Request` 的节点是挂件，不占位置，挂在它连着的节点上（关闭的对话用 hub 的 `_builtin_catalog` 认类型，对话里写的类型要打开后才认得）。这些都只读现有数据：hub 的 `NodeTracker` 从事件记下每次提交（版本、时间、提交前主 Agent 说的最后一句，开 run 前说的也算）、节点之间的每条消息（带 refs，挂件的预览图从这里找），和每个实例的起止；关闭的对话由同一个 tracker 从 trace 归约出来。
- **关闭的对话不起进程也能看**（`Hub.history`）：把它的各个 trace 按时间交错合并（每个文件内部保持到达顺序），交给新的 `ViewState` 归约，再配上当前 run 的图文件和机器人文件，只读。
- **同一个对话不在两个前端同时打开。** 网页打开前查有没有别的进程开着它的 `state.db`，有就拒绝；TUI 那边没有这个检查。
- **样式照 1.0 网页**（`EMERGE-MoE` 的 web 前端，源码在 `tmptest/EMERGE-Policy/web`）：主题变量和全局样式照抄 1.0（`web/frontend/src/styles/`），2.0 新加的图、节点、审批跟在后面，用同样的字号、颜色和形状；布局也是 1.0 的：实例式侧栏、标题栏加 "Scene controls"、左边视窗（2.0 里可在图、时间线和场景观测之间切换）右边对话、底部输入区。改界面时先对照 1.0。
- 前端在 `web/frontend/`（React + React Flow），`npm run build` 生成 `dist/` 由服务器直接发；验收脚本在 `/data/yuqingchi/tmp/emerge-web/`（`check_web.py`：假模型 + 测试节点类型的端到端；`shots/`：无头 Chrome 截图）。

## Memory

两种，代码在 `emerge/agent/memory.py`（通用模块，主 Agent 和节点 Agent 用同一套）：

| | 全局 memory | 单任务 memory |
|---|---|---|
| 是什么 | 用户预制的操作经验，文字加图（`![说明](图.png)`，路径相对 `memory/`） | Agent 过程中自己总结的经验（`experience`）和对任务的记忆（`task`） |
| 在哪 | 工作区 `memory/MEMORY.md`，所有对话、所有 Agent 共用一份 | 每个 Agent 自己的文件夹下的 `task_memory/memory.json`：主 Agent 在对话文件夹，节点 Agent 在实例文件夹 |
| 谁写 | 只有用户；Agent 只读 | 只有它的 Agent，用 `add_memory` / `edit_memory` / `delete_memory` |
| 进上下文 | Agent 启动时读一次，做成紧跟 system 的一条 user 消息，和 system 一起是固定开头；不进历史，压缩不碰它；图按内容复制进对话的 `global_memory/` | 不放在开头。每次增删改的工具结果都是整份最新内容，追加在对话末尾；写摘要时整份原样接在摘要后面（带图），清旧观测时这些旧结果和别的工具结果一样只剩说明 |

两条规矩：

- **不破坏缓存。** 全局 memory 在固定开头里，一字不变；单任务 memory 只往末尾追加，写摘要时才挪到摘要后面，而写摘要本来就要改写那一段。不要把会变的东西放进固定开头。
- **memory 里的图不删。** 单任务 memory 删条目时图片文件留着：历史里的工具结果可能还引用它，删了之后请求就读不到图。

## 机器人层

- **一个对话一个底层进程，底层只有一个时钟。** 循环是"发观测 → 节点决策 → 一起执行 → 全部做完再发观测"。状态和观测在同一拍写出，都带拍号。动作只说要做什么，走几拍由驱动按幅度算（每拍指令变化有上限，在 `config.json` 的 `driver` 里）；同一次执行里先走完的动作等最后一个走完、观测发出后才一起写结束，所以看到动作结束时，最新观测就是之后的世界。
- **每个本体一个文件夹** `robot/<本体>/`，里面有：
  - `body.json`
  - `action.json`
  - `state.json`
  - `observation.json`
  - `history.jsonl`
  - `obs/<拍号>/`

  位姿用本体自己的坐标系。
- **本体只在一处描述。** 底层启动时，按 manifest 和驱动对每条臂、每个相机、每种动作的说明，合成 `body.json`。节点和主 Agent 了解本体都只读它。每条臂夹爪的形状（驱动的可选 `gripper(arm)`：一块块网格、在末端坐标系里的位姿、开合时怎么移动）也在里面，网格拷进本体文件夹的 `gripper/<臂>/`；这一项给程序用，`list_bodies` 交给模型时去掉。
- **写入顺序**：一次执行的最后一个动作走完时，先写快照，再写这次执行所有动作的结束状态，所以看到动作结束时快照已经在了。先走完的动作在此之前一直是 running，它的臂原地不动。
- **status.json 只给人看。** `robot/status.json` 是最新拍号和这一拍的任务回合（得分、成功、是否结束及原因、步数和步数上限），取自驱动的只读查询，跟着快照最后写。底层、节点、主 Agent 都不据它做决定，也不进提示词和观测；底层什么时候退出只看驱动的 `is_finished()`。
- **分工**：
  - 节点决定什么时候占臂、放臂、发动作。
  - TUI 负责启停底层和重置。重置就是停掉底层、删掉 `robot/scene`、再启动。
  - 驱动负责启动环境、说明本体、拍观测、推进一拍、存取场景。
- **相机看到的点和末端位姿在同一个本体系里。** 相机外参用 OpenCV 光学系（x 向图像右、y 向图像下、z 沿视线），深度是到像平面的距离；末端位姿是夹爪的抓取中心，读到的和动作里给的是同一个点。所以 `locate_pixels` 给出的点，直接就是夹爪要去的位置。
- **不提供任何真值。** 深度和图像一样是相机的读数，不是真值。
- **录像是底层自己的事。** `config.json` 打开 `record` 时，底层每走一拍向驱动要一次图（`get_images()` 要交出按此刻渲染的图），每个相机一个 mp4 存在 `robot/recorder/`。帧不取自快照，因为快照只在执行结束时发。节点、主 Agent、TUI 都不读录像。

## 已知问题

`docs/emerge-code-walkthrough/README.md` 第 3 节列了核实过的疑点：A1～A7 影响功能，B、C、D 是边角问题。动到相关代码时顺带看一眼，没被要求就不要去修。

## 提示词

- **主 Agent 的提示词旨在教它组织图**：`system.md` 是角色、和用户怎么配合、时间怎么过；`graph.md` 是图里有什么、怎么画一个阶段、怎么根据情况一段段改图。主 Agent 可以看本体和观测来做计划，操作交给节点，用户明确要求时才亲自动手。
- **节点 Agent 的提示词和 skill 只写事实，不教步骤。** 写尺寸、误差、动作的代价、实测的结果（"离目标一两厘米松手会平着落上去"、"往容器里看要把手腕斜过去，和运一趟一样费时"），不写"先抬一点再看"、"小步走"这类做法：教了步骤，节点就照着一步步磨，动作拖沓、步数翻倍。主 Agent 给节点写任务也一样，写做什么、做到什么算完，不写怎么做，写进任务的做法会顶替节点自己的 skill。
- **示例只用真实存在的东西。** 工具说明和提示词里的例子（比如 `commit_graph` 的示例图）只用注册了的节点类型（`robot_agent`、`grasp_preview`、`action_comparison`、`verify`）和它们真有的参数，不编造类型和参数。
- **改提示词先出中文稿**，用户同意后再译成英文写进去。
