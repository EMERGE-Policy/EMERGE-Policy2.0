# 主 Agent（阶段 8）

> "位置"列：不带目录的文件名指 `emerge/agent/` 下的文件，`tools/x.py` 指 `emerge/agent/tools/x.py`，`tools_library/x.py` 指 `emerge/tools_library/x.py`，其他写全路径。"实验"指仓库里 `docs/emerge-code-walkthrough/scratch/agent/` 下的脚本（脚本模型，无真实 API 调用）；2026-11-04 改成一个对话一个文件夹后，会话、记忆、文件路径的新行为由 `/data/yuqingchi/tmp/emerge-sessions/check_sessions.py` 验证（同样是脚本模型）。

## 概览

| 文件 | 职责 |
|---|---|
| `agent.py` | `MainAgent`：会话期间常驻的编排者。装配阶段 3 的 `AgentLoop`，睡在 inbox 上，被唤醒后跑一轮；含 boundary hook（`_at_boundary`）、`StaleCallGuard`、`PromptCacheKey`、权限模式的入口（装配 `Approval`、`set_permission_mode`、`approver`）、节点提问分叉、system 与运行信息、事件 |
| `inbox.py` | 待处理项：三种类别、哪些叫醒主 Agent、优先级、合并成消息、意图计数 |
| `control.py` | 控制通道：`TurnControl` 中断当前轮；`Controller` 把 pause/resume/stop 直接交给 Runtime |
| `permissions.py` | 权限模式 `ask` / `full`：`Approval` 中间件在 `ask` 模式下让需要批准的调用（`needs_approval`）先等用户回答；`Approver` 是界面问用户的回调 |
| `session.py` | 会话：逐条写库、pending 用户消息、system 快照、关闭与打开；按文件夹列出、删除对话 |
| `memory.py` | 这个对话的 `MEMORY.md`：写入、切条目、索引刷新、搜索 |
| `tools/`、`prompts/`、`__init__.py` | 主 Agent 自己的工具与 `MainAgentDeps`（机器人工具、`read_file`、`glob`、`grep`、`image_process`、`compute` 取自共享工具库 `emerge/tools_library/`）；system 文本的前几段；`__init__` 用 PEP 562 `__getattr__` 延迟导入主 Agent 的名字，阶段 3 模块不会拖入 runtime/storage |

## MainAgent：`agent.py`

`MainAgent` 建在一个对话的存储、Runtime 和注册表上：应用每打开一个对话，就在它的文件夹上新建这一整套，关闭对话时一起拆掉（emerge/application.py:199-248）。它读写的文件、记忆、运行都在对话文件夹 `storage.session_dir` 里，只有设置（AGENTS.md、USER.md、skills/）来自工作区。`Session.create/open` 调 `attach()` 再 `start()`，`Session.close()` 调 `detach()`。用户侧入口是 `submit`、`control`、`set_permission_mode`，以及界面给的 `approver`；Runtime 侧入口是 `on_feedback`（应用装配时 `RuntimeService.open(..., on_feedback=lambda item: agent and agent.on_feedback(item))`，emerge/application.py:208-214）。

### 对外接口

| 方法 / 属性 | 作用 | 前置条件 | 报错与边界 |
|---|---|---|---|
| `MainAgent(config, storage, runtime, registry=None, *, client=None, provider=None, callbacks=None, stream=True, extra_tools=(), approver=None)` | 构造。`session_dir` 取 `storage.session_dir`；`registry` 缺省取 `runtime.registry`；事件缺省发到 `runtime.callbacks`（那里已挂唯一的 tracer）；`client` 缺省 `create_client(config, callbacks=self.events, image_root=对话文件夹, provider=provider)`，`provider` 给了就代替配置里的模型提供方（嵌入和测试用）；`extra_tools` 排在内置工具之后；`approver` 是界面问用户批准的回调，可以之后再赋给 `agent.approver`（应用的 `set_approver` 就这样做）（agent.py:209-255） | — | 只建对象；`tools`、`loop`、`history`、`memory`、`builder`、`deps`、`approval` 等在 `attach` 后才存在 |
| `submit(text, images=())` | 用户消息：先写 `pending_inputs`，再进 inbox（意图 +1） | 已挂会话 | 无会话：`RuntimeControlError("the main agent serves no session; open or create one first")`。不看 `status`：closing 期间提交的消息只留在 `pending_inputs`，下次打开时处理 |
| `control(action, node_id=None) -> ControlResult` | 控制命令，立即执行、不经模型；执行后发 `agent.control` | 已挂会话 | 无会话抛 `RuntimeControlError`；Runtime 的 `RuntimeControlError` 变成 `done=False`，其他异常原样抛出；未知 action 落到 stop 分支（疑点 1） |
| `permission_mode` | 有会话时是这个对话的 `approval.mode`，否则是 `config.agent.permission_mode`（缺省 `ask`） | | |
| `set_permission_mode(mode)` | 切换这个对话的权限模式，变了就记进会话（`session.set_permissions`）并发 `agent.permissions`；已在等用户的调用继续等 | 已挂会话 | 无会话抛 `RuntimeControlError`；不是 `ask`/`full`：`ValueError("the permission mode is one of ['ask', 'full'], not ...")`（permissions.py:84-89） |
| `note_control(text, *, run_id)` | inbox 放一条 control 记录，意图 +1，排队写 `intent_count` | — | 由 `Controller` 调用；无会话时只进 inbox |
| `on_feedback(item)` | Runtime 反馈：`kind="ask"` 开分叉，其余作 notice 进 inbox，`item.wakes` 为真才叫醒 | 有会话且 `status` 不是 `detached`/`closing` | 否则静默丢弃（agent.py 的 `on_feedback`） |
| `wait_until_idle(timeout=None)` | 每 50 ms 轮询，直到 `sleeping`、inbox 里没有会叫醒它的项（`inbox.waking` 为假）、没有分叉在跑 | — | 超时抛 `TimeoutError`；`detached` 时永不满足；inbox 里等着的不叫醒的通知不妨碍返回 |
| `fork_request(text) -> ModelRequest` | 构造分叉请求（公开以便检查） | 已 `attach` | — |
| `attach(session)` | 装配（见下表），`status` → `sleeping` | 没在服务别的会话 | 已在服务：`RuntimeControlError("the main agent already serves session <id>")`；中途抛错不回滚（疑点 7） |
| `start(*, reports=(), unfinished_turn=False, pending=())` | 放回 pending 消息；决定接续旧轮次或保存"重开说明"；起 `_serve` 任务 | 已挂会话 | 重复调用不拦，会再起一个 `_serve` |
| `detach()` | 收尾并解除绑定 | — | 已是 `detached` 直接返回 |
| `status` | `detached` / `sleeping` / `working` / `closing`，见下表 | | |
| `current_run_id` | `session.current_run_id`，无会话为 None | | |

### 状态

| `status` | 何时进入 | 位置 |
|---|---|---|
| `detached` | 构造后；`detach()` 结束 | agent.py:247,443 |
| `sleeping` | `attach()` 结束；每轮结束且不在 closing | agent.py:396,487-488 |
| `working` | `start(unfinished_turn=True)` 当场（不等任务开跑，免得 `wait_until_idle` 在那一轮开始前返回，决策记录［阶段 8］计划之外加的）；每轮开始 | agent.py:414,469 |
| `closing` | `detach()` 开始；此后 `on_feedback` 丢弃、`_serve` 不开新轮、hook 不合并 | agent.py:424 |

### 装配（`attach`）

| 组件 | 内容 | 位置 |
|---|---|---|
| 绑定 | `self.session = session`，`session.agent = self`（在其余步骤之前） | agent.py:325-326 |
| inbox | `Inbox(record.intent_count)`：意图计数从库恢复 | agent.py:327 |
| 用量 | 取 `record.usage` 接着累加 | agent.py:328 |
| 记忆 | `MemoryStore(storage, 对话文件夹)`，`refresh` 一次 | agent.py:329-330 |
| system | `ContextBuilder(5 个片段, runtime_info=self._runtime_info, system=record.system)`：有快照就原样用 | agent.py:332-334 |
| 工具 | `self.deps = MainAgentDeps(session_dir=对话文件夹, runtime, registry, session, memory)`；`Toolset`：catalog（`list_node_types`、`describe_node_type`）→ tools_library 的 robot → tools_library 的 files（`read_file`、`glob`、`grep`）→ tools_library 的 images（`image_process`）→ tools_library 的 compute（`compute`）→ files（`edit_file`、`write_file`）→ graph → execution → memory → `extra_tools`，顺序即发给模型的顺序；重名抛 `ToolError("duplicate tool name: <name>")` | agent.py:336-358 |
| 请求构造 | `RequestBuilder(context, history, tools.specs())`：工具定义从此固定 | agent.py:360 |
| middleware | 新的 `TurnControl`、`StaleCallGuard`、`Approval`（模式与"本对话一直允许"的工具取自 `session.permissions`，没存过就用 `config.agent.permission_mode`，缺省 `ask`；`approver` 每次调用时读 `self.approver`）、`PromptCacheKey`、`CompactionMiddleware`：`Compactor(self.client, context, tools, config.agent.compaction, task_memory=对话的 TaskMemory)`，`callbacks=self.events`（设置缺省 `at_tokens` 60000、`min_freed_tokens` 20000、`keep_steps` 6；写摘要的请求经 `client.for_side("compaction")`，事件带 `side`） | agent.py:333-355；emerge/config.py:111-122 |
| 循环 | `AgentLoop(client, tools, builder, history, chain, TurnLimits.from_config(config.agent.limits), callbacks=events, stream)`；预算缺省全为 None（不限） | agent.py:382-391；emerge/config.py:105-108 |
| 会话钩子 | `session.preamble_source = context.get_preamble`（压缩改写后写库时取固定开头用）；History 的监听者设为 session | agent.py:360-361 |
| 快照 | `record.system is None`（新会话）→ 生成 system 并排队 `set_system_snapshot`（`session.save_system`） | agent.py:394-395 |

### middleware 链（外 → 内）

| 顺序 | middleware | 模型调用 | 工具调用 | 位置 |
|---|---|---|---|---|
| 1 | `TurnControl` | 标记 `phase="model"` | 标记 `phase="tool"`（包括在 `Approval` 里等用户的时间） | control.py:82-94 |
| 2 | `StaleCallGuard` | 调用前读 `ctx.intent_counter`，给回复里每个工具调用记下这个值 | 执行前比对；意图已变的调用直接返回拒绝、不进内层（因此不问用户，也没有 `tool.started/finished`） | agent.py:113-138 |
| 3 | `Approval` | — | `full` 模式、未知工具、已"一直允许"的工具直接放行；`ask` 模式下 `tool.approval(arguments, ctx)` 给出要用户批准的文字（`None` 即不需要批准，放行），然后问 `approver`；拒绝或没人可问时返回拒绝、不进内层 | permissions.py:91-113 |
| 4 | `PromptCacheKey` | `before_model` 设置 `request.cache_key`（会话 id） | — | middleware.py 的 `PromptCacheKey`；agent.py 的 `self.cache_key` |
| 5 | `CompactionMiddleware` | `before_model` 在请求超过 `at_tokens` 时压缩（先清旧观测，省不够再写摘要），压缩了就重建请求（`cache_key`、`extra` 等请求级设置保留）并发 `agent.compacted`；`after_model` 记这次的 input tokens；轮被取消时 `on_turn_end` 清掉记录 | — | middleware.py:124-170；context.py 的 `Compactor`（02「压缩」） |

权限模式（permissions.py:1-18,31-43,91-113）：一个对话一种模式，模式和"本对话一直允许"的工具记在会话记录的 `metadata["permissions"]` 里（`{"mode", "allowed"}`），重开后照旧（session.py:179-187）。需要批准的只有声明了 `needs_approval` 的工具：`send_action`（批准文字 `body <b>:` + 每条臂一行 `  <arm>: <action_type> <parameters JSON>`）和 `commit_graph`（见下文 commit）。

