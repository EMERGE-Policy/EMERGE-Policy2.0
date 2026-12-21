# Runtime 核心（阶段 6）

## 概览

| 文件 | 职责 |
|---|---|
| `state.py` | 9 个生命周期状态、合法转换表、每个实例一条的 `NodeRuntimeState` |
| `policies.py` | `StopPolicy`：停止超时 |
| `process.py` | `NodeLaunch`（启动参数）、`NodeProcess`（主进程里的进程句柄）、子进程入口（setup → run → teardown → 结束报告） |
| `bus.py` | 管道两端共用的 `Channel`；主进程里的 `MessageBus`：盖章、写库、把消息送到节点进程或排队、过滤陈旧实例 |
| `context.py` | 子进程里的 `RuntimeNodeContext`，即节点拿到的 `ctx` |
| `supervisor.py` | 按启动边启动、监控、停止、暂停、替换节点进程；判断一条发给节点的消息能不能送（`deliver`），告诉每个节点连着谁（`Peer`）；整份改图 `apply_patch`；接着跑 `continue_run` |

主进程跑 `Supervisor` 和 `MessageBus`（一个分发任务，外加每个节点进程一对管道读写线程）；每个节点实例一个 spawn 子进程，跑 `node_process_main`：`RuntimeNodeContext` 加节点的 `setup/run/teardown`，同样一对管道读写线程。下文"位置"里不带目录的文件都在 `emerge/runtime/` 下。

## 生命周期状态：`state.py`

每个节点实例一条状态记录。只有 supervisor 通过 `NodeRuntimeState.transition` 改状态，非法转换抛 `RuntimeControlError`。

### 状态与集合

| 名称 | 内容 | 位置 |
|---|---|---|
| `LifecycleState` | pending、starting、running、paused、stopping、finished、failed、stopped、skipped | state.py:20-30 |
| `TERMINAL_STATES` | finished、failed、stopped、skipped；取自 `emerge/graph/patch.py:35` | state.py:35 |
| `REPLACEABLE_STATES` | pending、starting、running、paused；取自 `emerge/graph/patch.py:31` | state.py:36 |
| 导入时核对 | patch 里的名字不在枚举中 → `ValueError`；`storage.base.NodeStateName` 与枚举不一致 → `RuntimeError` | state.py:35-38 |
| supervisor 用的集合 | `_PAUSABLE` = {starting, running}；`_STOPPABLE` = {starting, running, paused}；`_INTERRUPTED` = {starting, running, paused} | supervisor.py:46-49 |

### 合法转换（state.py:41-51）

| 当前 | 可以转到 |
|---|---|
| pending | starting、skipped |
| starting | running、paused、stopping、failed、stopped |
| running | paused、stopping、finished、failed、stopped |
| paused | running、stopping、finished、failed、stopped |
| stopping | stopped |
| finished / failed / stopped / skipped | 无 |

### 转换由谁触发、有什么副作用

| 当前状态 | 触发 | 新状态 | 副作用 | 位置 |
|---|---|---|---|---|
| （无记录） | `_register`：start、continue_run（库里没有这一行）、apply_patch 新增或替换、add_node、replace_instance | pending | 写库；当前实例盖章发 `node.state`（previous=None）；清掉空闲标记 | supervisor.py:725-736 |
| pending | `_advance` 判 READY，且不在 `_holding`、不在关闭中，`_launch` 成功 | starting（带 pid） | 起进程（启动参数里带连接名单）、`bus.attach`（交出排队消息）、写库、`node.state` | supervisor.py:774-784, 817-822 |
| pending | `_launch` 抛 `Exception`（类型找不到、spawn 失败等） | starting，紧接 failed | 两条 `node.state`，error=`cannot start: <类型>: <信息>`；嵌套一次 `_advance` | supervisor.py:811-816 |
| pending | `_advance` 判 NEVER | skipped | `node.state` | supervisor.py:769-773 |
| pending | apply_patch 删除节点、单项 `remove_node` | skipped | 此时已不在图中，只写库 + `node.stale` | supervisor.py:463-467, 511-513 |
| pending | 被替换（`_swap_instance`、`replace_instance`） | skipped | 同上（旧实例已不是当前实例） | supervisor.py:692-696, 589-590 |
| starting | READY，实例不在 `_launch_paused` | running | `node.state` | supervisor.py:604-610 |
| starting | READY，实例在 `_launch_paused`（以暂停状态启动） | paused | 移出 `_launch_paused`；`node.state` | supervisor.py:605-608 |
| starting / running | `pause`、`pause_all` | paused | 移出 `_launch_paused`；`node.state`；发 `control pause` | supervisor.py:809-812 |
| paused | `resume`、`resume_all` | running | `node.state`；发 `control resume` | supervisor.py:819-821 |
| starting / running / paused | `stop`、`shutdown`、被替换（都走 `_request_stop`） | stopping | `stop_requested=True`；发 `control stop`；被替换时这已是陈旧记录，只发 `node.stale` | supervisor.py:823-827 |
| starting / running / paused | 进程结束，没被要求停止 | finished / failed / stopped（见 process 一节的结束表） | 写库、`node.state`、作废提问、`_advance` | supervisor.py:852-863 |
| stopping | 进程结束（任何方式，含强杀） | stopped | 同上；陈旧实例只写库 + `node.stale`，不推进 | supervisor.py:865-882 |
| starting / running / paused / stopping，库里读出，已不是当前实例 | `continue_run` | stopped | error=`the session was closed while this replaced instance was <state>`；`node.stale` | supervisor.py:258-263 |
| stopping，库里读出，当前实例 | `continue_run` | stopped | error=`the session was closed while the node was stopping`；`node.state` | supervisor.py:273-277 |
| starting / running / paused，库里读出，当前实例 | `continue_run`，先替换再记 | stopped | error=`... was <state>; a new instance runs instead`；此时已是陈旧实例，只发 `node.stale`；新实例 pending | supervisor.py:296-306 |
| 任意 | 会话关闭中（`_closing`） | 不变 | `_set_state` 直接返回：不写库、不发事件、内存记录也不改，也不发连接名单 | supervisor.py:752-753 |

每次 `_set_state`（会话关闭中除外）最后都调 `_tell_peers()`：连着这个节点、正在跑的节点，算出的连接名单变了（这个节点启动了、结束了）就收到一条 PEERS（supervisor.py:763-765；见 supervisor 一节"连接名单"）。

### `NodeRuntimeState`（state.py:63-105）

| 字段 | 含义 | 约束/默认 |
|---|---|---|
| node_id、instance_id | 逻辑 id、实例 id | 必填 |
| state | 当前状态 | 默认 pending |
| pid | 进程号 | 转换时不给就沿用；不写库（`set_node_state` 没有这个参数），只出现在 `node.state` 里 |
| outcome | 结局名 | 只有 finished 有 |
| reason | 结局理由 | 只在转到 finished 时保留，其余转换都清成 "" |
| error | 最近一次错误 | 转换时给 None 就沿用旧值 |
| changed_at | 最近转换时刻 | `time.time()`；continue_run 装入时用库里的 `updated_at` |
| terminal（属性） | 是否终止 | state ∈ `TERMINAL_STATES` |

`frozen=True, extra="forbid"`：每次转换返回新对象，supervisor 用它替换 `_records[instance_id]`。

### 非法转换与字段规则

| 情况 | 处理 | 位置 |
|---|---|---|
| 目标不在转换表里（含从终止状态出发） | `check_transition` 抛 `RuntimeControlError("illegal node state transition a -> b")`；`_set_state` 不捕获，抛给调用方；若发生在 bus 分发任务里，只记一条日志 | state.py:58-60, 93; bus.py:347-348 |
| 带 outcome 但目标不是 finished | `RuntimeControlError` | state.py:94-95 |
| 正常路径会不会撞上 | 不会：READY 总在 EXIT 之前到（同一管道、同一分发任务），所以没有 starting→finished；被要求停止后一律记 stopped，所以没有 stopping→finished/failed | process.py:183; supervisor.py:854 |

## 停止策略：`policies.py`

只有一个值：从发出停止到强杀的秒数。节点结束后不再启动，所以这里没有重启策略（policies.py:1-5）。

| 项 | 内容 | 位置 |
|---|---|---|
| `StopPolicy.stop_timeout` | 发停止后等进程退出的上限，超过就强杀并记 stopped | policies.py:14-20 |
| 来源 | `StopPolicy.from_config(config.runtime)` → `RuntimeConfig.stop_timeout`，默认 30，须 > 0；`Supervisor(policy=...)` 可覆盖，服务层把自己的 `policy`（默认 None）透传 | policies.py:22-24; `emerge/config.py:125`; supervisor.py:126; service.py:322 |
| 用在哪 | `_await_exit` 的等待上限；强杀后的错误文字 | supervisor.py:831, 866 |
| 不在这里的时间值 | 没收到 EXIT 就断开时等退出码的 1 s 是写死的；`wait_idle` 的 timeout 由调用方给；ctx 里的等待没有超时 | supervisor.py:636; context.py:239-246 |

## 节点进程：`process.py`

supervisor 为每个要启动的实例建一个 `NodeProcess`，用 spawn 起子进程；子进程入口 `node_process_main` 加载节点类、依次跑 setup/run/teardown、发结束报告。报告怎么变成状态由 supervisor 的 `_final_state` 决定，因为只有主进程知道是否请求过停止（process.py:1-8）。

### `NodeLaunch`（process.py:43-71）