| 情况 | 处理 | 返回给模型 |
|---|---|---|
| `full` 模式 | 不问，直接执行 | 正常结果 |
| `ask` 模式，工具不需要批准，或这次调用的批准文字为 `None`（参数校验不过、`commit_graph` 的 dry run 等） | 不问，直接执行 | 正常结果 |
| `ask` 模式，工具已被"一直允许" | 不问，直接执行 | 正常结果 |
| 求批准文字时抛异常 | 不执行 | `not executed: could not tell what it would do (<类型>: <消息>)` |
| 没有 `approver`（无界面运行） | 不执行；发 `agent.approval`（`phase="unasked"`） | `not executed: in this conversation such a call waits for the user's approval, and nobody can be asked here: it runs without an interface.` |
| 用户选 `once` | 执行这一次；先后发 `agent.approval` 的 `asked`、`answered` | 正常结果 |
| 用户选 `always` | 执行，并把这个工具加进"一直允许"、记进会话、发 `agent.permissions` | 正常结果 |
| 用户选 `deny` | 不执行 | `not executed: the user declined it. Do not run it again unless they ask; when what to do instead is unclear, ask them.` |

拒绝结果都是 `{"tool": ..., "error": "not executed: ..."}`、`is_error=True`，没有 `tool.*` 事件。

### 一条用户消息的处理流程（主 Agent 在睡眠）

1. `submit`：`_require_session()`，构造 `Message.user(text, images)`（agent.py:269-270）。
2. `session.add_pending(message)`：直接 await 写 `pending_inputs`，拿到 seq（agent.py:271；session.py:160-162）。
3. `inbox.put_user(message, pending_seq=seq)`：意图 +1，置位 `_waking` 唤醒等待者（agent.py 的 `submit`；inbox.py 的 `put_user`、`_put`）。
4. `session.set_intent(...)`：排队写 `sessions.intent_count`（agent.py:273）。
5. `_serve` 从 `inbox.wait()` 醒来（有会叫醒它的项）；若已 closing 就退出；`take()` 取走全部，连同在等着的不叫醒的通知，按优先级排好（agent.py 的 `_serve`）。
6. `_admit`：每项发 `agent.inbox`；用户项调用 `session.hold_pending(message, seq)`；`to_messages` 转成消息（agent.py:505-512）。
7. 取出的消息全部交给 `_run_turn`，一起开新一轮（agent.py:454-457）。
8. `_run_turn`：`TurnContext.create(对话文件夹, deps=self.deps, intent_counter=当前意图, run_id=会话 id)`；建 task 跑 `loop.run_turn(messages, ctx, boundary_hook=self._at_boundary)`；`turns.begin(task)`；会话状态写 `turn_open`；`status=working`；发 `agent.turn`（started）（agent.py:459-470）。
9. 轮次 task：`history.start_turn(第一条)`，其余用 `append_messages_to_current_turn` 追加到同一轮 → 监听者为每条排队 `append_message`，用户消息紧跟 `remove_pending_input`；每条发一次 `agent.message`（loop.py:96-103；session.py:141-146,199-204）。
10. 每次调用模型前：`_at_boundary` 合并 inbox 新项并更新 `ctx.intent_counter` → `append_runtime_info`（变了才追加）→ `builder.build()` → 经 middleware 链调用模型（loop.py:167-176）。
11. 回复写入 History（即写库）；不含工具调用 → 本轮以 `stop` 结束（loop.py:181-188）。
12. 含工具调用 → 逐个：`_at_boundary`（此时不合并）→ 链（`TurnControl` 标记 tool → `StaleCallGuard` 可能拒绝 → `ask` 模式下 `Approval` 可能先等用户批准或拒绝 → `_tool_call` 发 `tool.started`、执行、发 `tool.finished`）→ 结果写入；全部做完回到第 10 步（loop.py:191-205）。
13. 轮次结束：`turns.end()`；按结束方式定 `finish`；用量累加并排队写库；非 `closed` 时会话状态写 `idle`；不在 closing 时 `status=sleeping`；发 `agent.turn`（finished）；`_turn_over.set()`（agent.py:471-490）。
14. `_serve` 回到 `inbox.wait()`。

运行通知走同一条路：`FeedbackHandler` → `on_feedback`（kind ≠ ask）→ `put_notice`（不计意图），`wakes` 为真时从第 5 步起相同。`wakes` 为假的通知（汇报、skipped、没有别的节点在跑时的结束）只放进 inbox、不开新一轮，等下一次被叫醒（用户消息、控制记录、叫醒的通知）或下一个边界，一起进对话。节点提问不进 inbox，见"节点提问的分叉回答"。

### 忙时到达的消息

| 情况 | 处理 | 位置 |
|---|---|---|
| 主 Agent 正在流式回复时用户发来新消息 | 照常写 pending、意图 +1、进 inbox。这条回复照常收完并写入；它的工具调用（记下的是请求时的意图）全部被拒；全部结果到齐后、下一次模型调用前合并进本轮 | agent.py:267-273,134-138,492-503 |
| 同上，但回复不含工具调用 | 本轮以 `stop` 结束；新消息留在 inbox，`_serve` 下一圈取出开新一轮 | loop.py:187-188；agent.py:450-457 |
| 主 Agent 正在执行工具时用户发来新消息 | 正在跑的工具做完（不中途拦）；同一回复里余下的调用被拒；下一次模型调用前合并。正在等用户批准的调用算已经开始，批准后照样执行 | agent.py:134-138,496-502 |
| 忙时连续到达多条通知 | 留在 inbox，到边界一起取出，合成一条消息 | inbox.py:113-125 |
| 忙时用户执行 pause / resume / stop | 命令立即执行；control 记录进 inbox、意图 +1；下一个边界合并，排在最前；之前决定的调用被拒 | control.py:112-125 |
| 忙时节点提问 | 不排队，立即开分叉，本轮不受影响 | agent.py:303-306 |
| 唤醒时取出多条 | 全部交给 `run_turn`，开轮时一起写进这一轮（第一条 `start_turn`，其余追加）；开轮后才到的项在第一个边界合并 | agent.py:454-457；loop.py:96-103 |
| 会话正在关闭 | 边界处不再合并任何项 | agent.py:496-498 |

### boundary hook（`_at_boundary`）

边界是一轮里每次调用模型前、每个工具执行前的位置，`AgentLoop` 在这些位置调用 hook（loop.py:167, 197）。

| 时机 / 状态 | hook 返回 | 效果 | 位置 |
|---|---|---|---|
| 已请求中断（任何边界，含两个工具之间） | `False` | 循环抛 `_Cancelled`，整轮丢弃 | agent.py:494-495；loop.py:237-239 |
| closing | `None` | 不合并；循环随后因 `_closing` 以 `closed` 结束 | agent.py:496-498；loop.py:168-169,198-201 |
| 最后一条回复的工具调用还没全部有结果（两个工具之间） | `None` | 不合并：工具调用与结果之间插入别的消息，Anthropic 会拒绝（决策记录［阶段 8］inbox） | agent.py:496-498,648-657 |
| 其余（每次模型调用前） | `None` | `take()` 的消息追加到当前轮末尾；`ctx.intent_counter = inbox.intent` | agent.py:499-503 |

### 轮次结束方式

| 结束方式 | 触发 | History 与库 | 会话状态 | `finish_reason` |
|---|---|---|---|---|
| 正常 | 回复不含工具调用 | 保留 | `idle` | `stop` |
| 预算 | 模型调用前 `max_iterations` / `max_input_tokens` / `max_output_tokens_total` 已达；或 `max_tool_calls` 用完（余下调用补 `"not executed: tool call budget exhausted"`） | 保留 | `idle` | 对应名称（`max_output_tokens_total` 对应 `max_output_tokens`） |
| 中断 | `control("interrupt")` | `drop_current_turn` 丢掉整轮，库里 `discard_turn`；接续的轮次连同关闭前的部分一起丢；本轮写过摘要且切点落在本轮时，切点之前的部分留在摘要里 | `idle` | `cancelled` |
| 关闭 | `detach()` → `loop.close_turn()` | 已完成的保留；正在出的回复不写；未执行的调用补 `"not executed: the session closed before this call ran. Call it again if it is still needed."`（`loop.NOT_EXECUTED_CLOSED`） | 保持 `turn_open` | `closed` |
| 异常 | 模型调用抛 `ModelError`（重试已用完）或其他未捕获异常 | 不回滚，已写的消息留下；模型不会被告知（疑点 6） | `idle` | `error`，`error="<类型>: <消息>"`，另 `logger.error` |

位置：agent.py:459-490；loop.py:136-209。

### system 文本

片段顺序（agent.py:570-583），非空片段以空行相连（context.py:70-76）：

1. `prompts/system.md`
2. `prompts/graph.md`
3. `Contents of AGENTS.md (workspace instructions from the user):` + 内容（文件不存在或为空 → 整段省略）
4. `Contents of USER.md (about the user):` + 内容（同上）
5. `prompts/memory.md`，接 `Contents of memory/MEMORY.md:`（这个对话的记忆，路径相对对话文件夹），空文件写 `(empty)`

工具怎么用不在 system 里：每个工具的定义（docstring 生成的 description 和参数说明）自己讲清楚（tool.py:1-9；tools/__init__.py:17-20）。

| 时机 | system 来源 | 位置 |
|---|---|---|
| 新会话 | 首次 `get_system_prompt()` 按片段生成，排队写快照 | agent.py:394-395 |
| 打开会话 | `record.system` 原样使用，不读工作区文件；原因：关闭期间文件可能改过，重建会让 Anthropic thinking 签名对不上（决策记录［存储：退出后打开会话接着跑］） | agent.py:332-334 |
| 写摘要后 | `rebuild_preamble()` 重读全部片段和全局 memory；每次压缩改写后排队 `set_preamble`，写库任务执行时才取 `preamble_source()`，拿到的是新值。只清旧观测时固定开头不变 | context.py:82-86, 230-232；session.py:152-157 |
| 会话中改了 AGENTS.md、USER.md、MEMORY.md、prompts | 不生效，直到下一次写摘要；AGENTS.md、USER.md 是工作区共用的，新开的对话会读到新内容 | — |

### 运行信息（每次模型调用前求值，变了才作为用户消息追加，不进 system）

| 情况 | 追加内容 | 位置 |
|---|---|---|
| 没有当前运行，或当前运行不被 Runtime 持有 | 空串 → 不追加 | agent.py:598-601 |
| 运行未结束，图文件与上次写出的一致 | `[Run status, shown again whenever it changes]` + `runtime.summary()` + `graph file <rel> matches graph version N.`（`<rel>` 相对对话文件夹，即 `runs/<run_id>/graph.json`） | agent.py:602-610 |
| 图文件有未提交改动 | 末行改为 `... holds edits not committed yet: commit_graph applies them, reset_graph drops them.` | agent.py:606-608 |
| 改动基于旧版本 | 再加 ` It was written from an older graph version: reset_graph, then redo the edits.` | agent.py:607 |
| 图文件被删掉 | 仍显示 `matches graph version N`（疑点 4） | agent.py:610 |
| 运行已结束（仍被持有） | 只有标题与摘要 | agent.py:602-603 |
| 打开会话时空闲、有恢复报告 | 前缀 `[Session reopened] ...` + 各运行 `ResumeReport.describe()`；运行信息变化前每次求值都带，变化后丢掉 | agent.py:585-595,415-416 |
| 文本与上次追加的相同 | 不追加 | context.py:63-65 |
| 写摘要后 | 去重记录清空，下一次请求重新追加；只清旧观测时不清，运行信息消息也不会被清 | context.py:82-86 |

### 事件

主 Agent 的发射器 `_RunEvents` 把所有经它发出的事件（含循环与它自建的模型客户端发出的）的 `run_id` 改成会话当前运行；没有运行时为 None，tracer 写进对话文件夹里的 `trace.jsonl`，有运行时写 `runs/<run_id>/trace.jsonl`（agent.py:155-171；emerge/runtime/service.py:122；emerge/storage/artifacts.py:63-65）。分叉回答用 `self.client.for_side("fork")`，压缩摘要由 `Compactor` 用 `client.for_side("compaction")`：新建的 client 沿用主客户端的 provider、模型、重试、限流和发射器，发出的模型事件 payload 带 `side`（`"fork"` / `"compaction"`），照样经 `_RunEvents`（agent.py:493；context.py:162；emerge/models/client.py:36-41）。外部传入、且没挂 `agent.events` 的 client，它和它的旁路 client 发的模型事件都不带运行 id。`_RunEvents.with_event_defaults` 直接转给原发射器、不改 run_id（目前没有调用方）。

| 事件 | 发出者 | 时机 | payload |
|---|---|---|---|
| `agent.turn` | `_run_turn` | 轮次开始 / 结束 | started：`{phase, continued}`；finished：`{phase, finish_reason, error, text}` |
| `agent.inbox` | `_admit` | 每个被取出的 inbox 项（开轮时或边界合并时） | `{kind, text}` |
| `agent.fork` | `_answer_node` | 分叉开始 / 回答送出后 | started：`{phase, ask_id, node_id, question}`；answered：另加 `answer` |
| `agent.control` | `control()` | 每次控制命令之后（成功或失败） | `{action, node_id, done, text}` |
| `agent.approval` | `Approval`（经 `on_event`） | `ask` 模式下要批准的调用：问用户前、用户回答后、没人可问时 | `{phase: "asked" \| "answered" \| "unasked", call_id, tool}` + asked/unasked 带 `text`，answered 带 `decision`（`once` / `always` / `deny`） |
| `agent.permissions` | `_permissions_changed` | 权限模式变了，或有工具被"一直允许" | `{mode, allowed}`（`allowed` 排好序） |
| `agent.message` | `AgentLoop` | 开轮/接续的每条消息（role 为 user，可能是通知或 control 合并消息）；有正文或思考的助手回复，整段；边界合并进来的消息不发 | user：`{role, text}`；assistant：`{role, text, reasoning}` |
| `tool.started` / `tool.finished` | `AgentLoop._tool_call` | 每个真正执行的工具；被过期校验或 `Approval` 拦下的没有 | `{tool, call_id, arguments}` / `{tool, call_id, is_error, content, images}` |
| `agent.compacted` | `CompactionMiddleware` | 每次压缩之后，这次模型调用发出之前 | `{how: "cleared" \| "summarized", before, freed}`（`before` 是压缩前估算的 input token 数，`freed` 是估计清掉了多少；压缩后实际多少看下一条 `model.usage`） |
| `model.*` | `ModelClient` | 主请求、分叉请求、压缩摘要请求都发；旁路请求的 payload 带 `side`（`fork` / `compaction`） | 见模型层 |

### `prompt_cache_key`

| 情况 | 处理 | 位置 |
|---|---|---|
| 主对话请求（所有 provider） | 键 = 会话 id；`PromptCacheKey.before_model` 设置 `request.cache_key`。主 Agent 不区分 provider | middleware.py 的 `PromptCacheKey`；agent.py 的 `self.cache_key` |
| 分叉请求 | `fork_request` 经 `self.cache_key.apply` 设置同一个键 | agent.py 的 `fork_request` |
| 压缩摘要请求 | 就是这次要发的主请求末尾加一段摘要指令，`tool_choice="none"`；链里 `PromptCacheKey` 在 `CompactionMiddleware` 前面，键已经设好，和主对话同一个键、同一段前缀 | context.py:214-218；agent.py:349-355 |
| OpenAI（responses 与 chat_completions） | provider 把 `cache_key` 作为 `prompt_cache_key` 发出；`extra` 里手写的同名键会覆盖它 | emerge/models/providers/openai/responses.py:163-166；emerge/models/providers/openai/chat_completions.py:190-193 |
| Anthropic | 不发键（按前缀内容找缓存，靠 `cache_control`） | emerge/models/providers/anthropic/messages.py:146-148 |
| 原因 | 不带键时，同前缀请求被中转派到不同处，缓存不命中（决策记录［阶段 8］OpenAI 请求带 `prompt_cache_key`）。键怎么用交给 provider，主 Agent 只说明哪些请求是一组 | — |
| 节点里的 agent | 每个实例一个键：会话 id 加实例（`NodeAgentDeps.cache_key`），robot_agent、verify 都经 `PromptCacheKey` 设置。同种节点开头一样，不带键时挤到一处、溢出到只缓存了公共开头的地方（2026-11-28 实测：没带键的 robot_agent 节点 123 次调用里 50 次只命中 2k 公共开头；主 Agent 60 次只 3 次没命中） | emerge/nodes/deps.py；emerge/nodes/robot_agent/agent.py；emerge/nodes/verify/node.py |

### 节点提问的分叉回答（`_answer_node` / `fork_request`）

| 项 | 内容 | 位置 |
|---|---|---|
| 触发 | FeedbackHandler 推来 `kind="ask"`（节点调用 `ask_main_agent()`），且会话存在、不在 detached/closing | agent.py:273-283 |
| 并发 | 每个提问一个独立 task（`main-agent-answer:<ask_id>`），放进 `_forks`；不进 inbox，不打断当前轮 | agent.py:278-281 |
| 提问者描述 | `Node <id> (instance <iid>, type <type>, described as "<desc>")`；没有 description 省略最后一段；运行不被持有或节点不在图中 → `Node <id>`；反馈里缺 `ask_id` 时写成 `None`，缺 `node_id` 时写成 `?` | agent.py:517-520,558-566 |
| 请求 | `builder.build()`（同一份缓存的 system、同一组 `ToolSpec`、History 全部消息）→ `_answered` 去掉"工具调用还没全部有结果"的最后一条回复及其后的结果 → 末尾加用户消息 `[Question from a node] <提问者> is asking while it runs (question <ask_id>): <问题> ... You cannot call tools here ...` → `tool_choice="none"`（工具定义照带，前缀与主对话一致）→ 设置同一个 `cache_key`（会话 id；provider 不分） | agent.py:486-491,503-512,584-591 |
| 不做的事 | 不经过 middleware 链（不压缩、无过期校验、不问批准）；不调 `append_runtime_info`；不改 History | agent.py:503-512 |
| 模型调用 | `call_model(self.client.for_side("fork"), request, stream=self.stream)`；用量计入会话 | agent.py:493-494 |
| 回答为空 | `"(no answer)"` | agent.py:495 |
| `ModelError` | 回答改为 `The main agent could not answer just now (<e>). Carry on with your own best judgement.`，照样交给节点，不转给用户 | agent.py:496-497 |
| 送回节点 | `runtime.answer(ask_id, answer)` | agent.py:499-500 |
| 提问已不在等待（节点结束或被替换，`RuntimeControlError`） | 忽略：没有谁再等这个回答 | agent.py 的 `_answer_node` |
| 不进主对话 | 问答和它的记录都不写进 History、不进 inbox：主 Agent 不因此醒来；之后的分叉前缀里也没有它，同一个节点再问，看不到上次答了什么。界面从 `agent.fork` 事件显示问答 | agent.py 的 `_answer_node` |
| 关闭会话 | `detach` 取消全部分叉，不回答；提问在重开时由 Runtime 作废 | agent.py:435-438 |
| 其他异常 | 未捕获，task 静默结束（疑点 8） | agent.py:480-501 |

分叉前缀随主 Agent 当时所处位置而定：

| 主 Agent 在做什么 | 分叉前缀 |
|---|---|
| 睡眠 | 全部历史 |
| 等模型回复 | 正在进行的那次主请求的消息（含刚追加的运行信息）：未完成的回复本就不在 History |
| 执行某条回复的工具、还有调用没结果 | 去掉这条回复及其已有的结果，即产生这条回复的那次请求 |
| 工具都已完成、下一次请求前 | 全部历史 |

## Inbox：`inbox.py`

主 Agent 的待处理队列：`MainAgent` 往里放，`_serve`（睡眠时）和 `_at_boundary`（忙时，在模型调用前）取。

| 类别 | 来源 | 优先级 | 合并 | 唤醒 | 计入意图 |
|---|---|---|---|---|---|
| `control` | `note_control`：控制通道 pause/resume/stop 成功后 | 0（最先） | 一次取出的全部 control 合成一条：`[Control channel] Done directly by the user, not through you. Do not undo it unless asked:` + 每条一行 | 是 | 是（+1） |
| `user` | `submit`；打开会话时 `start()` 放回的 pending | 1 | 不合并，每条用原 `Message`（含图片） | 是 | `submit` +1；放回的 `counted=False` 不重复计 |
| `notice` | `on_feedback`，kind 为 `node_ended` / `node_skipped` / `graph_idle` / `report`（汇报每条原文） | 2 | 合成一条：全部来自一个运行时标题 `[Run notifications: run <id>]`，否则 `[Run notifications]` 且每行前加 `run <id>: ` | 看 `wakes`：图空闲、别的节点还在跑时的结束叫醒；其余不叫醒，等下次醒来 | 否 |
| 节点提问 | `on_feedback` kind=`ask` | 不进 inbox | — | 否（开分叉） | 否 |
| 中断 | `control("interrupt")` | 不进 inbox | — | 否 | 否 |

节点的其他状态变化、节点之间互发的消息（`node.message`、`node.message_sent`）和 `node.custom` 都不由 FeedbackHandler 交出，不会到这里（emerge/runtime/feedback.py 的模块说明）。

| 方法 | 行为 | 位置 |
|---|---|---|
| `put_user` / `put_control` / `put_notice(text, *, run_id, wakes)` | 放进一项；前两种总叫醒，通知按 `wakes`；叫醒的项置位 `_waking` | inbox.py 的 `put_*`、`_put` |
| `take()` | 取走全部（叫醒的和不叫醒的一起），按优先级稳定排序（同级保持到达顺序），清空列表并复位 `_waking` | inbox.py 的 `take` |
| `wait()` | 睡在 `_waking` 上，直到有会叫醒它的项；已有就立即返回 | inbox.py 的 `wait` |
| `to_messages(items)` | 顺序：control 合并消息 → 各条用户消息 → notice 合并消息；一次 `take()` 的结果最多产生"1 + 用户消息数 + 1"条 | inbox.py 的 `to_messages` |
| `_bullet(text)` | 多行文本首行加 `- `，其余行缩进两格（如多行的汇报） | inbox.py 的 `_bullet` |
| `intent` / `waking` | 意图计数（初值来自 `sessions.intent_count`）/ 有没有会叫醒它的项 | inbox.py |

## 意图计数与过期校验：`StaleCallGuard`

意图计数（`Inbox.intent`）在每条 `submit` 的用户消息、每个成功的 pause/resume/stop 后 +1，变化即排队写 `sessions.intent_count`。`StaleCallGuard` 在 `wrap_model_call` 里给回复的每个工具调用记下 `ctx.intent_counter`（即这次请求发出时模型已看到的计数，只在 hook 合并消息时更新），在 `wrap_tool_call` 里比对当前 `inbox.intent`。用"请求时已看到的"而不是"回复返回时的"计数，是因为生成期间到达、还没合并的消息模型没看到（决策记录［阶段 8］过期校验）。所有工具一视同仁，新加的工具不用在这里登记。它在链里排在 `Approval` 外面：过期的调用直接拒绝，不会去问用户（agent.py:113-138,387）。

| 情况 | 是否被拦 | 返回给模型 |
|---|---|---|
| 请求发出后意图没变 | 否 | 正常结果 |
| 模型生成期间用户发了消息（意图变了，消息还没合并） | 是 | `{"tool": "<name>", "error": "not executed: the user said something new, or used the control channel, after you decided on this call. Read the latest messages, then decide again whether it is still wanted."}`（`is_error=True`） |
| 同一回复里前面的工具执行期间用户发消息 | 是（之后的每个调用） | 同上 |
| 期间控制通道 pause/resume/stop 成功 | 是 | 同上 |
| 控制命令失败（`done=False`）、`interrupt` | 不计意图，不因此拦（interrupt 会把整轮丢掉） | — |
| 期间只到达运行通知 | 否（不计意图） | 正常结果 |
| 调用在意图变化时已经开始执行（含 `ask` 模式下正在等用户批准的调用） | 否，执行完（批准后照样执行） | 正常结果 |
| 调用没有记录（没经过这个 guard 的模型调用） | 否 | 正常结果 |

被拒的调用不经过循环的核心处理，没有 `tool.*` 事件，拒绝结果作为工具结果留在对话里。没执行到的调用（轮次被取消/关闭、预算用完）的记录不会从 `_stamps` 删除（agent.py:125,135）。