| 字段 | 含义 | 约束/默认 |
|---|---|---|
| run_id、node_id、instance_id、node_type | 身份与类型名 | |
| locator | `NodeLocator.to_dict()`：module 型给模块名；file 型给 path、version、digest | 实例固定在这个实现上 |
| params | `thaw(spec.params)` | 子进程里用 `cls.Params.model_validate` 校验；`Params` 为 None 时忽略 |
| description | 主 Agent 写的实例说明 | |
| workspace、session_dir、config | 工作区路径；运行所属对话的文件夹 `<工作区>/sessions/<id>/`（取自 `storage.session_dir`，supervisor.py:805）；`WorkspaceConfig.model_dump(mode="json")` | 子进程用 workspace 还原 `config.workspace`，用 session_dir 定产物目录和图片根目录 |
| peers | 启动这一刻连着的节点，每个是 `Peer.model_dump(mode="json")`，由 supervisor 的 `_peers(node_id)` 算（supervisor.py:803） | 之后的变化走 PEERS 消息 |
| paused | 以暂停状态启动 | 默认 False |

整个对象是 JSON-ready dict（`to_dict` / `from_dict`）；跨进程只传它和管道的一端。

### `NodeProcess`（主进程里的句柄，process.py:72-143）

| 属性/方法 | 含义 | 约束/默认 |
|---|---|---|
| acts_on_environment | 来自 registry entry | 只用于事件标记，不影响状态 |
| stop_requested | supervisor 发过停止 | `_request_stop` 设 True |
| forced | 被强杀过 | `kill()` 设 True |
| exit_report | 子进程 EXIT 的内容 | 没发就是 None |
| exited | `asyncio.Event`：进程已回收、管道已关 | 只在 `reap()` 末尾设 |
| pid、exitcode（属性） | 进程号、退出码 | 进程对象不存在时为 None；pid 进 starting 记录，exitcode 进"意外退出"的错误文字 |
| `start(on_message)` | spawn 上下文建双向 Pipe；在线程里 `process.start()`；关掉父进程手里的子端；建 Channel 并启动 | `process.start()` 失败：关父端，异常抛出 |
| `send(message)` | 交给 Channel 排队 | Channel 不存在或 `exited` 已设 → 静默丢弃 |
| `control(op)` | 发 `{"kind": "control", "op": op}` | |
| `kill()` | forced=True，SIGKILL | 进程对象不存在时只设标记 |
| `join(timeout)` | 在线程里 join | |
| `reap()` | join（无超时）→ 线程里关 Channel → 设 `exited` | supervisor 的 `_reap` 调用 |

### 子进程里的执行顺序

1. `node_process_main`：忽略 SIGINT（终端 Ctrl+C 发给整个进程组，退出由主进程经 bus 决定），`asyncio.run(_serve(...))`（process.py:149-154）。
2. `_serve`：建 Channel（收到的每条交给 `ctx.receive`）→ 建 `RuntimeNodeContext`（校验 config、创建 `artifacts_dir`）→ `_capture_output` 把日志记录、print、warnings 改成经 bus 发的 `node.log` 事件，fd 1/2 改到 `process.log` → 启动管道线程（process.py:161-166）。
3. `_run`：`load_node_class` → `ctx.bind(cls)`（记下结局）→ `cls(Params.model_validate(params))`（process.py:176-178）。
4. `await node.setup(ctx)`，然后发 READY（process.py:182-183）。
5. `value = await node.run(ctx)`，`_classify` 归类（process.py:184-188）。
6. finally：`await node.teardown(ctx)`（出错只记日志）→ `await ctx.aclose()`（关模型客户端）（process.py:195-201）。
7. ctx 收到过停止且 run() 返回了结局：记一条 INFO（process.py:202-203）。
8. 发 EXIT `{result, outcome, reason, error, returned}` → 线程里 `channel.close()`（把排队的发完再关）→ `logging.shutdown()` → `os._exit(0)`，节点留下的线程或执行器任务不会把进程挂住（process.py:163-169）。

### 各种结束方式 → 报告 → 最终状态

"报告"是子进程的 EXIT（process.py:219-223）；"最终状态"由 `_final_state`（supervisor.py:850-874）定：只要主进程发过停止（`process.stop_requested`），一律 stopped（决策记录［阶段 6］停止与"迭代正常结束"的兜底规则）。

| 情况 | 子进程报告 | 没被要求停止 → 状态 | 被要求停止过 → 状态 | 位置 |
|---|---|---|---|---|
| 加载类失败（import 出错、摘要不符、找不到类名），构造节点或 Params 校验失败 | result=failed，error=`<类型>: <信息>`；不发 READY，不跑 setup/teardown，不调 `ctx.aclose` | failed（starting→failed） | stopped，error 取报告 | process.py:173-179 |
| setup() 抛异常 | failed，error | failed；teardown 照跑 | stopped | process.py:182, 191-194 |
| setup() 抛 `StopRequested` | stopped | stopped | stopped | process.py:189-190 |
| run() 返回已声明的 `Outcome` | finished，outcome、reason | finished，记结局与理由 | stopped，结局不记，只写日志（子进程、主进程各一条 INFO） | process.py:209-210, 202-203; supervisor.py:857-864 |
| run() 返回未声明的 `Outcome` | failed，error=`run() returned outcome 'x', which 'T' does not declare [...]`，returned='x'，子进程 WARNING | failed | stopped，error 取报告 | process.py:211-213 |
| run() 返回 None | failed，error=`run() returned without an outcome` | failed | stopped | process.py:214-215 |
| run() 返回其他类型 | failed，error=`run() returned <类型>, not an Outcome` | failed | stopped | process.py:216 |
| run() 抛 `StopRequested`（ctx 阻塞处抛出，或节点自己抛） | stopped，error=None | stopped（error 沿用之前的） | stopped | process.py:189-190; supervisor.py:872-873 |
| run() 抛其他异常，含 `SystemExit`、`KeyboardInterrupt`、`CancelledError`、没接住的 `NodeError`（如 `send_message` 被拒） | failed，error=`<类型>: <信息>`；traceback 作为 ERROR 日志记录进节点日志，也进主进程日志 | failed | stopped，error 照记 | process.py:195-198 |
| teardown() 抛异常（含 BaseException） | 不改 result，`logger.exception` | 不变 | 不变 | process.py:196-200 |
| teardown() 卡住 | EXIT 发不出；没有单独超时 | 一直停在原状态，没有任何计时器 | 到 stop_timeout 强杀，stopped | supervisor.py:829-835 |
| `ctx.aclose()` 抛异常 | 异常逃出 `_run`，没有 EXIT，退出码 1 | failed，`the node process exited unexpectedly (exit code 1)`，原结局丢失（实验 E6，见疑点） | stopped，`... without reporting how` | process.py:201, 163 |
| 建 ctx 或打开 process.log 失败 | 没有 EXIT，退出码 1（traceback 打到原来的 stderr） | failed，带退出码 | stopped | process.py:163-166 |
| 进程崩溃、被外部杀死，没有 EXIT | — | failed，`the node process exited unexpectedly (exit code N)`（SIGKILL 为 -9） | stopped，`the process ended after the stop request without reporting how` | supervisor.py:867-869 |
| 停止超时被强杀 | — | — | stopped，`ended by force <stop_timeout> s after the stop request`；teardown 不跑 | supervisor.py:865-866 |
| 循环节点：`while await ctx.wait_for_run_permission()` 收到停止后返回结局 | finished | — | stopped，结局只写日志 | context.py:361-366 |
| 循环节点：`iter_messages` 因连着的节点都结束了、队列也空了而正常结束，之后返回结局（如 `grasp_preview`） | finished | finished | — | context.py:163-176 |
| 循环节点：循环体只有同步工作加 `wait_for_run_permission()` | 收不到 control（见疑点） | — | 到 stop_timeout 强杀，stopped（实验 E7） | context.py:361-364 |

### `load_node_class`（process.py:226-249）

| 情况 | 处理 |
|---|---|
| file 型，文件当前内容的 sha256 ≠ locator.digest | 执行文件前抛 `NodeError(... no longer holds version ...)` |
| file 型，摘要相符 | 在子进程里新建 `NodeRegistry` 执行 `register_from_file(path, version)` |
| 文件里没有该类型名 | `NodeError(... defines no node class named ...)` |
| 执行后实际内容的摘要 ≠ locator.digest（加载期间文件被改写） | `NodeError(... changed while it was being loaded)` |
| module 型 | `importlib.import_module`，在模块变量里找 `Node` 子类且 `name == node_type`；找不到 → `NodeError` |
| 以上任何异常 | `_run` 报 failed（上表第一行） |

### 输出与日志

| 情况 | 处理 | 位置 |
|---|---|---|
| logging | 根 logger 清空原 handler，只挂 `_BusLogHandler`：INFO 及以上每条记录（带 traceback）作为 `node.log` 事件经 bus 发出，不写文件 | process.py:256-274, 311-314 |
| print | `sys.stdout` 换成 `_PrintLog`：每打印一行，记成 logger `print` 的一条 INFO | process.py:277-297, 310 |
| warnings | `logging.captureWarnings(True)`：成为 logger `py.warnings` 的 WARNING | process.py:315 |
| C 层直接写 fd 1/2、Python 层写 `sys.stderr` | `os.dup2` 到实例目录的 `process.log`（追加、行缓冲），`sys.stderr` 就是这个文件；logging 自己出错也写在这里 | process.py:300-309 |
| `node.log` 事件到了主进程 | 进 trace，`NodeLog` 写进节点日志，TUI 节点视图显示；WARNING 及以上 `EventLog` 另记一条主进程日志（`node <instance_id>: <logger>: <消息>`） | emerge/runtime/transcript.py；emerge/application.py:69-95 |
| 格式化日志记录出错 | 按 logging 的惯例交 `handleError`，写到 `process.log` | process.py:263-268 |