## 控制通道：`control.py`

用户的显式命令立即执行，不经模型。`TurnControl` 是链最外层的 middleware，知道当前轮在等模型还是在执行工具；`Controller` 由 `MainAgent.control()` 调用。

| action | `node_id` | 对 Runtime 的动作 | 对当前轮次的影响 | `ControlResult` |
|---|---|---|---|---|
| `interrupt` | 忽略 | 无 | 见下一张表；不留记录、不计意图、不唤醒 | `done=True, "the current turn was cancelled"` / 没有轮次时 `done=False, "no turn is running"`；`run_id`、`node_id` 为 None |
| `pause` | 给出 | `runtime.pause(run, node)`：只能暂停 starting/running 的节点，已暂停的直接返回 | 成功后 control 记录进 inbox（意图 +1），下一个边界被模型看到，之前决定的调用被拒 | `done=True, "paused node <n> of run <r>"` |
| `pause` | 不给 | `pause_all` + `set_paused(True)`：之后启动的节点也以暂停状态启动 | 同上 | `"paused the whole run <r>"` |
| `resume` | 给出 / 不给 | 节点：已暂停的恢复，运行中的不动；运行：`resume_all` + `set_paused(False)` | 同上 | `"resumed node <n> of run <r>"` / `"resumed the whole run <r>"` |
| `stop` | 给出 | `runtime.stop(run, node)` → `supervisor.stop(node)`：请求停止并等进程退出（超时 kill）；已结束的直接返回；pending 的拒绝 | 同上 | `"stopped node <n> of run <r>"` |
| `stop` | 不给 | `runtime.stop(run)` → 停下全部节点，运行以 `stopped` 结束 | 同上 | `"stopped the whole run <r>, which ended the run as stopped"` |
| pause/resume/stop | — | 当前没有运行，或运行不被持有/已结束/已关闭：不调用 Runtime | 无记录、不计意图 | `done=False, "there is no open run"` |
| pause/resume/stop | — | Runtime 抛 `RuntimeControlError`（节点不存在、状态不允许） | 无记录、不计意图 | `done=False, text=str(e)` |
| 其他任意字符串 | — | 落进 stop 分支，按 stop 执行（实验 e2_control.py） | 同 stop | 同 stop（疑点 1） |

位置：control.py:103-125；emerge/runtime/service.py:227-249；emerge/runtime/supervisor.py:326-358。

`TurnControl.interrupt()`（control.py:69-80）按当时阶段处理：

| 中断时轮次在做什么 | 处理 | 返回 |
|---|---|---|
| 没有轮次，或 task 已结束 | 不动 | `False` |
| 等模型（`phase="model"`，含压缩时写摘要的请求） | 立即 cancel 轮次 task，连带取消正在进行的模型请求；`_drive` 用 `drop_current_turn` 丢掉整轮后重新抛出，task 以 cancelled 结束 | `True` |
| 执行工具（`phase="tool"`，含 `ask` 模式下等用户批准） | 不 cancel；`control()` 一直等到工具做完（等批准时要等用户回答，疑点 13）；下一个边界 hook 返回 False → `_Cancelled` → `drop_current_turn` 丢掉整轮 | `True` |
| 两步之间（`phase=None`：hook、构造请求、轮次 task 还没开始跑） | 立即 cancel；task 还没开始跑时这一轮的消息从未写入（疑点 2） | `True` |

中断与关闭的区别：

| | 中断（`interrupt`） | 关闭（`Session.close`） |
|---|---|---|
| 入口 | `TurnControl.interrupt` | `detach` → `AgentLoop.close_turn` |
| 正在出的回复 | 取消，整轮丢弃 | 取消，不写 |
| 正在执行的工具 | 等完成，然后整轮丢弃 | 等完成，结果照写 |
| 同一回复里还没执行的调用 | 随整轮丢弃 | 各补 `NOT_EXECUTED_CLOSED`（`"not executed: the session closed before this call ran. Call it again if it is still needed."`） |
| History / 库 | `drop_current_turn` / `discard_turn` | 已完成的保留 |
| 会话状态 | `idle` | 保持 `turn_open`，重开时接着做 |

## 会话：`session.py`

`Session` 把一次对话落到存储：History 的每次变化同步通知监听者（`Session`），写入排进一个队列，由一个后台任务按序执行；`Session.create/open/close` 驱动主 Agent 的 `attach/start/detach`。它用的存储就是这个对话自己的库（`sessions/<id>/.emerge/state.db`），所以写库方法都不带会话 id。按文件夹列出、删除对话的两个函数也在这个模块里（见"其他"）。

### 写库

| 写入 | 触发 | 方式 | 位置 |
|---|---|---|---|
| `append_message(轮号, 消息)` | 新开一轮、追加消息：用户消息、收完整的回复、工具结果、运行信息、合并进来的 inbox 消息、关闭时补的 not executed | 队列 | session.py:141-146,199-200 |
| `remove_pending_input(seq)` | 该用户消息的 `append_message` 之后，按消息对象（`id(message)`）匹配 | 队列，紧跟其后 | session.py:164-166,201-204 |
| `discard_turn(轮号)` | `drop_current_turn`（中断/取消）丢掉一轮，监听者收到 `turn_dropped` | 队列 | session.py:149-150 |
| `rewrite_messages(rows)` + `set_preamble` | 每次压缩改写了历史（清旧观测或写摘要），监听者收到 `rewritten(turns)` | 队列；`rows` 是改写后整段对话的 `(轮号, 消息, 是否摘要)`；固定开头在执行时才求值 `preamble_source()` | session.py:152-157 |
| `add_pending_input` | `submit` | 直接 await | session.py:160-162 |
| `update_session(status=...)` | 状态真的变了（`turn_open`/`idle`） | 队列 | session.py:168-171 |
| `update_session(intent_count=...)` | `submit`、`note_control` | 队列 | session.py:173-174 |
| `update_session(usage=...)` | 每轮结束、每次分叉回答 | 队列 | session.py:176-177 |
| `set_system_snapshot` | 新会话 attach（`save_system`） | 队列 | session.py:189-190 |
| `update_session(metadata=...)` | 权限模式变了或有工具被"一直允许"（`set_permissions`，写进 `metadata["permissions"]`，整个 metadata 一起写） | 队列 | session.py:185-187 |
| 某次写入抛异常 | `logger.exception` 后跳过，后续照写（疑点 12） | — | session.py:211-219 |

流式到一半的回复不在 History 里，所以永远不写。写库任务在第一次排队时才创建（session.py:206-209）。

### 关闭（`Session.close()`）

1. 已关闭直接返回；置 `closed=True`（session.py:124-126）。
2. `agent.detach()`：`status=closing` → 有轮次在跑就 `loop.close_turn()` → 等 `_turn_over`（`_serve` 记完这一轮的结束：用量、事件；`closed` 不改会话状态）→ 取消 `_serve` → 取消全部分叉 → 摘掉 History 监听者 → 解除绑定、`status=detached`（agent.py:419-443）。
3. 对 `runtime.runs()` 里未结束的运行逐个 `close_run`：这个 Runtime 只服务这一个对话，它持有的运行都属于本会话；停进程、运行记为 `closed`、节点保持关闭前的状态（session.py:130-132）。
4. `flush()` 等队列写完，再取消写库任务（session.py:133-137）。
5. 之后由应用依次关掉这个对话的 Runtime、模型客户端和存储（emerge/application.py:236-248）。

| 关闭时的情况 | 处理 | 位置 |
|---|---|---|
| 主 Agent 空闲 | 取消睡在 inbox 上的 `_serve`；会话状态保持 `idle` | agent.py:430-434 |
| 模型正在输出 | `close_turn` 取消 `_inflight`；回复不写；以 `closed` 结束；状态保持 `turn_open` | loop.py:125-134,211-223 |
| 工具正在执行 | 等它做完、结果照写；同回复余下的调用补 `NOT_EXECUTED_CLOSED`。`ask` 模式下正在等用户批准的调用也算在执行：关闭要等用户回答（疑点 13） | loop.py:197-201 |
| 正在为压缩写摘要（摘要请求在 `_inflight` 里） | 一并取消，History 不变 | loop.py:211-223 |
| `start(unfinished_turn=True)` 后立刻关闭、轮次还没开跑 | `_serve` 在开跑前被取消；库里状态仍是原来的 `turn_open` | agent.py:430-434 |
| 分叉正在回答 | 取消；节点收不到回答，提问在重开时作废 | agent.py:435-438 |
| inbox 里还没取走的项 | 用户消息：`pending_inputs` 行还在，下次打开放回；notice/control：丢弃（不持久化），包括还在等下次醒来的汇报 | — |
| 运行已结束（finished/stopped） | 不动，仍留在 `runtime.runs()` 里，随 Runtime 一起被应用丢掉 | session.py:131 |
| 关闭后 Runtime 推来的反馈 | `status` 已是 detached，丢弃 | agent.py:301-302 |
| 会话没有挂主 Agent（`session.agent` 为 None） | 跳过 detach 与 `close_run`，只等写库队列 | session.py:127-133 |

### 打开（`Session.open(agent)`）

打开哪个对话由应用决定：给定的 id，或最近更新的那个；应用先在它的文件夹上建好存储、Runtime 和主 Agent，再调 `Session.open(agent)`。给定的 id 读不出会话时，应用在关掉当前对话之前就报 `StartupError`（emerge/application.py:169-184,250-256）。

1. `get_session()`；库里没有会话记录时抛 `StorageError("no session in <对话文件夹>")`（session.py:110-112）。
2. `load_messages()`（最近的摘要起、去掉已压缩/已丢弃的行）→ `history_from_rows`：轮号相同的连续行是一轮，`summary` 取该轮首行（session.py:114,223-232）。
3. `agent.attach(session)`：用存下的意图计数、用量、system 快照、权限模式与"一直允许"的工具（session.py:114）。
4. `storage.runs()` 里状态为 `closed` 的运行逐个 `runtime.resume_run`，收集 `ResumeReport`（不询问用户）（session.py:115）。
5. `agent.start(reports, unfinished_turn=record.status == "turn_open", pending=pending_inputs())`（session.py:116-120）。

| 打开时的情况 | 处理 | 位置 |
|---|---|---|
| 主 Agent 已在服务别的会话 | `attach` 抛 `RuntimeControlError`。应用每打开一个对话都新建主 Agent，不会遇到 | agent.py:323-324 |
| 关闭时有一轮没做完（`turn_open`） | `continue_turn` 在同一轮末尾追加用户消息 `[Session reopened] ... This turn was in progress when the session closed. Everything it did before is above: do not repeat it.` + 各运行的 `ResumeReport.describe()`，接着跑；`status` 当场为 `working`。关闭时补的工具结果本身就说明了没执行、需要就再调 | agent.py:99-108,411-414,448-449 |
| History 为空却是 `turn_open` | `continue_turn` 退化为 `run_turn` | loop.py:117-118 |
| 关闭时空闲、有恢复报告 | 不接着做任何一轮；`[Session reopened] ...`（不含"这一轮"那句）+ 报告存为 `_reopen_note`，随下一条运行信息送到：下一次被叫醒时（用户说话、重跑的节点结束后图空闲等）在那次的运行信息里读到。节点开始重跑本身不叫醒主 Agent | agent.py 的 `start`、`_runtime_info` |
| 关闭时空闲、没有报告 | 什么都不做，睡眠 | agent.py:411-417 |
| `pending_inputs` 里有消息 | 按存储顺序放回 inbox（`counted=False`）；`turn_open` 时在接续轮的第一个边界合并，否则唤醒并开新一轮 | agent.py:407-409 |
| `resume_run` 期间 Runtime 推来的反馈 | `attach` 后 `status` 已是 `sleeping`，照常进 inbox | agent.py:301,396 |
| 会话的运行状态不是 `closed`（finished/stopped，或库里留着 running 等） | 不 resume，不被持有；只读工具报 "has ended and is no longer held"，`start_run` 可开新运行 | session.py:115；tools/__init__.py:76-81 |
| `record.system` 为 None | 生成并写快照 | agent.py:394-395 |
| 会话存过权限设置（`metadata["permissions"]`） | 用存下的模式和"一直允许"的工具；没存过用工作区的 `agent.permission_mode` | agent.py:363-371；session.py:179-183 |
| `resume_run` 抛错 | `open` 中断：主 Agent 已 attach 但没 start，`Session` 对象没返回（疑点 7）。应用的 `_open` 接住异常，关掉这个对话的 Runtime、客户端和存储后再抛出 | session.py:115；emerge/application.py:222-231 |