## 消息总线：`bus.py`

`MessageBus` 在主进程里，由 supervisor 在 `start` / `continue_run` 时创建，并通过 `bus.lifecycle = supervisor` 把 READY / EXIT / 断开交回 supervisor；节点发来的 send 也交给 supervisor 的 `deliver`，由它判断能不能送（bus.py:8-12）。它是唯一的盖章者：给发给节点的消息编 seq、盖 `content_time`，要排队的写库，然后才送出和发事件。`Channel` 是管道两端共用的收发器，主进程和子进程各有一个。

### 消息种类（`Kind`，bus.py:67-84）

| Kind | 方向 | 内容 | 处理 | 位置 |
|---|---|---|---|---|
| ready | 节点→bus | — | 交 `on_node_ready`（陈旧实例也交） | bus.py:382-384 |
| report | 节点→bus | text | 盖章、发 `node.report`；不回复 | bus.py:408-418 |
| event | 节点→bus | event（`Event.to_dict()`） | 覆盖 run_id、node_id、instance_id、acts_on_environment；`node.custom` 盖章，其余不盖章原样发。除了节点代码 `emit_event` 和节点里 agent 的事件，运行时自己还发 `node.log`（日志记录） | bus.py:420-436 |
| ask | 节点→bus | req, question | 盖章、`add_ask` 入库、记 `_asks`、发 `node.ask`；答案到了才回 reply | bus.py:438-450 |
| snapshot | 节点→bus | data | `set_node_snapshot` 覆盖写；不盖章、不发事件 | bus.py:452-454 |
| send | 节点→bus | req, to, text, data, refs | 发给连着的节点。交 supervisor 的 `deliver(to, ..., sender=发件进程)`：收件节点已结束、两者没连着、或收件类型收请求而 `data` 过不了 `Request` 校验，抛 `RuntimeControlError`，bus 把原文作为错误 reply 回给节点，节点抛 `NodeError`。能送就由 `MessageBus.deliver` 锁内盖章（sender 是发件节点，seq 按收件实例 +1），发 `node.message`（记在收件方）和 `node.message_sent`（记在发件方，payload 多 `to`），送给收件方的进程，收件实例还没启动就落库排队；再回 reply（盖好章的 `NodeMessage`） | bus.py:456-469 |
| exit | 节点→bus | result, outcome, reason, error, returned | 交 `on_node_exit`（陈旧实例也交） | bus.py:385-387 |
| control | bus→节点 | op：pause / resume / stop | ctx 改 `_paused` / `_stop_requested`；别的 op 忽略 | context.py:124-131 |
| reply | bus→节点 | req, ok, result, error, stop | 完成对应的请求；stop=True 时节点抛 `StopRequested` | context.py:116-119, 259-264 |
| message | bus→节点 | message（`NodeMessage` 的 JSON：主 Agent 发的，或连着的节点发的） | 追加到队列 | context.py:120-121 |
| peers | bus→节点 | peers（`Peer` 的 JSON 列表：现在连着的全部节点） | 整个换掉 `_peers` | context.py:122-123 |
| disconnected | 读线程自己投递 | — | 主进程：交 `on_node_disconnected`；子进程：ctx 不认，只唤醒等待者（不处理主进程断开，决策记录［阶段 6］其他实现细节） | bus.py:128-135; context.py:132 |

辅助函数：`reply(req, result, error, stop)`，ok = error is None（bus.py:87-89）；`peers_message(peers)` 把一组 `Peer` 包成一条 PEERS（bus.py:92-93）。

### 管道与读写线程（`Channel`，bus.py:93-145）

| 情况 | 处理 | 位置 |
|---|---|---|
| `send` | 放进无界 `SimpleQueue`，从不阻塞；写线程按调用顺序发出 | bus.py:115-117, 140-145 |
| 写失败（对端已关：`OSError` / `ValueError`） | 写线程退出，之后排队的都丢弃 | bus.py:143-145 |
| 读到 EOF / `OSError` | 投递一条 disconnected，读线程退出 | bus.py:126-131 |
| 投递时事件循环已关 | 吞掉 `RuntimeError` | bus.py:134-138 |
| `close()` | 放入哨兵 None，等写线程发完，再关连接；会阻塞，调用方都放进 `to_thread` | bus.py:119-123; process.py:142, 165 |
| 读写线程 | daemon 线程；读线程用 `call_soon_threadsafe` 把消息交给事件循环，事件循环从不阻塞在管道上 | bus.py:108-109, 136 |
| EOF 的前提 | 子端的所有副本都关闭：父进程在 spawn 后立即关自己手里的那份子端 | process.py:112-115 |

### 分发与陈旧实例过滤（bus.py:369-406）

| 情况 | 处理 | 位置 |
|---|---|---|
| 入站顺序 | 读线程 → `post` → `_inbox`；一个分发任务按到达顺序逐条 `await _handle` | bus.py:206-208, 369-375 |
| `_handle` 抛 `Exception` | 记日志 `bus could not handle ...`，继续下一条 | bus.py:374-375 |
| ready / exit / disconnected | 交 supervisor，陈旧实例也交：旧实例自己的记录还得结束，由 supervisor 保证不影响下游 | bus.py:380-390 |
| 过程事件（event 里不是 `node.custom` 的：`node.log`、`model.*`、`tool.*`、`agent.message`、`agent.compacted`），发送方不是当前实例 | 照常不盖章转发：它们到不了下游，只进这个旧实例自己的 node.log 和 TUI 的节点转录，所以旧实例的日志能写到它结束为止 | bus.py:392-395 |
| 其余种类，发送方不是当前实例（`graph.is_current`） | 发 `node.stale`（payload `{kind}`）；带 req 的（ask / send）回 `reply(stop=True, error="this instance has been replaced and is stopping")`，节点里抛 `StopRequested`；report / `node.custom` / snapshot 直接丢 | bus.py:396-399 |
| 处理函数抛异常，消息带 req | 回 `reply(error="<类型>: <信息>")`，节点里抛 `NodeError` | bus.py:401-406 |
| 处理函数抛异常，消息不带 req | 再抛给分发任务，记日志 | bus.py:404-405 |
| 未知 kind | `_handlers[kind]` 的 KeyError 在 try 之外 → 只记日志；若带 req，节点等不到回复（ctx 不会发未知种类） | bus.py:400 |
| 陈旧检查只在开始处理时做一次 | send 过了检查、在等 supervisor 锁时替换生效：supervisor 的 `deliver` 只按节点 id 查连接，不再查发件实例，这条照常送出（按代码推断） | bus.py:391, 456-465; supervisor.py:428-434 |
| 生命周期回调和 send 要拿 supervisor 锁 | supervisor 持锁期间（如 `apply_patch` 里 await `on_commit`、`_launch` 起进程），队头若是 ready / exit / disconnected / send，整个 bus 的入站处理都在后面排队 | bus.py:382-390, 459; supervisor.py:416, 619, 630, 637 |

### 盖章：`content_time`

| 项 | 内容 | 位置 |
|---|---|---|
| 取号 | `storage.next_content_time(run_id)`：库里计数器加一并写回，一个事务 | bus.py:262, 298, 335, 410, 435, 440 |
| 锁 | bus 的 `_timeline`（`asyncio.Lock`）：取号 → 写记录（第二个事务）、发事件、送出，都在锁内；所以编号按拿到锁的顺序递增，回调收到事件的顺序与编号一致 | bus.py:184 |
| 为什么是两个事务 | 阶段 5 的 Storage 没有"取号并写入"的合并接口；停在两步之间只会空出一个编号，10-28 用户同意不合并（决策记录［阶段 6］盖章与写存储的事务） | |
| 盖章的 | 当前实例的 `node.state`、`node.report`、`node.custom`、`node.ask`、`node.answer`、`node.message`（和同一条的 `node.message_sent`） | |
| 不盖章的 | 陈旧实例的状态记录与 `node.stale`、非 custom 的节点事件（`model.*`、`tool.*`、`agent.message`、`agent.compacted`、`node.log`）、snapshot | bus.py:248-260, 430-432 |
| 处理途中出错（如 `data` 不是对象，`NodeMessage` 校验失败） | 号已取，空出一个编号；节点收到 `NodeError` | bus.py:297-309 |
| 谁会调用 | 节点来的消息走分发任务（send 经 supervisor 再回到 `MessageBus.deliver`）；supervisor 的状态记录（`record_state`）、主 Agent 的消息与回答由主进程直接调用，同样拿 `_timeline` | bus.py:235-346 |
| 会话重开 | 计数器在库里接着编；每个实例的消息 seq 由 `start()` 从排队表接着编 | bus.py:190-195 |

### 发给节点的消息与提问