### 压缩

主 Agent 的压缩和节点里的 agent 是同一套（02「压缩」），这里只写它和会话、存储接上的地方。

| 步骤 | 内容 | 位置 |
|---|---|---|
| 触发 | 每次模型调用前，估算的 input tokens 超过 `agent.compaction.at_tokens`，且历史里的回复多于 `keep_steps` 条 | middleware.py:146-150；context.py:170-171, 198-201 |
| 清旧观测 | 最近 `keep_steps` 步之前的工具结果换成一行说明（加上工具 `old_result` 留下的部分，如 `send_action` 的动作结局和末端位姿），user 消息里的图（用户发的图）换成路径；省下的够 `min_freed_tokens` 就到此为止：`History.replace_messages`，监听者收到一次 `rewritten` | context.py:203-210, 235-262；messages.py:103-111 |
| 写摘要 | 清不够时：这次要发的请求末尾加 `prompts/compact.md` 的指令、`tool_choice="none"`，经 `client.for_side("compaction")` 请模型写交接说明，用量计入本轮；摘要消息依次是历史第一条消息的文字（通常是用户的第一条消息，原样）、摘要、对话的单任务 memory 全文和图；`History.summarize`，监听者收到一次 `rewritten` | context.py:211-229；messages.py:113-125 |
| 写库 | `rewrite_messages(改写后的整段对话)`，紧接着 `set_preamble(当时的固定开头)` | session.py:152-157 |
| 固定开头 | 只在写摘要后 `rebuild_preamble()` 重读片段和全局 memory；请求按新 History 重建，这次调用就发出去 | context.py:230-232；middleware.py:151-152 |
| 事件 | `agent.compacted`（`how`、`before`、`freed`）；写摘要请求的 `model.*` 带 `side="compaction"` | middleware.py:153-156 |

### 其他

| 接口 | 行为 | 位置 |
|---|---|---|
| `Session.create(agent, session_id, *, title="")` | `create_session(session_id)` → `attach` → `start()`。`session_id` 由应用起好（`uuid4().hex`），就是对话文件夹的名字。`attach` 失败时库里已留下会话记录，应用接着删掉这个新建的文件夹（emerge/application.py:222-231） | session.py:97-104 |
| `list_sessions(workspace, *, limit=None)`（模块函数） | 扫描 `sessions/` 下的文件夹，只读读出会话记录和运行，按最近更新排序；读不出的文件夹跳过。`/sessions` 和"打开最近的对话"都用它 | session.py:234-240 |
| `delete_session(workspace, session_id)`（模块函数） | 删掉整个对话文件夹：库、记忆、生成代码、运行目录和产物；读不出会话时抛 `StorageError("no session '<id>' in <workspace>")`，有未结束（running/idle/paused）的运行时抛 `StorageError("session '<id>' still has open runs: ...")`；不检查会话是否正被服务（疑点 11）。细节见 04「列出与删除对话」 | session.py:243-253 |
| `current_run_id` | 构造时取 `record.current_run_id`；`start_run` 工具改内存值（库里由 `create_run` 改）；运行结束后不清空 | session.py:81；tools/execution.py:37 |

## 记忆：`memory.py`

一个对话一份 `MEMORY.md`，在对话文件夹的 `memory/` 下。文件为准，SQLite 只做索引（条目全文、图片登记、上次索引的文件摘要），索引也在这个对话自己的库里。`MainAgent.attach` 建 `MemoryStore(storage, 对话文件夹)`，`write_memory` / `search_memory` 工具调用它；`_memory_text` 把文件正文放进 system。原来所有会话共用的全局记忆（工作区的 `memory/MEMORY.md`）和每个会话的会话记忆两种范围，2026-11-04 起合成了这一份。

| 文件 | 图片目录 | 谁能看到 | 删除 |
|---|---|---|---|
| `<对话文件夹>/memory/MEMORY.md` | `<对话文件夹>/memory/asset/` | 只有这个对话 | 随对话文件夹一起删（`delete_session`） |

`split_entries` 切条目的规则（memory.py:60-104）：

| 行 | 归属 |
|---|---|
| 第 0 列以 `- `、`* `、`+ `、`1. `、`1) ` 开头 | 开始新条目 |
| 缩进的行（空格或 Tab 开头），且已有当前条目 | 并入当前条目；中间的空行保留为空行（列表项和普通段落都这样处理） |
| 空行后的非缩进行 | 结束当前条目，开始新条目 |
| 紧跟在条目后、无空行、无缩进的行 | 并入当前条目（段落续行或列表项的懒续行） |
| 代码围栏（``` 或 ~~~）内 | 原样并入，直到以同一标记开头的行；未闭合的围栏吞掉文件余下部分 |
| 第 0 列 `#`～`######` 标题、分隔线（`---`、`***`、`- - -`、`___`） | 结束当前条目，自身不是条目 |
| 文件开头没有当前条目时的缩进行 | 开始新条目 |

写、刷新、搜索：

| 操作 | 行为 | 位置 |
|---|---|---|
| `write(text, images)` | 条目格式：`- <首行>`，其余行缩进两格（空行留空）；每张图先 `copy_memory_asset` 复制到 `memory/asset/<sha256><后缀>`（同内容只存一份），`add_memory_asset` 登记（同路径则更新），再加一行 `  ![<说明，"]" 换成 ")">](<相对对话文件夹的路径>)`；与已有内容之间空一行追加；最后 `refresh` | memory.py:125-139,166-170 |
| `refresh()` | 文件 sha256 与登记的相同 → 跳过；否则 `replace_memory_entries` 整体替换，并把文件全文里不再出现其路径的登记图片删掉（登记与文件一起） | memory.py:141-153 |
| 何时 `refresh` | `attach` 时一次；每次 `search` 前一次；`write` 后一次。用文件工具改 `MEMORY.md` 后不立即刷新，下次搜索时才刷新 | agent.py:330；memory.py:138,157 |
| `search(query, limit)` | 全文搜索这个对话的记忆（FTS5：中文按字、拉丁词整词不分大小写），按相关度排序；每条结果附登记过、且路径出现在条目文本里的图片 | memory.py:155-163 |
| 进 system | 只放文件正文（图片为 Markdown 路径）；会话开始时定下，之后的修改在下一次写摘要后生效 | agent.py:580-583 |

| 简易版做了 | 没做 |
|---|---|
| 一个对话一份文件与 asset 目录、条目索引、文件摘要比对、两个工具、文件工具直接编辑后由摘要发现变化、图片复制与清理 | 自动提取（会话结束或压缩时让模型挑值得记的内容）、自动合并去重；跨对话共享的记忆（全局记忆已去掉，之后怎么共享另定） |

## 工具：`tools/` 与 `tools_library/`

主 Agent 的工具来自两处，规矩写在 `emerge/tools_library/__init__.py`：

- 共享工具库 `emerge/tools_library/`：机器人 7 个（tools_library/robot.py）、`read_file`、`glob`、`grep`（tools_library/files.py）、`image_process`（tools_library/images.py）、`compute`（tools_library/compute.py）。签名是 `TurnContext[LibraryDeps]`，只从 `ctx.deps` 取 `session_dir`、`run_id`、`node_id` 三样；`compute` 只算调用者给的数，不取上下文。任何 agent 都能用。
- 主 Agent 自己的 `emerge/agent/tools/`：签名是 `TurnContext[MainAgentDeps]`，用到运行时、节点类型表、记忆，或者说的是主 Agent 才有的事（图文件、节点代码）。

工具用 `@tool` 定义成模块级函数，各模块的 `TOOLS` 列出。主 Agent 没有 skill，所以没有 `use_skill`（robot_agent 的 skill 见 02「skills.py」）。`attach` 按顺序组装（agent.py:344-358）。作用于真实世界的工具用 `needs_approval` 声明，目前是 `send_action` 和 `commit_graph`，`ask` 模式下由 `Approval` 先问用户（见"middleware 链"）。

### `MainAgentDeps` 与通用错误格式

| 成员 | 用途 | 失败（`ToolError`） | 位置 |
|---|---|---|---|
| `run_id`（属性） | 会话当前运行 id；tools_library 的 `hold`、`release`、`send_action` 以它为 run | 没有：`there is no run yet; start_run creates one` | tools/__init__.py:63-69 |
| `node_id`（属性） | 主 Agent 操作机器人时的身份，固定为 `MAIN_AGENT_ID`（`"main_agent"`，emerge/graph/node.py:31）；图校验拒绝节点用这个 id（`RESERVED_ID`：`node id 'main_agent' is the main agent's; choose another`，emerge/graph/validation.py:143-148） | — | tools/__init__.py:71-74 |
| `run_id_to_inspect()` | 查看用：运行须仍被 Runtime 持有（已结束也行）；`show_graph`、`run_status`、`node_detail` 用 | 不被持有：`run <id> has ended and is no longer held; start_run begins a new one` | tools/__init__.py:76-81 |
| `run_id_to_change()` | 修改用：须被持有且没结束；`commit_graph`、`reset_graph`、`pause`、`resume`、`stop_node`、`end_run`、`send_to_node` 用 | 已结束：`run <id> has ended (<status>); start_run begins a new one` | tools/__init__.py:83-89 |
| `refused_commits` | 每个运行最近一次被拒的提交，见下文 commit | — | tools/__init__.py:59-61 |

路径换算是 tools_library/files.py 的两个函数（tools_library/files.py:25-44）：`resolve_path(session_dir, path)` 把模型写的路径换成文件，`relative_path(session_dir, path)` 反过来，不在对话文件夹内则原样。

| 情况 | 返回给模型 | 位置 |
|---|---|---|
| 工具内抛 `ToolError`（或任何 `Exception`） | `{"tool": "<name>", "error": "ToolError: <msg>"}`，`is_error=True`；其他异常类名照写，如 `UnicodeDecodeError: ...`、`ArmHeld: ...`、`RobotError: ...` | tool.py:116-122 |
| 参数校验失败（缺参数、类型错、多余字段） | `{"tool": ..., "error": "invalid arguments", "details": [{"loc": ..., "msg": ...}]}` | tool.py:108-112 |
| 参数不是合法 JSON | `{"tool": ..., "error": "arguments are not valid JSON: <raw>"}` | tool.py:106-107 |
| 工具名不存在 | `{"tool": ..., "error": "unknown tool; available: ..."}` | loop.py:246-248 |
| 被过期校验拦下 | `{"tool": ..., "error": "not executed: ..."}`（无 `ToolError:` 前缀） | agent.py:134-138 |
| 被 `Approval` 拦下（用户拒绝、没人可问、求批准文字时出错） | 同上，`not executed: ...` | permissions.py:95-109 |
| `commit_graph` 各种被拒 | 普通文本，`is_error=False`（实验 e3_tools.py） | tools/graph.py:136-163 |

### 33 个工具

按注册顺序列出；`extra_tools` 追加在最后。