| 情况 | 处理 | 位置 |
|---|---|---|
| 能不能送 | 先过 supervisor 的 `deliver`：收件节点已结束 → 拒；主 Agent 发给声明了 `Request` 的类型 → 拒；节点发的，两者没连着 → 拒，收件类型声明了 `Request` 而 `data` 过不了校验 → 拒（见 supervisor 一节"发消息、回答提问、查询"） | supervisor.py:400-444 |
| `MessageBus.deliver(sender, node_id, instance_id, ...)` | 锁内取号；seq = 该实例上一条 + 1；造 `NodeMessage`（sender 是 `main_agent` 或发件节点 id）；发 `node.message`（记在收件方，payload 是整条消息）；节点发的再发一条 `node.message_sent`（记在发件方，payload 多 `to`，同一个 content_time） | bus.py:280-320 |
| 收件实例有进程 | 经管道送达；不写库（只在事件 / trace 里） | bus.py:321-325 |
| 收件实例还没进程（pending，含等旧进程退出的新实例） | `queue_node_message` 落库排队。主 Agent 发的和节点发的一样排队：节点就靠这个把知道的交给还没启动的、连着它的节点 | bus.py:321-323 |
| 实例 attach | 读出该实例没送达的排队消息，按 seq 依次发出，然后全部标记已送达（发出即算） | bus.py:210-217 |
| seq 续编 | `start()` 用库里每个实例的最大 seq（含已送达的） | bus.py:190-195 |
| ask | 锁内盖章、`add_ask` 入库、`_asks[ask_id] = (进程, req)`、发 `node.ask`；节点一直等 reply | bus.py:438-450 |
| answer_ask，提问在等 | 锁内 pop、盖章、`storage.answer_ask`、发 `node.answer`、回 reply `{answer}` | bus.py:328-346 |
| answer_ask，提问不在等（已答、已作废、不存在） | `RuntimeControlError("ask ... is not waiting for an answer")`；服务层先用 `has_ask` 找运行 | bus.py:331-333; service.py 的 `answer` |
| 被替换、还在停的旧实例的提问 | 结束前仍可回答（不看是否当前实例），答案送回旧进程 | bus.py:328-346 |
| 实例结束（会话关闭除外） | `void_asks`：删掉 `_asks` 里这个实例的提问，逐条 `void_ask` 入库；不持锁（并发问题见疑点） | bus.py:348-353; supervisor.py:861 |
| 停止请求之后节点仍调 `ask_main_agent` | ask 照发：入库、发 `node.ask`；节点随即抛 `StopRequested`，结束时作废（实验 E3） | context.py:151-154 |

### 引用（Ref）出处核对

核对在节点进程里的 `send_message` 做，bus 不改写引用，只做 `Ref.model_validate`（决策记录［阶段 6］引用的出处）。