| 组 | 工具 | 参数 | 行为 / 返回 | 报错与拒绝 |
|---|---|---|---|---|
| catalog | `list_node_types` | — | 每类一行：`- <name>: <desc>; outcomes: ...; takes requests from the nodes connected to it; ACTS ON THE ENVIRONMENT; generated code, version N`，后三段只在成立时写（tools/catalog.py:53-62） | — （预制类型总在，列表不会是空的） |
| catalog | `describe_node_type` | `name`, `version=None` | `NodeEntry.to_dict()` 的 JSON（`description`、`params_schema`、`request_schema`（不收请求时为 null）、`outcomes`、`acts_on_environment`、`reads`、`locator`）；有生成版本时加 `generated_versions` | 找不到：`no node type 'x'[ version 'v']; registered: ...` |
| tools_library robot | `list_bodies` | — | 本体名 → 它的 `body.json`：基座位姿（世界系 `[x, y, z, qw, qx, qy, qz]`）、臂、相机、动作类型及说明 | 没有本体（正常返回）：`This conversation has no robot bodies: it has no simulation, or its simulation has not started yet.` |
| tools_library robot | `read_state` | `body` | 最新快照里各臂的关节角、末端位姿（本体系）、夹爪开度（0 闭合到 1 全开）；不带 tick | 无快照（正常返回）：`body 'x' has no snapshot yet`；未知本体：`RobotError: no body 'x'; the robot's bodies are [...]` |
| tools_library robot | `read_observation` | `body` | 最新快照里各相机的图片（按相机顺序作为图片返回；JSON 里每个相机的 `image` 是相对对话文件夹的路径，可交给 `read_file`、`image_process`；`depth` 是深度 `.npz` 的路径，相机不测深度时为 null）、extra；不带 tick，也不带相机内外参（observation.json 里照旧有，模型要用时调 `read_camera_geometry`） | 同上 |
| tools_library robot | `locate_pixels` | `body`, `image`, `pixels` | `image` 是 `read_observation` 给的图像路径，`RobotClient.read_camera` 按它找回同一拍、同一相机的深度和内外参；返回相机名、每个像素在本体系里的点（按深度反投影，和末端位姿同一坐标系，没测到深度时为 null）、深度、周围 3 像素内最近和最远的深度，以及 `from_gripper`：这个点离本体每只夹爪现在在夹爪自己的前、左、上各多少厘米（按最新状态算，ego 动作走的就是这几个方向）；再用 `image_process` 在那张图上画上带编号的方框，图片交给模型 | 不是这个本体快照里的相机图：`RobotError: <路径> is not a camera image of body 'x'; ...`；相机不测深度、像素在图外：`RobotError` |
| tools_library robot | `read_camera_geometry` | `body`, `image` | `image` 同 `locate_pixels`，`RobotClient.read_camera` 按它找回拍它那一拍的相机；返回 `{"camera", "intrinsics", "extrinsics"}`：相机名、内参 3x3（像素）、相机到本体的外参 4x4（相机系是 OpenCV 光学系，米），不带图；相机不测深度也能查。说明里写明找点、抓东西直接用 `locate_pixels`，要矩阵本身（相机在哪、朝哪，选视角，把点投到图上等计算）时才用它 | 同 `locate_pixels` 的第一种 |
| tools_library robot | `read_action` | `body`, `arm` | 这条臂当前（或上一个）动作：id、类型、参数、状态（pending/running/completed/failed）、结果；同一次执行里先走完的动作等别的走完才结束。用来看别人发的动作，或 `send_action` 没等到开始的动作 | 没动作过（正常返回）：`<arm> has had no action yet.`；不是这个本体的臂：`BodyViolation` |
| tools_library robot | `hold` | `body`, `arm` | 以调用者身份（`deps.run_id`、`deps.node_id`）占臂，写进本体的 `action.json`；`holding <arm> of body '<body>'` | 主 Agent 没有运行：`there is no run yet; start_run creates one`；同一运行里别的节点占着：`ArmHeld: <arm> is held by '<node>'`；不是这个本体的臂：`BodyViolation` |
| tools_library robot | `release` | `body`, `arm` | 放臂；`released <arm> of body '<body>'` | 同 `hold` |
| tools_library robot | `send_action` | `body`, `actions` | 发动作（`actions` 为 `{arm: {"action_type", "parameters"}}`，只给目标，走几拍由驱动算），然后在工具里异步等它们结束（节点一停就取消）：返回 `{"actions": {arm: {"status", "result"}}, "arms", "cameras", "extra"}`，即每条臂怎么结束的，加上本体同一拍的状态和观测（同 `read_state`、`read_observation`，不带 tick），图片交给模型。调用者还占着没有动作的臂（任一本体，`RobotClient.held_without_action`）时不等，立即返回 `sent, not started: ...`；`needs_approval`：`ask` 模式下先等用户批准 | 任一条不合格就什么都不发：不是这个本体的臂或动作：`BodyViolation`；同一运行里别的节点占着：`ArmHeld`；臂还有本运行没做完的动作：`ArmBusy: <arm> still has action <id> (<status>)`；用户拒绝等见"middleware 链" |
| tools_library files | `read_file` | `path`, `offset=None`, `limit=None` | 带行号的文本；图片返回图片 | 见下文 files |
| tools_library files | `glob` | `pattern`, `path="."`, `limit=100` | 按路径模式找文件（`*`、`?`、`[abc]`、`**`），相对对话文件夹的路径，自然序，最多 `limit` 条并给总数 | 见下文"检索、图像、计算" |
| tools_library files | `grep` | `pattern`, `path="."`, `include=None`, `literal=False`, `ignore_case=False`, `limit=100` | 正则（或 `literal` 字面）逐行搜索文本文件，`路径:行号: 片段`，跳过非文本并计数 | 同上 |
| tools_library images | `image_process` | `panels`（每个：`image`、`crop`、`scale`、`annotations`、`label`），`columns=None` | 裁剪 → 缩放 → 标注 → 标签 → 拼成网格，按源图片拍号写一张新 PNG 到 `images/<tick>/`（无拍号则 `images/unassigned/`），图片返回给模型，附路径、尺寸、每格的来源与坐标映射 | 同上 |
| tools_library compute | `compute` | `expression`, `inputs=None` | 在受限的 Python/NumPy 子集里算一段程序，最后一个表达式是结果：`{"result": ...}`，数组另给 `shape` | 同上 |
| files | `edit_file` | `path`, `old_text`, `new_text`, `replace_all=False` | 精确替换 | 见下文 files |
| files | `write_file` | `path`, `content` | 整个文件写入，自动建父目录 | 见下文 files |
| graph | `commit_graph` | `dry_run=False`, `replace=None` | （`ask` 模式下可能先等用户批准）预演 → 查 description → 正式提交 | 见下文 commit |
| graph | `reset_graph` | — | 按运行中的图重写图文件 | `run_id_to_change` 的错误 |
| graph | `show_graph` | — | `run <id>: <status>` + `to_text(图, 状态, 结局)` + 作用于环境的节点列表 + 图文件状态（有未提交改动 / 基于旧版本 / 与运行中的图一致） | `run_id_to_inspect` 的错误；已结束但仍被持有的运行可看 |
| graph | `register_node_code` | `name`, `source` | 写对话文件夹里的 `code/<name>/v<N>.py` 并注册 | 见下文 register |
| execution | `start_run` | — | 建空图运行并设为当前运行；`started run <id>; its graph is empty. Read <rel>, draw the nodes, connections and start conditions in it, then commit_graph (dry_run first if unsure).` | 当前运行被持有且未结束：`run <id> is still open; end_run first, or keep drawing in it` |
| execution | `run_status` | — | `run <id>: <status>[ (whole run paused)], graph version N`；每节点一行 `id (type, instance): state; outcome o (reason); error: e; acts on the environment; about: desc`（没有节点写 `(no nodes yet)`）；图文件一行（`uncommitted edits (commit_graph applies them)` / `same as the running graph`） | `run_id_to_inspect` 的错误 |
| execution | `node_detail` | `node_id` | `NodeDetail` 的 JSON（节点状态、结局与理由、快照、产物目录、替换历史、参数、代码版本），旧实例另列 `earlier_instances` | 节点不存在：`no node 'x' in run <r>` |
| execution | `pause` | `node_id=None` | 节点或整个运行；`<n> is now paused` / `run <r> is now paused` | Runtime 拒绝（如 `node 'n' is finished; only a starting or running node can be paused`） |
| execution | `resume` | `node_id=None` | 节点或整个运行；运行中的节点 resume 不报错 | 如 `node 'w' is pending; only a paused node can be resumed` |
| execution | `stop_node` | `node_id`（必填） | 停一个节点并等进程退出；已结束的直接回报其状态 | pending：`node 'w' has not started; remove it instead of stopping it` |
| execution | `end_run` | `stopped=False` | `runtime.end_run`（finished）或 `stopped=True` 时 `runtime.stop`（stopped）；`run <id> ended as <status> at graph version N` | 已结束：`run_id_to_change` 的错误 |
| execution | `send_to_node` | `node_id`, `text`, `data=None` | 已启动：`delivered to <n> (<iid>) as message <seq>`；未启动：`queued for <n> (<iid>): it has not started yet ...` | `not delivered: no node 'zz' in the graph` / `not delivered: node 'n' is finished; ...` / `not delivered: node 'n' takes requests from the nodes connected to it, not messages from you; ...` |
| memory | `write_memory` | `text`, `images=None`（每项 `{path, description}`） | 追加一条，图片复制进 `memory/asset/`；`Written to memory/MEMORY.md:\n<条目>` | 见下文 memory |
| memory | `search_memory` | `query`, `limit=10` | 全文搜索这个对话的记忆，每条一个条目，其下列图片行 | 没结果：`No memory entry matches '<q>'.` |

### files：路径规则与精确替换

路径解析（`resolve_path`，tools_library/files.py:25-36）：根目录是对话文件夹 `sessions/<id>/`。相对路径接在对话文件夹后，`~` 先展开，再 `resolve()`（跟随符号链接，路径可以不存在）。

| 情况 | 处理 | 位置 |
|---|---|---|
| 解析后不在对话文件夹内（`../`、绝对路径、指向外部的符号链接、`~/x`）。工作区的设置（`config.json`、`AGENTS.md`、`USER.md`、`skills/`）和别的对话都在对话文件夹外，因此都碰不到 | `<path> is outside this conversation's folder <root>` | tools_library/files.py:32-33 |
| `.emerge` 或其下（这个对话的库） | `.emerge/ holds the runtime's database; it is not for editing` | tools_library/files.py:34-35 |
| 对话文件夹里的其他路径：`runs/<任意运行>/...`、`code/...`、`memory/...` 等 | 允许 | tools_library/files.py:36 |
| 空字符串 | 解析成对话文件夹本身；`read_file` 报 ` is a directory` | — |

`read_file`（tools_library/files.py:47-87）：

| 情况 | 返回 |
|---|---|
| 不存在 / 是目录 | `<path> does not exist` / `<path> is a directory` |
| 后缀 `.png .jpg .jpeg .gif .webp`（不分大小写） | `Image: <rel>`，`images=[<rel>]`；不检查内容 |
| 不是 UTF-8 | `<path> is not a text file` |
| 空文件 | `<rel> is empty` |
| `offset` 为 None 或 ≤ 0 | 从第 1 行起 |
| `offset` 超过行数 | `<path> has N lines; offset K is past the end` |
| `limit` 为 None 或 ≤ 0 | 2000 行 |
| 单行超过 2000 字符 | 截到 2000 字符加 ` ...(line cut)` |
| 正常 | `<rel>, lines a-b of n[; k more after line b]:` + 每行 `%6d\t<内容>` |

`edit_file`（tools/files.py:21-58）：

| 情况 | 处理 |
|---|---|
| 文件不存在，或路径是目录 | `<path> does not exist; write_file creates a file` |
| `old_text` 为空 | `old_text is empty; use write_file to write a whole file` |
| `old_text == new_text` | `old_text and new_text are the same; nothing would change` |
| `old_text` 出现 0 次（含误带了 `read_file` 的行号前缀） | `old_text does not appear in <path>; read the file again and copy the text exactly` |
| 出现 N ≥ 2 次且 `replace_all=False` | `old_text appears N times in <path>; include more surrounding text to make it unique, or set replace_all` |
| `replace_all=True` | 全部替换，`replaced N occurrence(s)` |
| 恰好一次 | 替换，`Edited <rel>: replaced 1 occurrence(s). <下一步>` |
| 计数方式 | `str.count`，重叠出现只计一次（`"aa"` 在 `"aaa"` 中算 1 次） |
| 不是 UTF-8 | 未专门处理：`UnicodeDecodeError: ...`（实验 e1_files.py） |
| 文件是 CRLF 换行 | `read_text`/`write_text` 的通用换行使整份文件变成 LF（实验 e1_files.py） |
| 没先读、或读后文件被改过 | 不检查，照样按当前内容替换 |
| 路径是 `runs/<id>/graph.json` | 提示要 `commit_graph` |

`write_file`（tools/files.py:61-82）：目标是目录 → `<path> is a directory`；否则建父目录、写入，返回 `Created|Replaced <rel> (N lines). <下一步>`（空内容为 `0 lines`）。