| 情况 | 处理 | 位置 |
|---|---|---|
| refs 里有不是 `Ref` 的对象 | `NodeError` | context.py:190-192 |
| producer 是本节点，producer_instance 是本实例 | 放行；文件夹不限 | context.py:193-198 |
| producer 是本节点，但实例不是本实例（例如替换前旧实例产出的引用） | `NodeError: ref <folder>/<key> names 'x' as producer but not this instance (...)` | context.py:194-198 |
| producer 是别的节点 | 原样放行：转交别人产出的内容 | context.py:194 |
| key 为 `.`、`..` 或含 `/`、`\` | 构造 `Ref` 时就被拒绝 | `emerge/graph/messages.py:87-93` |

## 节点进程内的 ctx：`context.py`

`RuntimeNodeContext`（context.py:78-101）是节点 `setup/run/teardown` 收到的 `ctx`，实现 `emerge/graph/node.py:61-170` 的 `NodeContext` 协议，由 `process._serve` 创建。每个调用都变成发给 bus 的一条消息，或在本地队列上等待；发给它的消息一到就排进队列，连着谁按 bus 最后一次告诉它的（PEERS）为准。所有等待都在子进程的事件循环上，任何消息到达都唤醒全部等待者，各自重查条件（context.py:1-8）。

### 内部状态

| 字段 | 含义 | 约束/默认 |
|---|---|---|
| `_messages` | deque，按到达顺序：主 Agent 发的和连着的节点发的都在这里；`take_messages` 和 `iter_messages` 共用，每条只交一次 | context.py:94 |
| `_peers` | 连着的节点（`Peer` 元组），bus 最后一次告诉它的 | 初值来自 `NodeLaunch.peers`（context.py:95） |
| `_paused`、`_stop_requested` | 由 control 消息改；`_paused` 初值 = `launch.paused` | context.py:96-97 |
| `_requests` | req 号 → future | context.py:99-100 |
| `_signal` | 唤醒全部等待者 | context.py:40-58 |
| `emitter` | `_BusEmitter`，给模型客户端、agent 循环用；`NodeContext` 协议里有它，robot_agent 的 agent 循环就用它发事件 | context.py:61-75 |
| `session_dir` | 所属对话的文件夹，来自 `launch.session_dir`；产物目录、引用目录、模型客户端的图片根目录都从它算 | context.py:85 |
| `artifacts_dir` | 构造时就创建 `<对话文件夹>/runs/<run>/nodes/<node>/<instance>/` | context.py:89 |
| `outcomes` | `bind(cls)` 之后才有值，之前是 () | context.py:91, 103-105 |

### 收到 bus 消息（`receive`，context.py:113-132）

| 消息 | 处理 |
|---|---|
| reply | 按 req 取出 future 并设结果；req 不存在或 future 已完成就忽略 |
| message | 校验成 `NodeMessage` 后追加到队列 |
| peers | 校验成 `Peer` 元组，整个换掉 `_peers` |
| control | pause → `_paused=True`；resume → `_paused=False`；stop → `_stop_requested=True`；其他 op 忽略 |
| disconnected 或其他 | 不处理 |
| 每条消息之后 | `_signal.notify()` 唤醒所有等待者 |

### 等待的通用规则（`_wait`，context.py:239-246）

每一轮按顺序：

1. `_stop_requested` 为真 → 抛 `StopRequested`，即使已经有可交的消息。
2. 查条件：有结果就返回。
3. 否则在 `_signal` 上等；任何消息到达都会唤醒，再从第 1 步查起。

用它等的只有 `ask_main_agent`（等回答）和 `iter_messages`（等下一条，或等到可以结束）。`send_message` 等回复不走 `_wait`，直接 await 那个 future（context.py:255-256）。

| 情况 | 结果 |
|---|---|
| 超时 | 没有：一直等，直到条件满足或停止 |
| 消息在"查条件"和"开始等"之间到达 | 不会漏：两步之间没有 await，回调只能在开始等之后运行 |
| 节点自己用 `asyncio.wait_for` 取消了等待 | finally 移除等待者（context.py:56-58） |

`StopRequested` 是 `BaseException`，节点里的 `except Exception` 接不住它，不会把停止变成普通错误继续跑（`emerge/exceptions.py:45-51`）。

### 方法一览

| 方法 | 行为 | 异常/返回 | 停止请求之后 |
|---|---|---|---|
| `report_to_main_agent(text)` | 发 report（`str(text)`），不等回复 | 无 | 照常发 |
| `emit_event(event)` | dict → `node.custom`，payload 就是这个 dict；`Event` → 只接受 `NODE_EVENT_TYPES`，重建为只有 type 和 payload 的 Event | 类型不允许或 payload 不可序列化 → `NodeError` | 照常发 |
| `ask_main_agent(question)` | 发 ask，等 reply，返回答案字符串 | 被替换 → `StopRequested`；bus 回错 → `NodeError` | ask 先发出，再抛 `StopRequested` |
| `take_messages()` | 取走队列里全部，返回元组 | 空就是 () | 照常 |
| `iter_messages()` | 逐条取队列里的下一条，与 take 共用队列，每条只交一次；队列空了、而 `_peers` 里每个都是 `ended`，就正常结束。没有连着的节点时（`_peers` 为空）这个条件也成立，队列一空就结束（见疑点 11） | 异步生成器 | 阻塞处抛 `StopRequested`（队列里有消息也一样） |
| `peers()` | 返回 `_peers`，不通信 | — | 照常 |
| `send_message(to, *, text, data, refs)` | 核对引用出处（自己产出的要是本实例的，文件夹不限）、data 可 JSON 化，发 send 等回复，返回盖好章的 `NodeMessage` | supervisor 拒绝（没连着、对方已结束、请求不合格，原文转回）、引用不合规、data 不可序列化或不是对象 → `NodeError`；实例已被替换 → `StopRequested` | 照常可用；等回复时不看停止 |
| `set_status_snapshot(data)` | 发 snapshot，库里覆盖写 | 不可序列化 → `NodeError` | 照常 |
| `ref_dir(ref)` | 算出 `runs/<run>/nodes/<producer>/<producer_instance>/<folder>/<key>/` | 只算路径，不创建目录（`emerge/storage/artifacts.py` 的 `ref_dir`） | — |
| `wait_for_run_permission()` | 没暂停：立即返回 True，不让出事件循环；暂停中：在 `_signal` 上等 | 不抛异常 | 返回 False |
| `get_model_client()` | 第一次调用时用 `ctx.emitter` 建客户端（延迟导入 provider SDK） | | |
| `aclose()` | 关模型客户端；由 process 在 teardown 之后调用 | 抛错的后果见疑点 | |

### 停止请求时阻塞中的调用怎么返回

| 阻塞位置 | 收到 control stop 之后 | 位置 |
|---|---|---|
| `iter_messages`、`ask_main_agent` | 被唤醒，下一轮第 1 步抛 `StopRequested` | context.py:239-246 |
| `wait_for_run_permission`（暂停中） | 返回 False | context.py:218-223 |
| `send_message` 在等回复 | 不被打断，回复到了照常返回；实例已被替换时回复带 stop，抛 `StopRequested` | context.py:199-208, 255-264 |
| 节点自己的 `asyncio.sleep`、外部 I/O | 不被打断；下次调用 ctx 的阻塞方法或 `wait_for_run_permission` 才生效；否则到 stop_timeout 被强杀 | |
| 节点在事件循环里做同步工作 | `receive` 根本没机会运行，标志不会被设，到 stop_timeout 被强杀（实验 E7） | |

## 监管者：`supervisor.py`

`Supervisor` 是服务层使用的执行入口：`service.start_run` 调 `start`，`mutations.apply` 调 `apply_patch`，`checkpoint.close` / `resume` 调 `shutdown(closing=True)` / `continue_run`，结束运行（`end_run`、不带节点的 stop）调 `shutdown()`，节点级控制调 `stop` / `pause` / `resume` / `deliver` / `answer_ask`。它同时实现 bus 的 `LifecycleHandler`（bus.py:151-169）：READY / EXIT / 断开三个回调，加上节点发来的消息走的 `deliver`。

### 内部状态（supervisor.py:118-157）

| 字段 | 含义 |
|---|---|
| 构造参数 | storage（运行记录须已存在）、callbacks、config、registry（默认当前活动 registry）、policy（默认来自配置）、on_idle |
| `_graph` | 当前图；`_set_graph` 同时改 `bus.graph`，路由与陈旧判断都看它 |
| `_records` | instance_id → `NodeRuntimeState`；本次运行所有实例，旧实例保留 |
| `_acts_on_environment` | instance_id → 是否作用于环境；找不到 registry entry 记 False |
| `_processes` | 已启动、还没回收的进程，instance_id → `NodeProcess` |
| `_holding` | 新实例要等旧进程退出才能启动的节点 id |
| `_run_paused` | 整个运行暂停中 |
| `_start_paused` | 运行没暂停、但这些实例要以暂停状态启动 |
| `_launch_paused` | 以暂停状态启动、还没被放行的实例 |
| `_told_peers` | instance_id → 上次告诉这个实例的连接名单（`Peer` 元组）；`_tell_peers()` 只给名单变了的进程发 PEERS |
| `_ops` | supervisor 锁（`asyncio.Lock`） |
| `_idle` | 空闲标记（`asyncio.Event`） |
| `_shutting_down`、`_closing` | 关闭中；会话关闭（什么都不记） |
| `_tasks` | 后台任务：回收进程、等旧进程退出、协程形式的 on_idle |

### 返回结构

| 结构 | 字段 | 含义 |
|---|---|---|
| `NodeFate` | started / waiting / never / after_old_instance | 提交前还没启动的节点现在的去向；启动失败（failed）也算 started（supervisor.py:717-723） |
| `PatchExecution` | old, new, diff, fates, held | `new is old` 表示什么都没变；held = 在等旧进程退出的节点 |
| `RerunNode` | node_id, old_instance_id, new_instance_id, was, started_paused | started_paused = 运行暂停，或关闭前是 paused |
| `ContinueExecution` | graph, kept, rerun, stopped, fates | fates 不含重跑的节点 |

### 锁、任务与并发

| 机制 | 规则 | 位置 |
|---|---|---|
| `_ops` | 改状态的公共方法和 bus 的生命周期回调都在锁内；`stop`、`replace_instance`、`shutdown` 在等进程退出之前出锁，否则 EXIT 的处理拿不到锁 | supervisor.py:328-336, 591-595, 425-431 |
| 加锁顺序 | `_ops` → bus `_timeline`；bus 处理节点消息只拿 `_timeline`，没有反向的 | |
| 后台任务 | `_spawn` 用 `ensure_future` 放进 `_tasks`，完成后自动移除；`shutdown` 只 gather 调用那一刻的任务 | supervisor.py:911-914, 432 |
| on_idle | 同步函数在 `_check_idle` 里直接调用（经 `_advance` 时在锁内）；返回协程的放进后台任务，不在锁内 | supervisor.py:900-903 |
| 不加锁的查询 | `graph`、`state`、`states`、`instance_states`、`idle`、`run_paused`、`ended_outcomes` | supervisor.py:155-186 |
| `bus` 属性 | 还没 start → `RuntimeControlError("the supervisor has not started a run")` | supervisor.py:159-163 |

### 启动：`start` → `_advance` → `_launch`

| 情况 | 处理 | 位置 |
|---|---|---|
| 同一个 supervisor 第二次 start 或 continue_run | `RuntimeControlError("this supervisor has already started a run")` | supervisor.py:199-200, 232-233 |
| start 流程 | 建 bus、`bus.start()`（seq 续编、起分发任务）；锁内切图、逐个登记 pending、`_advance` 一次 | supervisor.py:203-216 |
| 空图 | 没有记录，永远不算空闲，不发空闲通知 | supervisor.py:894 |
| `_advance` 第一轮 | `start_status(图, 已结束节点 → 结局)`；pending 且 NEVER 的 → skipped；"不可能启动"沿启动边的传递在 `start_status` 内部完成 | supervisor.py:769-773; `emerge/graph/graph.py:292-330` |
| `_advance` 第二轮 | 不在关闭中时，对 pending、READY、不在 `_holding` 的逐个 `_launch`；每个都重新查状态，因为启动失败会嵌套推进 | supervisor.py:759-769 |
| 启动边规则 | 没有启动边 → READY；某条边上每个来源都以要求的结局结束（outcome=None 表示任意已声明结局）→ READY；来源以别的结局或无结局（failed / stopped / skipped）结束、来源不在图中或不可能启动 → 这条边不可能触发；所有边都不可能 → NEVER；其余 WAITING | `emerge/graph/graph.py:336-377` |
| 已经启动过的节点 | 不会再启动：只 launch pending 的 | supervisor.py:765 |
| `_launch` 判断暂停 | `_run_paused` 或实例在 `_start_paused` → paused=True，并从 `_start_paused` 移除 | supervisor.py:776-777 |
| `_launch` 正常 | `registry.require_entry` → `NodeLaunch`（连接名单 `_peers(node_id)`）→ `NodeProcess.start(bus.post)` → 记入 `_processes`，这份连接名单记进 `_told_peers`（暂停的另记 `_launch_paused`）→ `bus.attach`（交出排队消息）→ starting(pid) | supervisor.py:793-822 |
| `_launch` 抛 `Exception` | starting → failed（`cannot start: ...`）→ 嵌套一次 `_advance` | supervisor.py:811-816 |
| 调用 `_advance` 的地方 | start、continue_run、apply_patch、add_node、remove_node、update_start_edges、update_graph、replace_instance、`_start_after_exit`、`_finish`（当前实例结束）、`_launch`（启动失败） | supervisor.py:216, 323, 517, 539, 553, 564, 571, 613, 725, 863, 815 |

### 监控进程结束

| 情况 | 处理 | 位置 |
|---|---|---|
| READY，状态 starting | 在 `_launch_paused` → paused；否则 → running | supervisor.py:602-610 |
| READY，状态不是 starting（已被暂停、停止、替换） | 忽略 | supervisor.py:604 |
| EXIT | 锁外存 `exit_report`，锁内 `_finish` | supervisor.py:612-615 |
| disconnected，没收到 EXIT | 先 `join(1.0)` 拿退出码（这期间分发任务在等）；锁内 `bus.detach` + `_finish`；后台 `_reap` | supervisor.py:617-624 |
| disconnected，已收到 EXIT | detach；`_finish` 因记录已终止直接返回；后台 `_reap` | supervisor.py:621-624 |
| `_finish`，会话关闭中 | 什么都不记 | supervisor.py:839-840 |
| `_finish`，记录已终止 | 直接返回：每个实例只记一次 | supervisor.py:842-843 |
| `_finish`，其余 | `_final_state` → `_set_state`（连着它的在跑节点随之收到新名单）→ `void_asks` → 若仍是当前实例：`_advance` | supervisor.py:859-863 |
| `_reap` | `process.reap()`（join、关管道、设 exited）→ 从 `_processes` 删（是同一对象才删）→ `_check_idle` | supervisor.py:905-909 |
| 节点进程 fork 出的子进程还拿着管道 | 主进程收不到 EOF，`exited` 要等那个子进程退出（实验 E5，见疑点） | |

### 停止流程：`stop(node_id)`

1. 锁内：节点不在图 → `RuntimeControlError`；当前实例已终止 → 直接返回记录；pending → `RuntimeControlError("... has not started; remove it instead of stopping it")`（supervisor.py:328-333）。
2. `_request_stop`：`stop_requested=True`；状态在 starting / running / paused → stopping（写库、`node.state`）；已是 stopping 不再转；发 `control stop`（supervisor.py:823-827）。
3. 出锁，`_await_exit`：等 `exited`，最多 `policy.stop_timeout` 秒（supervisor.py:829-831）。
4. 超时：`kill()`（forced=True，SIGKILL），然后不限时等 `exited`（supervisor.py:832-835）。
5. 子进程：阻塞处抛 `StopRequested`，或 `wait_for_run_permission()` 返回 False → run 结束 → teardown → EXIT → 退出；被强杀则什么都不发。
6. 主进程：EXIT → `_finish` 记 stopped；disconnected → `_reap` 设 `exited`，第 3 或第 4 步返回。
7. 返回这个实例的记录（此时已是 stopped）（supervisor.py:337）。

| 情况 | 处理 | 位置 |
|---|---|---|
| 对同一节点并发两次 stop | 第二次看到 stopping，只重发 `control stop`；两次各自等、各自可能强杀（kill 可重复） | supervisor.py:825-827 |
| stop 与节点自己结束赛跑：EXIT 已发出、还没处理时 stop 先拿到锁 | 记 stopped，返回的结局只写日志（兜底规则） | supervisor.py:854-864 |
| 刚提交替换，马上 stop 同一节点 | 当前实例是还没启动的新实例 → `RuntimeControlError`（pending） | supervisor.py:332-333 |
| `stop_all()` | 不在锁内取出 starting / running / paused 的节点，并发 `stop`；pending 节点不管；服务层不调用它 | supervisor.py:378-380 |

### 暂停与恢复

暂停只在节点的 `wait_for_run_permission()` 处生效，正在做的事不会被打断（supervisor.py:340；决策记录［阶段 7］整个运行暂停）。

| 调用 | 当前实例状态 | 处理 | 位置 |
|---|---|---|---|
| `pause(node)` | paused | 不做事，返回记录 | supervisor.py:343 |
| `pause(node)` | starting / running | `_pause`：移出 `_launch_paused`、→ paused、发 `control pause` | supervisor.py:344-346, 809-812 |
| `pause(node)` | pending / stopping / 终止 | `RuntimeControlError("... only a starting or running node can be paused")` | supervisor.py:344-345 |
| `resume(node)` | paused | `_resume`：→ running、发 `control resume`；不看 READY 到没到（见疑点） | supervisor.py:352-353, 819-821 |
| `resume(node)` | starting，且在 `_launch_paused` | `_release_paused_launch`：移出、发 `control resume`；状态保持 starting，READY 后 → running | supervisor.py:356-357, 814-817 |
| `resume(node)` | running，或 starting 但不在 `_launch_paused` | 不做事，返回记录 | supervisor.py:358 |
| `resume(node)` | pending / stopping / 终止 | `RuntimeControlError("... only a paused node can be resumed")` | supervisor.py:354-355 |
| `pause_all()` | — | `_run_paused=True`；starting / running 的逐个 `_pause`，其余跳过；之后启动的节点都以暂停状态启动 | supervisor.py:360-366 |
| `resume_all()` | — | `_run_paused=False`；清空 `_start_paused`；paused 的（含单独暂停的）→ `_resume`；`_launch_paused` 里的 → 放行；其余跳过 | supervisor.py:368-376 |
| 以暂停状态启动 | `_run_paused`，或实例在 `_start_paused` | `NodeLaunch.paused=True`，实例记入 `_launch_paused`；ctx 的 `_paused` 初值为 True，setup 照常做，`wait_for_run_permission` 第一次就停住 | supervisor.py:776-777, 793, 804-805; context.py:147 |
| 谁进 `_start_paused` | 被替换时旧实例 paused（或以暂停启动、还没 ready）；continue_run 时关闭前是 paused | | supervisor.py:697-698, 305-306 |
| 运行暂停写库 | — | 不在这里：服务层 `RunHandle.set_paused` 写 `runs.paused` | service.py:233; run.py:110-114 |

### 发消息、回答提问、查询

| 方法 | 情况 | 处理 | 位置 |
|---|---|---|---|
| `deliver` / `send_to_node` | 节点不在图 | `RuntimeControlError("no node ... in the graph")` | supervisor.py:686-690 |
| | 当前实例已终止 | `RuntimeControlError("node ... is <state>; the message was not delivered")` | supervisor.py:417-419 |
| | 主 Agent 发（`sender=None`），收件类型声明了 `Request`（收连着的节点的请求） | `RuntimeControlError("node ... takes requests from the nodes connected to it, not messages from you; the message was not delivered")` | supervisor.py:422-427 |
| | 节点发（`sender` 是发件进程），两者没连着（`graph.peers_of(发件节点)` 里没有收件节点） | `RuntimeControlError("node 'b' is not connected to 'a'; the nodes connected to it: [...]")` | supervisor.py:428-434 |
| | 节点发，收件类型声明了 `Request`，`data`（没给按 `{}`）过不了 `Request.model_validate` | `RuntimeControlError("node ... takes requests, and this data is not one: <loc>: <msg>; ...")` | supervisor.py:435-444 |
| | 当前实例有进程（含 stopping） | 经 bus 送达；queued=False | supervisor.py:445-454 |
| | 当前实例还没进程（pending、等旧进程退出） | 落库排队，实例启动时交出；queued=True。节点发的也一样：发给还没启动的、连着的节点的消息等它启动 | supervisor.py:445; bus.py:321-323 |
| | 与 `_launch` 里的 attach 同时发生 | 都在锁内，不会交错，排队消息与直发消息的顺序不乱 | supervisor.py:416, 821 |
| | 返回 | (当前实例记录, `NodeMessage`, 是否排队)；`send_to_node` 只返回消息 | supervisor.py:388-455 |
| `answer_ask` | — | 直接调 `bus.answer_ask`，不拿 supervisor 锁 | supervisor.py:457-458 |
| `status_snapshot(node)` | — | 读当前实例的快照；替换后新实例还没写过 → None | supervisor.py:197-199 |
| `wait_idle(timeout)` | 超时 | `TimeoutError` | supervisor.py:194-195 |
| `state(node)` | 节点不在图或没有记录 | None | supervisor.py:183-185 |

主 Agent 发的消息只查"没结束"和"不收请求"，不看连接：它可以给图里任何没结束、不收请求的节点发。节点发的消息不管收件方声明没声明 `Request`，都要两者连着。

### 连接名单：`_peers`、`_tell_peers`（supervisor.py:644-680）

每个在跑的节点都知道连着谁（`Peer`）：启动时随 `NodeLaunch.peers` 带上，之后名单一变就收到一条 PEERS（supervisor.py:9-12）。

| 项 | 内容 | 位置 |
|---|---|---|
| `_peers(node_id)` | 按 `graph.peers_of(node_id)` 的顺序，每个连着的节点造一条 `Peer`：类型、主 Agent 写的描述、`request`（按实例固定的版本查注册表的 `request_schema`）、`state`（还没有记录或 pending → `pending`；已终止 → `ended`；其余，含 starting、paused、stopping → `running`）、已结束的 `outcome` 和 `reason`（理由为空时取 error） | supervisor.py:649-671 |
| `_tell_peers()` | 对当前图的每个节点：当前实例有进程（`bus.current_process`），且算出的名单和上次告诉它的（`_told_peers[instance_id]`）不同，就发 PEERS 并记下 | supervisor.py:673-680 |
| 什么时候调 | 每次 `_set_graph`（启动、接着跑、提交、单项改图、替换），每次 `_set_state`（会话关闭中 `_set_state` 直接返回，不调） | supervisor.py:644-647, 763-765 |
| 名单因什么变 | 连接加了、删了；连着的节点启动（pending → running）、结束（→ ended，带结局和理由）；被替换成新实例（又是 pending，类型、描述可能变了）；描述改了 | |
| 和消息的先后 | 都在 supervisor 锁内、切图或改状态后立刻发出，之后按新图、新状态送来的消息走同一条管道，一定排在 PEERS 后面 | supervisor.py:9-12 |
| 节点里怎么用 | ctx 整个换掉 `_peers`（context.py:122-123）；`iter_messages` 看它判断是否结束；robot_agent 在边界上比对名单，变了就往对话里插一条 `[Connected to you]` 说明 | context.py:163-176；`emerge/nodes/robot_agent/agent.py:125-151` |

### 整份改图：`apply_patch(patch, *, on_commit=None)`

1. 拿锁；关闭中 → `RuntimeControlError("the run is shutting down; the graph can no longer change")`（supervisor.py:491-493）。
2. 用此刻各当前实例的状态调用 `apply_graph_patch(旧图, patch, registry, states=...)`；任何一处不合法抛 `GraphValidationError`，图、记录、进程都不变（supervisor.py:494-496）。
3. 空 patch → `new is old` → 返回 `PatchExecution(old, old, GraphDiff())`（supervisor.py:497-498; `emerge/graph/patch.py:162-163`）。
4. `diff_graphs`；给了 `on_commit` 就在锁内 await（mutations 用它存图、发 `graph.patched`，所以存图和事件都在执行之前）（supervisor.py:499-501）。
5. `_set_graph(new)`：从这一刻起，被替换的旧实例发来的都算陈旧，按节点 id 路由的消息都发往新图里的当前实例（supervisor.py:502）。它最后调 `_tell_peers()`：给连接名单变了的每个在跑的进程发一条 PEERS（连接加了、删了，连着的节点被替换、被删或描述变了）。
6. 被删除的节点（只可能是 pending）在自己的实例名下记 skipped，是陈旧记录，只有 `node.stale`（supervisor.py:503-507）。
7. 每个被替换的节点走 `_swap_instance`（见下一节）；要等旧进程的记进 `held`（supervisor.py:508-511）。
8. 登记全部新增节点（supervisor.py:512-515）。
9. 记下此刻 pending 的节点，统一 `_advance` 一次，返回 `PatchExecution(old, new, diff, fates, held)`（supervisor.py:516-524）。

| 情况 | 处理 | 位置 |
|---|---|---|
| `on_commit` 抛异常 | 还没切图，图和进程不变；异常抛给调用方（mutations 只接 `GraphValidationError`）；on_commit 自己已写的内容不回滚 | supervisor.py:500-501; mutations.py:192-195 |
| 只改了 modified 字段（pending 节点的参数或启动边、描述） | 不单独处理：切图后 `_advance` 用新启动边判断；pending 节点启动时用新参数；描述变了，连着它的在跑节点收到新名单 | supervisor.py:502, 517 |
| 改运行中节点的参数 | 阶段 4 已把它变成替换 | `emerge/graph/patch.py:257-263` |
| 替换 stopping 或已结束的节点 | `apply_graph_patch` 拒绝 | `emerge/graph/patch.py:292-299` |
| 删除不是 pending 的节点 | `apply_graph_patch` 拒绝 | `emerge/graph/patch.py:217-224` |
| 只改了连接（加、删） | 不起停任何进程：两头里在跑的各收到新名单，从此能（或不能）互发消息；已经送到的消息不收回 | supervisor.py:644-647, 673-680 |
| 没涉及的节点 | 进程和实例都不动 | |

### 替换与陈旧实例

| 情况 | 处理 | 位置 |
|---|---|---|
| apply_patch 替换 pending 节点 | 登记新实例（pending）；旧实例记 skipped（陈旧，`node.stale`） | supervisor.py:691-696 |
| apply_patch 替换在跑的节点（starting / running / paused） | 登记新实例；旧实例 paused 或以暂停启动还没 ready → 新实例进 `_start_paused`；节点进 `_holding`；`_request_stop`（旧实例 stopping，陈旧记录）；起后台 `_start_after_exit`；进 `held` | supervisor.py:691, 697-702 |
| 旧进程已退出（`exited` 已设）时被替换 | 代码按 pending 处理记 skipped；实际不会出现：`exited` 只在 `_finish` 之后设，那时旧记录已终止，替换先被 `apply_graph_patch` 拒绝 | supervisor.py:693-696 |
| 旧进程退出（含超时强杀） | `_start_after_exit`：锁内移出 `_holding` 并 `_advance`，新实例按启动边启动 | supervisor.py:704-712 |
| 为什么要等 | 不让同一节点有两个进程同时作用于环境（决策记录［阶段 6］替换与陈旧实例） | |
| 旧进程还在停，又提交替换同一节点 | 当前实例是 pending 的新实例 → 只换登记，它记 skipped；`_holding` 保留到最早那个旧进程退出 | supervisor.py:692-696, 711 |
| 旧进程还在停，节点被删、之后又以同一 id 加回 | 新加的节点同样要等那个旧进程退出（`_holding` 按节点 id） | supervisor.py:767 |
| 旧实例发 ask / send | bus 回 `reply(stop=True)` → 节点里 `StopRequested`；发 `node.stale` | bus.py:396-398 |
| 旧实例发 report / `node.custom` / snapshot | 丢弃，发 `node.stale` | bus.py:396 |
| 旧实例发 log 和 agent 的过程事件 | 照常不盖章转发，只进它自己的日志 | bus.py:392-395 |
| 旧实例 READY | 状态已是 stopping，忽略 | supervisor.py:604 |
| 旧实例 EXIT / disconnected | `_finish` 记 stopped（`stop_requested`）；写库 + `node.stale(kind=state)`；作废提问；不 `_advance` | supervisor.py:852-863; bus.py:248-260 |
| 连着被替换节点的节点 | 连接按逻辑 id 保留；在跑的收到新名单，里面这个节点是 pending 的新实例（类型、描述可能变了），之后发给它的消息排队等新实例 | supervisor.py:649-671 |
| 旧实例没取走的消息（主 Agent 发的、连着的节点发的） | 不转给新实例 | |
| 替换后发给该节点的消息 | 新实例还没进程 → 落库排队，启动时交出 | bus.py:321-323 |

### 接着跑：`continue_run(graph, run_id, stored, *, paused=False, on_commit=None)`

1. 已 start 过 → `RuntimeControlError`；建 bus 并启动（排队消息的 seq 从库里续编）（supervisor.py:238-244）。
2. 锁内：`_run_paused = paused`；切到存储里的图（supervisor.py:239-241）。
3. 把 `stored` 里每个实例的行原样装进 `_records`，不写库；pid 不恢复，changed_at = updated_at；`acts_on_environment` 标记按"当前图的 spec + 替换历史里旧实例的 type/code"查 registry（supervisor.py:243-257）。
4. 不是当前实例、却还在 starting / running / paused / stopping 的（关闭时替换还在等旧进程）→ stopped（supervisor.py:258-263）。
5. 遍历当前图的节点：库里没有这一行 → 登记 pending；已终止 → 进 kept，记录不改写；stopping → stopped（当前实例，发 `node.state`），进 stopped 列表；starting / running / paused → 收进 interrupted；pending → 不动（supervisor.py:267-279）。
6. 有 interrupted：用只含 `replace_node`（code 沿用旧实例固定的版本）的 patch 得到新图（版本 +1，实例 id `<node>@v<新版本>`，替换历史有记录）→ `on_commit` → 切图 → 旧实例记 stopped（已是陈旧，只发 `node.stale`）→ 登记新实例 → 关闭前是 paused 的进 `_start_paused`（supervisor.py:281-315）。
7. 记下 pending 节点，`_advance` 一次，返回 `ContinueExecution`；fates 去掉重跑的节点（supervisor.py:316-324）。

| 情况 | 处理 | 位置 |
|---|---|---|
| 已结束节点的结局 | 照样参与启动边判断；连着它的节点从名单里看到它已结束（`ended`，带结局） | supervisor.py:695-697, 649-671 |
| 重跑的节点 | 新实例从头跑；旧实例不触发启动边 | supervisor.py:862 |
| paused=True | 运行继续暂停，之后启动的节点都以暂停状态启动 | supervisor.py:240, 776 |
| 关闭时没答的提问 | 不在这里处理：`checkpoint.resume` 调用前已全部作废 | checkpoint.py:131-132 |
| `apply_graph_patch` 或 `on_commit` 抛错 | 第 4、5 步已写的 stopped 留在库里，bus 已启动；异常抛给调用方 | supervisor.py:258-277, 291-294 |

### 单项改图方法（阶段 6 保留，服务层不调用）

它们每次接收整张新图，只适合一次改一处；一次提交多处改动要走 `apply_patch`（决策记录［阶段 7］supervisor 的两个新入口）。它们和 `apply_patch` 一样经 `_set_graph` 切图，所以连接名单的变化同样推给在跑的节点。

| 方法 | 前提（不满足抛 `RuntimeControlError`） | 做什么 | 与 apply_patch 的差别 | 位置 |
|---|---|---|---|---|
| `add_node(graph, node_id)` | node_id 在新图、不在旧图 | 切图、登记、返回当时的 `start_status`、`_advance` | 只登记这一个节点，不比对 diff | supervisor.py:526-540 |
| `remove_node(graph, node_id)` | 当前实例 pending；新图不含它 | 切图、记 skipped、`_advance` | | supervisor.py:542-553 |
| `update_start_edges(graph, node_id)` | — | 切图、返回 verdict（节点已结束或不在图 → None）、`_advance` | | supervisor.py:555-565 |
| `update_graph(graph)` | — | 切图、`_advance` | | supervisor.py:567-571 |
| `replace_instance(node_id, new_spec, *, graph=None)` | 当前状态可替换；new_spec 同 id、新实例 id；给了 graph 就必须含 new_spec | 锁内切图（没给 graph 就在当前图里换掉这个 spec，版本和替换历史不变）、登记新实例；旧进程在 → `_holding` + 停止，否则旧实例记 skipped；出锁等旧进程退出（超时强杀）；再锁内 `_advance`，返回新实例记录 | 等旧进程退出才返回；新实例不继承暂停 | supervisor.py:573-614 |

### 关闭：`shutdown(*, closing=False)`

| 步骤 / 情况 | closing=False（结束运行） | closing=True（关闭会话） | 位置 |
|---|---|---|---|
| 没 start 过 | 直接返回 | 同左 | supervisor.py:423-424 |
| 锁内 | `_shutting_down=True`；对每个未退出的进程 `_request_stop`（stopping，写库、发事件） | 同样发 stop，但 `_set_state` 什么都不记 | supervisor.py:425-430 |
| 出锁 | 并发等全部退出，超时强杀 | 同左 | supervisor.py:431 |
| 进程结束时 | 照常记 stopped、作废提问、`_advance`：不再启动任何节点，但启动边已不可能的 pending 节点照样记 skipped（实验 E1，见疑点） | 什么都不记：库里保持关闭前的状态，不触发启动边、不发连接名单、不作废提问 | supervisor.py:774, 769-773, 854-855 |
| 收尾 | gather 当时的后台任务，`bus.close()`（处理完已到达的消息再停） | 同左 | supervisor.py:432-433 |
| 之后 apply_patch | `RuntimeControlError` | 同左 | supervisor.py:449-450 |
| 空闲通知 | 关闭中不发 | 同左 | supervisor.py:890-891 |
| 再调一次 | 没有未退出的进程；gather 任务，bus 已关则 `close()` 无事 | 同左 | supervisor.py:428; bus.py:191-196 |

### 空闲（`_check_idle`，supervisor.py:887-903）

| 情况 | 处理 | 位置 |
|---|---|---|
| 关闭中 | 不改空闲标记 | supervisor.py:890-891 |
| 图为空；或有当前实例没终止；或 `_processes` 里有进程没退出（含还在停的旧实例） | 清空闲标记 | supervisor.py:892-896 |
| 条件满足，原本不空闲 | 设空闲，调 `on_idle`；之后每次重新进入空闲各调一次 | supervisor.py:897-903 |
| 已经空闲 | 不重复调用 | supervisor.py:897-898 |
| 登记任何新实例 | 清空闲标记 | supervisor.py:736 |
| 在哪里检查 | `_advance` 末尾、`_reap` 末尾 | supervisor.py:770, 909 |

### 写进存储的内容（经 bus）

| 写入 | 时机 | 位置 |
|---|---|---|
| `set_node_state`（每个实例一行） | 每次 `_register`、`_set_state`，当前实例和陈旧实例都写；会话关闭中不写 | bus.py:246-252, 493-502 |
| `next_content_time` | 每次盖章 | 见盖章表 |
| `queue_node_message` / `mark_node_messages_delivered` | 给没进程的实例发消息（主 Agent 发的或节点发的）/ 实例 attach | bus.py:323, 217 |
| `add_ask` / `answer_ask` / `void_ask` | 节点提问 / 主 Agent 回答 / 实例结束 | bus.py:449, 309, 326 |
| `set_node_snapshot` | 节点写状态快照 | bus.py:462 |
| 读取 | `bus.start`：`queued_node_messages(include_delivered=True)`；attach：该实例未送达的消息；`status_snapshot`：`node_snapshot` | bus.py:193, 213; supervisor.py:197-199 |
| 不在这一层写 | 图（`on_commit` 里由 mutations 写）、运行状态与 `runs.paused`（服务层） | mutations.py:172-183 |

### 发出的事件

所有节点事件都带 run_id、node_id、instance_id、acts_on_environment；bus 造的事件 timestamp 是主进程时刻，节点发来的保留节点给的 timestamp（bus.py:430-437）。

| 事件 | 时机 | 盖章 | payload | 位置 |
|---|---|---|---|---|
| `node.state` | 当前实例登记或状态变化 | 是 | state, previous, outcome, reason, error, pid | bus.py:250-267 |
| `node.stale` | 陈旧实例的状态变化；陈旧实例发来的非生命周期消息 | 否 | `{kind: "state", state, outcome, reason, error}` 或 `{kind: 原种类}` | bus.py:248-260, 355-365, 396 |
| `node.log` | 节点进程的每条日志记录（logging、print、warnings，INFO 及以上） | 否 | level, logger, message（带 traceback）；timestamp 是记录产生的时刻 | process.py:256-274 |
| `node.report` | report | 是 | text | bus.py:416-426 |
| `node.custom` | `emit_event(dict)` 或 `emit_event(Event(node.custom))` | 是 | 节点给的 payload | bus.py:442-444 |
| `model.*`、`tool.*`、`agent.message`、`agent.compacted` | 节点里的模型客户端、agent 循环和它的 `CompactionMiddleware` 经 `ctx.emitter` 发出（都在 `NODE_EVENT_TYPES` 里，bus.py:53-65） | 否 | 节点给的 | bus.py:446-449 |
| `node.ask` | 提问入库之后 | 是 | ask_id, question | bus.py:451-458 |
| `node.answer` | 回答入库之后 | 是 | ask_id, answer | bus.py:310-317 |
| `node.message` | `MessageBus.deliver`：主 Agent 发的，或节点 send 来的，送到或排上队时，记在收件方 | 是 | sender, seq, timestamp, content_time, tick, text, data, refs（整条 `NodeMessage`） | bus.py:311 |
| `node.message_sent` | 节点发的那条，同时记在发件方 | 是（与 `node.message` 同号） | to，加上同样的字段 | bus.py:312-320 |

## 疑点（待核实）

实验脚本在仓库的 `docs/emerge-code-walkthrough/scratch/runtime/`：`exp_core.py`（E1–E4）、`exp_fork.py`（E5）、`exp_more.py`（E6–E7）、`exp_void_race.py`（E8，假存储，不起进程）。下面的 `HANDOFF.md` 指计划目录里的 `/data/yuqingchi/Code/EMERGE-Policy-2.0-Plan/HANDOFF.md`。

1. **结束运行时，pending 节点会被记成 skipped，与决策记录不符。** HANDOFF.md:447 写 `shutdown(closing=False)` 时"pending 的节点保持 pending"；代码里 `_advance` 只在启动那一轮判断 `_shutting_down`（supervisor.py:759），标 skipped 的一轮照常执行（supervisor.py:754-758）。被停的节点没有结局，等它的 pending 节点随之变成 NEVER。E1：a 运行中、b `after=[a]`，`shutdown()` 后库里 a=stopped、b=skipped，并发了 `node.state`。

2. **启动中被暂停再恢复，状态会提前记成 running。** `pause` 把 starting 转为 paused（supervisor.py:344-346），`resume` 对 paused 一律转 running（supervisor.py:352-353, 819-821），不看 READY 到没到；之后的 READY 因为状态不是 starting 被忽略（supervisor.py:604）。E2：setup 要 2.5 s，状态在 setup 完成前约 4 s 就是 running。以暂停状态启动的那条路径专门保留 starting 直到 READY（supervisor.py:356-357, 814-817；HANDOFF.md:708-709），这条路径没有这样做。`pause_all` + `resume_all` 也一样。

3. **`void_asks` 与 `answer_ask` 并发会抛 KeyError，节点结束的后续处理被跳过。** `void_asks` 不持锁，遍历快照，每条之间 await 存储（bus.py:323-326）；这期间 `answer_ask` 可以 pop 同一实例的另一条提问（bus.py:303-304），轮到它时 `del self._asks[ask_id]` 抛 KeyError。E8 用假存储复现了 `KeyError('a2')`。在 `_finish` 里这会跳过随后的 `_advance`（supervisor.py:861-863）：这次不推进启动边；随后的 disconnected 看到记录已终止，直接返回（supervisor.py:857-858）。端到端后果是按代码推断的，没有用真实进程复现。

4. **只做同步工作、靠 `wait_for_run_permission()` 检查的循环，收不到暂停和停止。** 没暂停时 `wait_for_run_permission()` 不让出事件循环就返回 True（context.py:362-364）；control 消息要等事件循环运行 `receive` 才会设标志（bus.py:136; context.py:178-186）。E7：`while await ctx.wait_for_run_permission(): time.sleep(0.05)`，stop 后 3 s 被强杀，teardown 没跑。policies.py:16-19 的注释和 HANDOFF.md:442 都说"到达 `wait_for_run_permission()` 就能停"。同理，这种循环里 `take_messages()` 也拿不到新消息。

5. **节点进程 fork 出的子进程拿着管道副本时，`exited` 要等它退出，强杀后的这次等待没有上限。** EOF 要等子端的所有副本都关闭（process.py:112-115 的注释），`exited` 只在收到 disconnected 之后的 `_reap` 里设（supervisor.py:617-624; process.py:138-143）；`_await_exit` 强杀后的 `await process.exited.wait()` 不带超时（supervisor.py:834-835），而 `kill()` 只杀节点进程本身。E5：节点用 fork 起一个睡 6 s 的子进程后返回，记录立即是 finished，空闲却晚了 6 s。stop、shutdown、替换后新实例的启动都会被这样拖住（本项目环境 Python 3.11 在 Linux 上的 multiprocessing 默认就是 fork）。

6. **`ctx.aclose()` 抛错会丢掉结束报告。** 它在内层 try 之外（process.py:195-201），异常逃出 `_run`，EXIT 不发（process.py:163-164），主进程按"没报告就退出"记 failed（supervisor.py:868-869）。E6：run() 返回已声明的结局，记录却是 failed `the node process exited unexpectedly (exit code 1)`。

7. **经 `ctx.emitter` 能发任何类型的事件，包括 `node.state`。** 类型核对只在 `emit_event` 里（context.py:330-334）；`_BusEmitter.emit_nowait` 不核对（context.py:116-117），bus 对非 custom 类型原样转发（bus.py:438-441）。E4：节点发出的 `node.state`（payload 由节点定、content_time=None）到了主进程回调。HANDOFF.md:467 只约束了 `emit_event`。

8. **停止请求之后调用 `ask_main_agent()` 仍会产生一条提问。** 先 `_submit` 发出 ask，进 `_wait` 才检查停止（context.py:342-343）。E3：主 Agent 收到 `node.ask`，随后库里这条变为 void。

9. **排队的消息先发事件、后写库。** `MessageBus.deliver` 在 `queue_node_message` 之前就 `_emit`（bus.py:311-323），与 HANDOFF.md:426"写完才推送和发事件"不一致；写库失败时 `node.message`（节点发的还有 `node.message_sent`）已经发出，seq 也已占用（bus.py:299-300）。主 Agent 发的和节点发的都一样。

10. **存储调用出错没有专门处理，可能留下不一致（按代码推断，没有实验）。** 例如 `_launch` 里进程已起并记进 `_processes` 之后，`bus.attach` 或 `_set_state(STARTING)` 抛错（supervisor.py:803-807），记录仍是 pending：它的 READY 会被忽略（supervisor.py:604），下一次 `_advance` 会给同一实例再起一个进程（supervisor.py:763-769），两个进程发的消息都算当前实例。`answer_ask` 先 pop 再写库（bus.py:304-309），写库失败后这条提问再也答不了。

11. **没有连着的节点时，`iter_messages` 一启动就结束。** 结束条件是"`_peers` 里每个都是 `ended`、队列也空了"（context.py:169），`_peers` 为空时 `all(...)` 为真。像 `grasp_preview` 这样靠 `iter_messages` 干活的节点，如果放进图时还没连上任何节点（打算之后再连），一启动就以 `done` 结束（`emerge/nodes/grasp_preview/node.py:118,138`）；连着的节点都还是 `pending` 时则会等。按代码推断，没有实验。