"下一步"一句（`_how_edit_takes_effect`，tools/files.py:88-97）：

| 写的文件 | 附加的说明 |
|---|---|
| `runs/<id>/graph.json` | `The graph file is a draft: nothing changes in the run until commit_graph.` |
| `code/...` | `Code takes effect only once registered with register_node_code.`（不会自动注册） |
| 任何名为 `MEMORY.md` 的文件 | `Memory searches see it right away; the system prompt picks it up after the next compaction.` |
| 其他 | `Writing a file has no effect on the run by itself.` |

### 检索、图像、计算：`glob`、`grep`、`image_process`、`compute`

四个工具都在共享工具库里，任何 agent 都能取；前三个的路径规则和 `read_file` 相同（`resolve_path`），`compute` 不碰文件。

`glob`、`grep` 走同一份文件列表（tools_library/files.py 的 `_files_under`）：

| 规则 | 做法 |
|---|---|
| 范围 | `path` 指定的文件夹（`grep` 也可以是单个文件），默认整个对话文件夹；越界、`.emerge/` 由 `resolve_path` 拒绝 |
| 隐藏项 | 名字以 `.` 开头的文件和文件夹都不列（`.emerge/`、`.action.json.lock` 都在内） |
| 符号链接 | 不进入链接的文件夹；指向 `resolve_path` 不允许之处（对话文件夹外、`.emerge/`）的文件丢掉 |
| 顺序 | 按相对对话文件夹的路径自然序（`obs/2` 在 `obs/10` 前），每次相同 |
| 截断 | `limit` 1～1000，默认 100；超出时首行写总数和 `the first N are shown` |

`glob` 的模式相对 `path` 匹配整个路径：`*`、`?`、`[abc]` 只在一级名字内，`**` 这一段代表任意层文件夹（含零层）；只找文件。绝对模式、`path` 是文件时报错；没有匹配时返回 `no file matches ...`。

`grep` 默认把 `pattern` 当 Python 正则，`literal=True` 时按字面；每行单独匹配，一行只计一次；超过 200 字符的行只显示第一个匹配附近，前后用 `...` 标出。`include` 不含 `/` 时匹配文件名，含 `/` 时像 `glob` 一样匹配 `path` 下的整个路径。图片后缀、含 NUL 字节或不是 UTF-8 的文件跳过并计数。正则无效时报错并提示改用 `literal`；没有匹配时返回 `no line matches ...`（不是错误）。对话的 `trace.jsonl`（对话根目录和每个 run 下各一个）记着对话本身，消息、工具调用和结果都在里面，所以搜整个文件夹也会搜到只在对话里写过的文字，连 `pattern` 本身也会命中；docstring 提示用 `path` 收窄到机器人文件、某个 run 的节点等。

`image_process`（tools_library/images.py）只做像素操作，不做识别、分割。每个 panel 的处理顺序固定为：裁剪 → 缩放 → 标注 → 上方标签；所有坐标（`crop` 和标注点）都是原图像素，与裁剪、缩放无关，标注在缩放之后画，线和字不发虚。panel 按 `columns` 排成网格，每格大小取最大的 panel。结果中原图像素 (x, y) 位于 `offset + ((x, y) - crop[:2]) * scale`，三者都在返回的 JSON 里。输出写到 `images/<tick>/<node_id>-<时间>-<随机串>.png`：相机图用源快照拍号，已加工图沿用所在目录的拍号，多拍拼图取最新来源拍号，来源都没有拍号则归 `images/unassigned/`；归档不读取当前仿真拍号，从不覆盖原图或别的调用的结果。文字（标注和标签）用的是 Pillow 自带字体，只有拉丁字母，中文会画成方框，所以 docstring 要求只写英文；docstring 还提醒模型返回的图会随之后的每次请求重发，要裁到需要的部分、拼图做小。报错：裁剪越界或为空、缩放后某边不在 1～4096、拼接后超过 4096、文件不存在、不是图片、标注点数不对、颜色不认识。

`compute`（tools_library/compute.py）的程序是若干赋值加最后一个表达式；每次调用重新开始，只看得到 `inputs` 和固定的名字：精选的 `np`（含 `np.linalg`）、`math`、少量内建函数、robot 层的 `pose_to_world`、`pose_to_body`、`pose_matrix` 和它的反函数 `matrix_pose`（robot/base/protocol/frames.py）。语法树先过白名单：不许 import、定义、循环（推导式除外）、以 `_` 开头的名字，属性只许白名单里的。数字列表输入转成 NumPy 数组，结果转回 JSON，超过 20000 字符（`MAX_RESULT`）的结果报错，让调用者只取需要的部分；名字未定义、形状不匹配、奇异矩阵等异常照常变成错误结果。

### `commit_graph` 与 `reset_graph`

工具说明（docstring）里写了图文件的格式和一个三节点的例子，逐项说明 `type`、`description`、`connected`（两个连着的节点能互发消息，别的不能；agent 节点向替它干活的节点提请求、节点把知道的交给接着干的节点都走它；发给还没启动的节点的消息等它；一条连接只写在一头，新加的节点可以连到已结束的节点上、写在新节点上，从而看到它怎么结束的）、`start_when.any_of`、`code`、`graph_version`，以及运行中的图允许改什么（tools/graph.py:70-130）。

`commit_graph` 的流程（tools/graph.py:68-180）：

0. `ask` 模式下，工具执行前 `Approval` 先调 `_commit_approval_text`（tools/graph.py:39-65）：dry run、运行不可改、预演有错、没有改动、有缺 description 的节点 → 不需要批准；否则自己做一次预演，把新增与换实例节点里作用于环境的列出来，`Committing lets these nodes act on the environment:` + 每个一行 `- <id> (<type>): <description>; <starts now | starts once its start condition holds | starts once its old instance has stopped | can never start>`；一个都没有也不需要批准。用户拒绝时不执行（见"middleware 链"），也不记入 `refused`。
1. `ctx.run_id_to_change()`；没有运行 / 不被持有 / 已结束 → `ToolError`。
2. 读图文件（读不到当作 `""`），算 `key = (当前图版本, sha256(文本), tuple(replace))`。
3. 非 dry run 且 `refused[run_id] == key` → 直接返回"同一份文件刚被拒"，不调用 Runtime（"不重复提交同一份文件"在工具层兜底，决策记录［阶段 8］计划之外加的）。
4. 一律先 `runtime.commit_graph_file(run_id, replace=..., dry_run=True)`。
5. 预演没有报错 → 新增节点与换实例节点（含 `replace` 列出的）在文件里 `description` 为空（只看去掉空白后）的，列出并拒绝；非 dry run 时记入 `refused`。第 2 步读到的文本解析失败时视为没有缺的（tools/graph.py:256-265）。
6. 非 dry run、预演没报错且有改动 → 正式 `runtime.commit_graph_file(run_id, replace=...)`（与预演之间不持锁）。
7. 有错 → 非 dry run 时记入 `refused`，按错误种类加后缀返回。
8. 没错 → 清掉 `refused[run_id]`；正式提交成功时加 `The graph file was rewritten at version N; read it again before the next edit.`

`refused` 是 `MainAgentDeps.refused_commits`，每次 attach 随 deps 重建，每个运行只记最近一次被拒的 key。dry run 既不记录也不受它拦。

| 情况 | 返回给模型 | 位置 |
|---|---|---|
| 与刚被拒的同一份文件（版本、内容、`replace` 都相同），非 dry run | `not committed: this is the same file that was refused a moment ago, at the same graph version. Change it according to that error first, or do it another way (stop_node, a new node, reset_graph).` | tools/graph.py:136-141 |
| 图文件不存在 | `not committed (missing_file): <绝对路径> does not exist; reset_graph_file writes the current graph` + `The file was left exactly as you wrote it; fix it in place and commit again.`（疑点 3、4） | emerge/runtime/mutations.py:333-336；tools/graph.py:159 |
| JSON 语法错、重复键、字段错、引用文件里没有的节点 | `not committed (format): graph file is not valid JSON: line L column C: ...` 等 + 同上后缀 | emerge/runtime/mutations.py:337-340；emerge/graph/spec.py:252 |
| `graph_version` 与当前图不同 | `not committed (stale): the graph file was written from graph version A, but the graph is at version B now; take a fresh file of the current graph and make the edit again. Call reset_graph_file, read the file again and redo the edit.` + `The file was not changed. Call reset_graph, read the file again and redo the edit.` | emerge/runtime/mutations.py:341-348；emerge/graph/spec.py:306-310；tools/graph.py:157-158 |
| `replace` 里有不同时在图和文件中的节点（版本没过期时） | `not committed (rejected): cannot replace 'zz': only a node in both the graph and the file has an instance to replace` + "fix it in place" 后缀 | emerge/graph/spec.py:312-318 |
| 运行状态不允许（删运行中的节点、改已结束的节点等） | `not committed (rejected): node 'h' is running: only a node that has not started can be removed; stop it instead; it then stays in the graph` + "fix it in place" 后缀；dry run 返回同样的拒绝 | emerge/runtime/mutations.py:133-141,192-195；emerge/graph/patch.py:214-221 |
| 新增或换实例的节点 `description` 为空（dry run 也这样报） | `not committed: new and replaced nodes need a description saying what they do; empty for: <ids>. The file was not changed; add the descriptions and commit again.` | tools/graph.py:143-150,256-265 |
| 文件与运行中的图一致 | `no changes; the graph stays at version N` | emerge/runtime/mutations.py:83-84,350-351 |
| dry run 通过 | `dry run, nothing committed` + 每项改动的影响行（added/removed/replaced/modified/connected/disconnected）+ 按去向分组：`starts now` / `waiting for start edges` / `can never start (skipped)` / `starts once the old instance has stopped` | emerge/runtime/mutations.py:79-99 |
| 提交成功 | `committed: version A -> B` + 影响行 + 去向（`started` 等）+ 重读提示 | 同上；tools/graph.py:161-162 |
| 预演通过、正式提交时被拒（两次调用之间节点状态变了） | 正式提交的拒绝原因 + 后缀；记入 `refused` | tools/graph.py:151-159 |
| `ask` 模式下要批准而用户拒绝 / 没人可问 | `Approval` 的拒绝（`not executed: the user declined it. ...` / `not executed: in this conversation such a call waits for the user's approval, ...`），`is_error=True`；不调用工具、不记 `refused` | permissions.py:99-109；tools/graph.py:39-65 |

`reset_graph`（tools/graph.py:166-178）：`run_id_to_change` → `runtime.reset_graph_file`（在提交锁内按运行中的图强制重写文件并记摘要）→ 清 `refused[run_id]` → `<rel> now holds graph version N, with no uncommitted edits.`。Runtime 本身允许对已结束的运行重写，工具层用 `run_id_to_change` 拒绝。

### `register_node_code`（tools/graph.py:208-250）

| 情况 | 处理 |
|---|---|
| `name` 不匹配 `^[A-Za-z][A-Za-z0-9_]*$`（它也是目录名） | `type name 'x' must start with a letter and hold only letters, digits and underscores`；不写文件 |
| 版本号 | `code/<name>/` 下已写版本与注册表里该名字版本中最大的数字 + 1；对应文件已存在就继续加一（tools/graph.py:268-275） |
| 写文件 | `write_generated_code` 写对话文件夹里的 `code/<name>/v<N>.py`，别的对话看不到；应用打开这个对话时会把 `code/` 下的全部版本重新注册，单个文件注册失败只记 warning（emerge/application.py:259-274） |
| 语法错误、导入失败 | 删掉刚写的文件；`not registered: cannot load node file <绝对路径>: SyntaxError: ...` |
| 文件声明的类型不是恰好一个、且名为 `name`（在一个临时 `NodeRegistry` 里试注册，免得别的名字进入真实目录） | 删文件；`not registered: the file must declare exactly one node type named 'x'; it declares [...]` |
| 真实注册表拒绝（如与配置模块的类型重名，`RegistryError`/`GraphValidationError`） | 删文件；`not registered: <原因>` |
| 其他异常 | 删文件；`not registered: <类型>: <消息>` |
| 成功 | `registered <name> version N from code/<name>/vN.py: outcomes ...; takes requests from the nodes connected to it\|takes no requests; acts on the environment\|does not act on the environment. In graph.json write "type": "<name>" (and "code": "N" to move an existing node onto this version).` |

### memory 工具（tools/memory.py）

| 情况 | 处理 | 位置 |
|---|---|---|
| `text` 只有空白 | `the entry is empty` | tools/memory.py:45-46 |
| 图片项多了字段或缺字段 | 参数校验失败（`ImageToKeep` 为 `extra="forbid"`，`path` 与 `description` 必填） | tools/memory.py:20-27,31 |
| 图片路径不在对话文件夹内，或在 `.emerge/` 下 | 与文件工具相同的 `ToolError` | tools/memory.py:79 |
| 图片路径是目录 | 目录下按后缀恰好一张图片就用它（如节点的引用目录）；否则 `<path> holds N images; name the image file itself` | tools/memory.py:80-84 |
| 图片路径不存在 / 后缀不是图片 | `<path> does not exist` / `<path> is not an image (.gif, .jpeg, .jpg, .png, .webp)` | tools/memory.py:85-88 |
| 任一图片不合格 | 什么都不写：先校验全部图片再写 | tools/memory.py:48 |
| 写入成功 | `Written to memory/MEMORY.md:\n<条目>`；文件和目录第一次写时创建 | tools/memory.py:49-50；memory.py:135-137 |
| `search_memory` 的 `limit` ≤ 0 | 当作 1 | tools/memory.py:65 |
| 查询无法解析（只有 FTS5 语法字符，如 `"`） | 存储层返回空 → `No memory entry matches '<q>'.` | emerge/storage/sqlite.py:520-525 |
| 命中 | 每条直接是条目全文（没有范围前缀），其下每张图一行 `    image <path>: <description>` | tools/memory.py:66-72 |
| 别的对话的记忆 | 搜索只查这个对话的库；文件工具到不了别的对话的文件夹 | memory.py:155-163；tools_library/files.py:25-36 |

## 提示词：`prompts/`

| 文件 | 要点 |
|---|---|
| `system.md` | 角色：不亲自解任务，围绕用户目标构建图、一段段画和改，图同时决定分工（谁用哪台本体做什么、谁先谁后）和上下文（谁能看到什么）。和用户：以最新的话为准、简短说明在做什么（用用户的语言）、只问用户才能定的事；可以看本体和观测来做计划，操作交给节点，用户明确要求时才亲自动手。时间：叫醒它的只有用户消息、`[Control channel]` 和要它拿主意的 `[Run notifications]`（图空闲、别的节点还在跑时有节点结束），不叫醒的运行消息（结束、skipped、汇报原文）攒到下次醒来时放进 `[Run notifications]` 一起给，所以一个阶段通常只在图空闲时醒一次；`[Run status ...]` 只是信息（含每个节点的状态），提交后结束这一轮；会话重开怎么读报告。原则：用工具查事实、不编造、读完结果再走下一步、改图一次一个、汇报说具体事实 |
| `graph.md` | 怎么组织图、怎么一段段改。图里有什么：本体互不可见、节点按类型声明参数和结局（有的还声明收什么请求）、启动边（先后、跨本体等待、按结局分叉，AND/OR，只认节点自己的结局，skipped）、连接（两个连着的节点能互发消息，信息只沿连接走，所以连接决定谁能看到什么；两种用途：替别人干活，如 grasp_preview 连着要抓东西的 robot_agent、由后者按需请求，收请求的节点只听连着的节点、主 Agent 不给它发；交接，接手的节点连着前一个，前一个结束前把发现交给它，接手的还没启动消息就等它；写在图文件任一头的 `connected` 里，已结束的节点不能改，连它就写在新节点上）。怎么画一个阶段：先弄清现场（够拆任务、分本体就行，哪个是哪个、确切位置尺寸留给干活的节点）、拆成一个结局说得清的子任务、分配本体并让它们配合（互不妨碍的同时做；够不着或拿不稳的交给另一个，按交接画；空着的本体当眼睛，和干活的同时出发；帮不上的别挡路；同时干活的分开桌面）、无依赖的并行有依赖的连启动边并画好分支（失败后接手的节点连着前一个节点，交接不用主 Agent 传话）、给 Agent 节点写做什么不写怎么做、值得再看一眼的结果后面放 verify 节点、阶段别太长；回 home 只在整个任务最后做一次。怎么改：图只往前长、阶段结束后再续画、失败先看清现场再往前修、交接时接手节点连着失败的节点（看到它怎么结束的、事先连好的还收到它交接的话），把它们不知道的写进接手节点的任务、运行中可加/停/删、和节点沟通、做完结束运行。改图的步骤、文件格式与示例、description 必填、`graph_version` 不动、运行中的图允许什么，都写在 `commit_graph` 的说明里 |
| `memory.md` | 只有一句：这个对话的 MEMORY.md 及其图片就在下面，别的对话看不到、也改不了。何时 `write_memory` / `search_memory`、怎样改条目都写在这两个工具的说明里 |
| `compact.md`（阶段 3，压缩写摘要时用） | 接在当时请求末尾的一段指令，`{keep_steps}` 换成设置值：开头那条消息和最近几步原样保留，其余只剩这份摘要；要模型写给自己接着干活用的交接说明，不继续干活、不调工具；按序保留要做什么（含更正和约束）、做完了什么（带具体值）、没做完什么、已对世界做过的动作、现在的状态、难再查到的事实；单任务 memory 另行原样附上，不要重复 |

## 疑点（待核实）

1. **未知 action 会被当成 stop。** control.py:113-121 的 `else` 分支接住 interrupt/pause/resume 以外的任何字符串，`ControlAction` 只是类型标注、没有运行时校验。实验 e2_control.py：`control("foo")` 停掉了整个运行，`control("Pause", "n1")` 停掉了节点 n1，两者都 `done=True` 并计入意图。
2. **中断落在轮次 task 开跑之前时，消息既不在对话里、也没被删，重开后会"复活"。** `_serve` 取出消息、`hold_pending` 后建 task（agent.py:454-457,461-466）；若同一 tick 内 `interrupt` 先执行，task 在 `run_turn` 运行前被 cancel（control.py:75-79），`start_turn` 从未调用，`pending_inputs` 行保留。实验 e4_agent.py：`submit` 后立即 `control("interrupt")`，History 与库里都没有这条消息、`pending_inputs` 仍有，重开会话后它被当作新消息处理。同类：`Session._pending` 以 `id(message)` 为键，没写入的消息的条目永不清除，对象回收后 id 可能被复用而误删别的 pending 行（session.py:89,164-166,201；未实验）。
3. **给模型的文字里出现不存在的工具名 `reset_graph_file`。** 过期拒绝同时说 "Call reset_graph_file ..." 和 "Call reset_graph ..."（emerge/runtime/mutations.py:347 + tools/graph.py:158）；文件缺失时说 "reset_graph_file writes the current graph"（mutations.py:335）；重开报告说 "reset_graph_file before editing"（emerge/runtime/checkpoint.py:104）。实验 e3_tools.py 已见前两处原文。
4. **图文件被删时各处说法不一。** `commit_graph` 给 `missing_file` 加上 "The file was left exactly as you wrote it; fix it in place"（tools/graph.py:159），且错误里是绝对路径；而 `graph_file_status` 对不存在的文件返回 `has_changes=False`（emerge/runtime/mutations.py:370-371），于是 `run_status`/`show_graph` 说 "same as the running graph"（tools/execution.py:60-64，tools/graph.py:199-204），运行信息说 "matches graph version N"（agent.py:610）。实验 e3_tools.py 已复现。
5. **历史里引用的图片被删后，之后每次请求都失败。** provider 构造请求时读不到图片抛 `ModelError("cannot read image ...")`（emerge/models/base.py:180-190，实验 e5_image.py 离线复现），轮次以 `error` 结束且历史不变，分叉回答也会失败；只有压缩会去掉图片：清旧观测把最近 `keep_steps` 步之前消息里的图换成路径文字，写摘要把它们并进摘要；落在最近几步里的图压缩不碰。可能的触发：`read_file` 把 `memory/asset/...` 图片放进工具结果（tools_library/files.py:68-69），之后编辑 `MEMORY.md` 删掉引用，下一次 `search_memory` 的 `refresh` 删除该文件（memory.py:148-152）。
6. **模型调用失败的一轮既不回滚也不留说明。** `_drive` 只处理取消（loop.py:136-158），`ModelError` 直接成为 task 异常，`_run_turn` 记 `error` 并把会话置 `idle`（agent.py:476-486）；这一轮已写的消息留在 History 与库里，模型下次看不到失败的说明。实验 e4_agent.py：下一次请求出现两条相邻的用户消息（"please do it"、"try again"）。异常路径也不调用 `notify_turn_end`。
7. **`attach` 不是原子的，失败后这个主 Agent 无法再用。** agent.py:325-327 先绑定会话，之后的 `memory.refresh`、`Toolset`（重名抛 `ToolError`，agent.py:346-358）等一旦抛错，`status` 仍是 `detached`，`detach()` 在 agent.py:422-423 直接返回，绑定解不开，此后同一个主 Agent 上 `Session.create/open` 都报 "already serves session"。实验 e6_attach.py：`extra_tools` 里放一个叫 `read_file` 的工具即复现。`Session.open` 在 `resume_run` 抛错时（session.py:115）主 Agent 已 attach 未 start、调用方拿不到 `Session`。通过应用打开对话时影响有限：每个对话新建一个主 Agent，`_open` 失败时把这个对话的 Runtime、客户端和存储都关掉，新建的对话连文件夹一起删（emerge/application.py:222-231），坏掉的主 Agent 随之丢弃。
8. **分叉回答只捕获 `ModelError` 与 `RuntimeControlError`。** 其他异常（如 `runtime.answer` → `answer_ask` 的存储错误）会让 task 静默结束：节点收不到回答、没有 `agent.fork answered`，异常只会以 "Task exception was never retrieved" 出现在日志里（agent.py:480-501,278-281）。
9. **`edit_file` / `write_file` 的副作用与提示。** CRLF 文件被整体改成 LF（tools/files.py:48,57）；非 UTF-8 文件报原始 `UnicodeDecodeError`（tools/files.py:48 未捕获）；目录被说成 "does not exist"（tools/files.py:42-43）；任何名为 `MEMORY.md` 的文件都附带记忆说明（tools/files.py:95）；不检查"先读后改"或读后是否被改。前四项实验 e1_files.py 已复现。
10. **文件工具可以读写本对话其他运行的目录。** 根目录是对话文件夹（tools_library/files.py:25-36），别的对话已经碰不到；但同一个对话里 `runs/<任意运行>/` 包括其 `graph.json` 都可读写，写了别的运行的 `graph.json` 会让它成为"草稿"，Runtime 之后不再覆盖它（emerge/runtime/mutations.py:298-310）。是否有意待确认。
11. **`delete_session` 不检查会话是否正被服务。** 只在有 running/idle/paused 的运行时拒绝（session.py:249-252）；删掉一个正被服务、没有未结束运行的对话，会连它正在用的库一起删，主 Agent 继续写库只会失败并记日志（session.py:243-253,214-217）。
12. **写库失败时用户消息可能两处都不在。** `_write_all` 记日志后跳过失败的写入（session.py:214-217）；若某条用户消息的 `append_message` 失败，紧随其后的 `remove_pending_input` 照样执行，与 session.py:203 注释"任何时刻至少在一处"不符。
13. **等用户批准的调用会挡住中断和关闭。** `TurnControl` 在整个 `wrap_tool_call` 期间（含内层 `Approval` 等 `approver` 回答）都是 `phase="tool"`（control.py:89-94），`interrupt` 在这个阶段不 cancel、只等 task 结束（control.py:75-80）；`close_turn` 只取消 `_inflight` 模型请求（loop.py:125-134），`detach` 随后等 `_turn_over`（agent.py:427-429）。`Approval` 对 `approver` 没有超时（permissions.py:106）。所以 `ask` 模式下一个调用在等用户批准时，`control("interrupt")` 和 `Session.close()` 都要等用户回答才返回；界面如果在关闭前不先答掉（或取消）这次询问，就会卡住。未实验。
