# Agent 通用模块（阶段 3）

## 概览

| 文件 | 职责 |
|---|---|
| `messages.py` | 按轮组织的对话历史 `History` / `Turn`、监听者协议 `HistoryListener`、去掉 thinking |
| `tool.py` | `@tool` → `Tool`（参数模型、JSON schema、`invoke`、`needs_approval`、压缩时留什么的 `old_result`），`Toolset`，`ToolResult`，`error_result` |
| `middleware.py` | 中间件基类 `AgentMiddleware`、洋葱链 `MiddlewareChain`、`CompactionMiddleware`、`PromptCacheKey` |
| `state.py` | 每轮预算 `TurnLimits`、每轮上下文 `TurnContext` |
| `context.py` | 固定开头（system 文本，后面跟全局 memory）的组装与缓存、运行信息追加、请求组装 `RequestBuilder`、所有 agent 共用的压缩 `Compactor`（先清旧观测，省不够再写摘要）、`call_model` |
| `memory.py` | 全局 memory（`load_global_memory`）、单任务 memory（`TaskMemory`）；见下文"memory.py" |
| `loop.py` | `AgentLoop`：一轮内的模型/工具循环，以及取消、关闭、续跑和事件 |
| `skills.py`、`prompts/compact.md` | 读取 agent 自带的 skill；写摘要时接在请求末尾的那段指令 |

文中"实测"指用假 provider 在 `EmergePolicy2.0` 环境里跑过，脚本在 `docs/emerge-code-walkthrough/scratch/`（`fake.py`、`exp_*.py`）；按现在的代码改名后重跑的副本和新写的 `exp_tool2.py` 在 `/data/yuqingchi/tmp/emerge-code-walkthrough/scratch02/`，没有调用真实模型。

## messages.py

对话历史按"轮"存放：一轮从一条输入开始，后面跟 assistant 回复、工具结果、运行信息，以及 boundary hook 追加的消息。`AgentLoop`、`ContextBuilder`、`Compactor` 读写它；主 Agent 的 `Session` 作为监听者把每次改动写进存储。两次压缩之间只在末尾追加；被取消的轮总是最后一轮，整轮丢掉。压缩按"步"切，不按轮切（见"压缩"一节），切点可以落在一轮中间，包括正在进行的那一轮：节点里的 agent 一个任务就是一轮，照样能压缩。

### 结构

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `Turn.messages` | 本轮全部消息，按发生顺序 | 默认 `[]`；`extra="forbid"` |
| `Turn.summary` | 这一轮是不是写摘要时生成的：是的话它只有一条消息，就是摘要 | 默认 `False`；`History` 里只有 `summarize` 会置为 `True`；`session.history_from_rows` 按存储的行恢复它 |
| `History.turns` | 轮列表，是公开属性 | 直接改它不会通知监听者；`session.history_from_rows` 就是这样重建历史的（`emerge/agent/session.py:223-232`） |
| `History._listener` | 监听者 | 构造时为 `None` |
| `len(history)` | 轮数 | |
| `set_listener(listener \| None)` | 挂上 / 解除监听者 | |
| `start_turn(message)` | 新开一轮，`message` 是首条 | |
| `append_messages_to_current_turn(*messages)` | 追加到最后一轮 | |
| `flatten_messages()` | 全部消息按顺序展平 | `RequestBuilder.build` 每次请求都调用；压缩里的消息下标都按它算 |
| `native_items()` | 汇总所有消息上的原生 item | 目前没有调用方。原生 item 跟着产生它的 assistant 消息送回，`ModelRequest.native_items` 保持为空 |
| `awaiting_tool_results()` | 最后一轮里最后一条回复的工具调用是否还没都得到结果 | 主 Agent 和 robot_agent 在边界上往历史里插消息之前都先查它：provider 只接受紧跟在调用后面的工具结果 |
| `drop_current_turn()` | 丢掉最后一轮，也就是正在进行的那一轮 | 用于回滚没完成的轮（`AgentLoop` 被取消时）；不看下标，压缩改过轮数也照样丢对 |
| `replace_messages(replacements)` | 按 `flatten_messages()` 里的下标原地换掉若干条消息，轮的划分不变；然后对所有轮去 thinking，通知监听者一次 `rewritten` | 只用于压缩的"清旧观测" |
| `summarize(stop, summary)` | `flatten_messages()` 里下标 `stop` 之前的消息全部换成一条 `summary`，自成第 0 轮（`summary=True`）；`stop` 所在的那一轮留下从 `stop` 起的消息，成为第 1 轮；后面的轮照旧。然后去 thinking，通知一次 `rewritten` | 只用于压缩的"写摘要"；摘要消息由 `Compactor` 拼好 |
| `SUMMARY_PREFIX`（在 context.py） | `"[Earlier conversation, compacted]\n\n"` | 摘要是一条 user 消息，依次是：历史开头那条消息的文字（原样）、`SUMMARY_PREFIX` + 模型写的摘要、空行加单任务 memory 全文和它的图（agent 有单任务 memory 时） |
| `CLEARED`（在 context.py） | `"[Cleared to save room: "` | 清过的工具结果以它开头，之后不再清 |

### 监听者 `HistoryListener`

它是 `Protocol`，监听者不需要继承它。四个方法都在修改**完成之后**同步调用，所以不能阻塞；主 Agent 的 `Session` 在这里只把写库操作排进队列（`emerge/agent/session.py:142-157`）。

| 方法 | 何时调用 | 参数 |
|---|---|---|
| `turn_started(turn, message)` | `start_turn` 之后 | 新轮下标、首条消息 |
| `messages_appended(turn, messages)` | `append_messages_to_current_turn` 之后，且 `messages` 不为空 | 最后一轮的下标、追加的消息 |
| `turn_dropped(turn)` | `drop_current_turn` 真的丢掉了一轮 | 丢掉的那一轮的下标（丢之前它是最后一轮） |
| `rewritten(turns)` | `replace_messages` 或 `summarize` 做完后调用一次 | 改写后的全部轮，已经去掉 thinking；之后发出去的就是它们 |

### 情况表

| 情况 | 处理 | 位置 |
|---|---|---|
| 历史为空时调用 `append_messages_to_current_turn(m)` | 先建一个空 `Turn` 再追加；监听者只收到 `messages_appended(0, …)`，收不到 `turn_started`（实测） | `emerge/agent/messages.py:65-71` |
| 调用 `append_messages_to_current_turn()` 时不带消息 | 不通知；如果历史为空，会留下一个空轮 | `emerge/agent/messages.py:65-71` |
| 历史为空时调用 `drop_current_turn()` | 什么都不做，也不通知 | `emerge/agent/messages.py:92-95` |
| `replace_messages` 给的下标超出范围 | 忽略，不报错；监听者照样收到 `rewritten` | `emerge/agent/messages.py:103-111` |
| `summarize(stop, …)` 且 `stop` 不小于消息总数 | 抛 `ValueError("cannot summarize up to message N of M: something must stay after it")`，历史不变 | `emerge/agent/messages.py:113-124` |
| 对非 assistant 消息或没有原生 item 的消息调 `strip_thinking(message)` | 返回原对象 | `emerge/agent/messages.py:142-143` |
| 原生 item 满足 `provider == "anthropic"` 且 `data["type"]` 为 `thinking` / `redacted_thinking` | 删除。其他原生 item（Anthropic 的 text、tool_use，OpenAI 带 `encrypted_content` 的 reasoning）保留（实测） | `emerge/agent/messages.py:144-148` |
| 没有可删的 item | 返回同一个对象（用 `is` 比较也相同） | `emerge/agent/messages.py:149-150` |
| 改写时某一轮有消息去掉了 thinking | 用 `model_copy` 替换整个 `Turn`，`summary` 标记保留；没变的轮还是原来的对象 | `emerge/agent/messages.py:127-131` |
| `content` 里的 `ReasoningPart` | 不处理，它本来就不会发给 API | `emerge/agent/messages.py:136-151` |
| 监听者方法抛异常 | 内存里的修改已经做完（先改后通知），异常原样抛给调用方 | `emerge/agent/messages.py:62-63, 70-71, 97-98, 132-133` |

### 序列化

`History` 是普通类，不是 Pydantic 模型，没有 `model_dump_json` / `model_validate_json`。`Turn` 仍是 Pydantic 模型（`extra="forbid"`，传入未知字段抛 `ValidationError`），去 thinking 时用它的 `model_copy`。

| 情况 | 结果 | 位置 |
|---|---|---|
| 主 Agent 怎么持久化 | 不整体序列化 History。监听者逐条写库；压缩改写时把改写后的整段对话重新写一遍（04「对话消息」）；打开会话时按行重建，`turn` 号变了就开新轮，`summary` 跟着行恢复 | `emerge/agent/session.py:142-157, 223-232` |

## tool.py

`@tool` 把一个同步或异步函数包装成 `Tool`：用签名和 docstring 生成 Pydantic 参数模型和 JSON schema；第一个参数注解为 `TurnContext`（或 `TurnContext[X]`）的工具，调用时拿到本轮的上下文，这个参数不进 schema；`invoke` 负责校验参数、调用函数，并把返回值统一成 `ToolResult`。`AgentLoop._tool_call` 调用 `invoke(call.arguments, ctx)`；共享工具库（`emerge/tools_library/`）和主 Agent 自己的工具（`emerge/agent/tools/`）都用它定义。

### 结构

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `ToolResult.content` | 发给模型的文字 | 默认 `""` |
| `ToolResult.images` | 图片路径（相对路径或绝对路径；主 Agent 的相对路径相对对话文件夹，由模型客户端的 `image_root` 读） | 默认 `[]` |
| `ToolResult.is_error` | 是否错误 | 默认 `False`。只体现在 `tool.finished` 事件里，发给模型的消息里没有这个字段 |
| `ToolResult.to_message(call_id)` | 转成 `role="tool"` 的消息 | `content` 为空时文字写 `"(no output)"`；图片作为 `ImagePart` 跟在文字后面 |
| `Tool.name` | 工具名 | `name` 参数是 `None` 或 `""` 时用 `fn.__name__` |
| `Tool.description` | 工具描述 | `description` 参数是 `None` 时取 docstring 去掉参数段之后的全部内容（见"docstring 解析"）；结果为空（包括显式传 `""`）时抛 `ToolError("tool 'x' needs a description: a docstring, or description=...")`（`emerge/agent/tool.py:84-86`） |
| `Tool.needs_approval` | 调用前是否要用户批准 | 默认 `False`；可以是 `True`，或者函数 `(ctx, 校验后的参数 dict) -> str \| None`（可以是异步的），返回要给用户看的文字，`None` 表示不用批准。只有主 Agent 的 `Approval` 中间件读它（`emerge/agent/permissions.py:91-113`） |
| `Tool.old_result` | 压缩清掉这个工具的旧结果时，还留下什么 | 默认 `None`：只留一行说明（哪个工具的调用、结果里的图的路径）。可以是函数 `(调用参数 dict, 结果文字) -> str`，返回的文字接在说明下面。只有 `Compactor` 读它（`emerge/agent/context.py:250-254`）。现在声明它的是共享工具库的两个工具：`send_action` 留各条臂的动作怎么结束、动作后每条臂的末端位姿和夹爪，`locate_pixels` 留相机名和每个像素对应的点、离各夹爪多远（`emerge/tools_library/robot.py:107-115, 242-250`） |
| `Tool.takes_context` | 第一个参数是否注解为 `TurnContext` / `TurnContext[X]` | 构造时由 `_args_model` 判断（`emerge/agent/tool.py:184-185, 204-205`） |
| `Tool.args_model` | 参数模型 | 模型名为 `<name>_args`，`extra="forbid"`；不含 `TurnContext` 参数 |
| `Tool.spec` | `ToolSpec(name, description, parameters=_without_titles(args_model.model_json_schema()))` | 构造时生成一次；`needs_approval`、`old_result` 不在里面，模型看不到 |
| `Tool.fn` | 原函数 | `@tool` 返回的是 `Tool` 对象，它没有 `__call__`，不能直接调用；要调原函数用 `.fn` |
| `async Tool.approval(arguments, ctx=None)` | 这次调用要用户批准什么 | `needs_approval` 为 `False`、或参数校验不通过（包括 `_raw`）时返回 `None`；为 `True` 时返回校验后参数（含默认值）的 `json.dumps(ensure_ascii=False, default=str)`；为函数时返回它的结果，awaitable 会先 `await`（实测，`emerge/agent/tool.py:90-102`）。函数抛的异常不在这里捕获 |
| `async Tool.invoke(arguments, ctx=None)` | 调用协议：校验 → 调用 → 统一返回值 | 总是返回 `ToolResult`；只有 `BaseException`（取消、停止）会抛出来 |

### 定义工具时

| 情况 | 处理 | 位置 |
|---|---|---|
| 用 `@tool`（不带括号）或 `@tool(name=..., description=..., needs_approval=..., old_result=...)` | 都得到 `Tool` | `emerge/agent/tool.py:160-173` |
| 写成 `@tool("x")`，用位置参数传字符串 | 字符串被当成函数处理，抛 `AttributeError: 'str' object has no attribute '__name__'`（实测） | `emerge/agent/tool.py:80, 173` |
| 第一个参数注解为 `TurnContext` 或 `TurnContext[X]` | `takes_context=True`：这个参数不进参数模型和 schema，也不需要 `Args` 条目；调用时以 `fn(ctx, **kwargs)` 传入本轮的 `TurnContext`（实测）。只看第一个参数，排在后面的参数即使注解为 `TurnContext` 也按普通参数处理 | `emerge/agent/tool.py:184-187, 204-205, 117` |
| 函数有 `*args` / `**kwargs` | 抛 `ToolError("... cannot use *args or **kwargs")` | `emerge/agent/tool.py:188-189` |
| 参数没有类型注解（包括 `lambda`） | 抛 `ToolError("... parameter 'x' needs a type annotation")` | `emerge/agent/tool.py:190-192` |
| 注解写成 `None` | 同上：`hints.get` 拿到 `None`，被当成没有注解 | `emerge/agent/tool.py:190-192` |
| 参数在 docstring 的 `Args` 段里没有条目（包括没有 docstring、numpy 风格） | 抛 `ToolError("tool 'x' parameter 'y' needs a description in the docstring's Args section")`。参数检查在描述检查之前，所以有参数又没有 docstring 的函数报的是这一条（实测） | `emerge/agent/tool.py:193-194, 83-86` |
| 没有参数也没有描述 | 抛 `ToolError("tool 'x' needs a description: a docstring, or description=...")`（实测） | `emerge/agent/tool.py:84-86` |
| 传入 `functools.partial` | 不给 `name` 时，取 `fn.__name__` 就抛 `AttributeError`；给了 `name`，也因为拿不到注解抛"needs a type annotation"（实测） | `emerge/agent/tool.py:80, 180, 190-192` |
| 注解无法求值（前向引用了不存在的名字） | 抛 `ToolError("... has unresolvable type annotations: ...")` | `emerge/agent/tool.py:179-182` |
| 注解是 Pydantic 不认识的类（任意自定义类） | `create_model` 抛 `PydanticSchemaGenerationError` 并原样传出，不会转成 `ToolError`（实测） | `emerge/agent/tool.py:197-201` |
| 注解能校验但生成不了 JSON schema（如 `Callable`） | `model_json_schema()` 抛 `PydanticInvalidForJsonSchema` 并原样传出（实测） | `emerge/agent/tool.py:88` |
| 参数名以下划线开头（如 `_x`） | `create_model` 抛 `NameError("Fields must not use names with leading underscores; ...")` 并原样传出，不会转成 `ToolError`（实测） | `emerge/agent/tool.py:197-201` |
| 有仅位置参数（`def f(x: int, /)`） | 定义成功，但调用时 `fn(**kwargs)` 抛 `TypeError`，每次都得到错误结果（实测，见疑点 7） | `emerge/agent/tool.py:117` |
| 仅关键字参数；绑定方法（`self` 不在签名里） | 正常（实测） | `emerge/agent/tool.py:178, 187` |
| 参数有默认值 | 作为字段默认值，不进 `required`；没有默认值的参数进 `required` | `emerge/agent/tool.py:195-196` |
| 参数的描述 | 取 `Args` 段里该参数的条目，作为字段的 `description` | `emerge/agent/tool.py:183, 196` |

### 注解 → JSON schema（实测，Pydantic 2.11）

顶层固定为 `{"type": "object", "additionalProperties": false, "properties": …}`；有必填参数时才有 `"required": […]`，有嵌套类型时才有 `$defs`。每个属性都带 `Args` 段给的 `description`。Pydantic 生成的 `title`（顶层的 `<name>_args`、每个属性和 `$defs` 里的）都由 `_without_titles` 删掉：凡是值为字符串的 `title` 键都删，名叫 `title` 的参数本身保留，因为它的值是 schema 不是字符串（`emerge/agent/tool.py:208-216`）。

| 注解 | schema |
|---|---|
| `int` / `float` / `str` / `bool` | `integer` / `number` / `string` / `boolean` |
| `list[int]` | `array`，带 `items` |
| `dict[str, Any]` | `object`，`additionalProperties: true` |
| `tuple[int, int]` | `array`，带 `prefixItems`，`minItems` 和 `maxItems` 都是 2 |
| `set[str]` | `array`，`uniqueItems: true` |
| `Literal["x", "y"]` | `enum` |
| `Enum` 子类、嵌套的 `BaseModel` | 定义放进顶层 `$defs`，属性用 `$ref` 引用 |
| `int \| None = None`、`int \| str` | `anyOf` |
| `datetime` / `Path` / `bytes` | `string`，`format` 分别为 `date-time` / `path` / `binary` |
| `Any` | `{}`，不限类型 |

### docstring 解析

只认 Google 风格，不引入解析库（决策记录［阶段 3］`@tool`，HANDOFF.md:149）。

| 情况 | 处理 | 位置 |
|---|---|---|
| 工具描述怎么来 | `inspect.cleandoc` 之后逐行看：从 `Args:` / `Arguments:` / `Parameters:` 标题到下一个节标题之间的行去掉，其余行（包括 `Returns:`、`Example:` 等别的节和它们的缩进）原样保留，用换行连起来再整体 strip（实测） | `emerge/agent/tool.py:219-229` |
| docstring 以 `Args:` 开头，或者没有 docstring | 描述为空串，构造时抛 `ToolError`，除非显式传了 `description`（实测） | `emerge/agent/tool.py:84-86, 219-229` |
| 什么算节标题 | 整行是 `args/arguments/parameters/return(s)/raises/yields/example(s)/note(s)` 加冒号，不区分大小写，冒号前可以有空白，冒号后面不能有内容 | `emerge/agent/tool.py:44` |
| `Args:` / `Arguments:` / `Parameters:` 段里的 `name (type): desc` | `desc` 作为该参数的描述；括号里的类型忽略；`*name` / `**name` 去掉星号 | `emerge/agent/tool.py:47, 245-248` |
| 段内不符合条目格式的行 | 接到上一个参数的描述后面。每行先 strip，所以缩进不起作用 | `emerge/agent/tool.py:249-250` |
| 段内的空行 | 跳过，不结束这一段；空行后面的普通句子仍会接到最后一个条目上（实测） | `emerge/agent/tool.py:243-244` |
| 续行写成 `Word: text`（如 `Note: be careful`） | 被当成名为 `Note` 的新条目，原参数的描述到这里就断了（实测） | `emerge/agent/tool.py:245-248` |
| 遇到别的节标题（`Returns:` 等） | 参数段结束 | `emerge/agent/tool.py:238-242` |
| numpy 风格（`Parameters` 下一行是 `----------`） | 标题没有冒号，不识别；参数都没有描述，构造时抛"needs a description in the docstring's Args section"（实测） | `emerge/agent/tool.py:44, 193-194` |
| 描述了签名里没有的参数 | 忽略 | `emerge/agent/tool.py:193` |

### 调用 `invoke`

| 情况 | 处理 | 位置 |
|---|---|---|
| `arguments` 刚好是 `{"_raw": 文本}`（模型层解析 JSON 失败时的约定，`emerge/models/base.py:198-205`） | 不做校验，直接返回错误结果 `"arguments are not valid JSON: <文本>"` | `emerge/agent/tool.py:106-107` |
| 缺必填参数、类型不对、有多余字段 | 返回错误结果 `"invalid arguments"`，带 `details: [{loc, msg}]`；`loc` 用 `.` 连接嵌套路径，如 `p.x`。模型传了 `TurnContext` 参数的名字也算多余字段（实测） | `emerge/agent/tool.py:108-112` |
| 值能宽松转换（给 `int` 传 `"3"`、`1.0`、`true`） | Pydantic 默认是宽松模式，转换后照常调用；给 `int` 传 `1.5` 会报错（实测） | `emerge/agent/tool.py:109` |
| 参数是嵌套模型 | 函数收到的是模型实例；没传的参数用默认值 | `emerge/agent/tool.py:113` |
| 工具要 `TurnContext`，调用时 `ctx` 是 `None` | 返回错误结果 `"this tool works on a turn context, and none was given"`；这个检查在参数校验之后（实测）。循环总是传 `ctx`（`emerge/agent/loop.py:250`） | `emerge/agent/tool.py:114-115` |
| 同步函数 | 直接在事件循环线程里调用，不放进线程池；执行期间整个事件循环都在等它 | `emerge/agent/tool.py:117` |
| 异步函数，或同步函数返回了 awaitable | 先 `await`，再统一返回值 | `emerge/agent/tool.py:118-119` |
| 函数抛出任何 `Exception`（包括 `ToolError`） | 返回错误结果 `"<异常类型>: <消息>"` | `emerge/agent/tool.py:121-122` |
| 函数抛出 `CancelledError` / `StopRequested`（都是 `BaseException`） | 不捕获，交给循环处理（实测） | `emerge/agent/tool.py:121` |
| 返回值类型不支持 | 统一返回值时抛 `TypeError`，它在 `try` 里，被转成错误结果 | `emerge/agent/tool.py:120, 269-273` |
| 参数校验失败的调用 | 也算一次工具调用：计入 `max_tool_calls` 和 `TurnResult.tool_calls`，因为计数在调用前就加了 | `emerge/agent/loop.py:202-203` |

错误结果都由 `error_result(tool_name, message, details=None)` 生成：`ToolResult(content=json.dumps({"tool", "error"[, "details"]}, ensure_ascii=False), is_error=True)`，`details` 为空时不写这个键（`emerge/agent/tool.py:276-281`）。用到它的地方有：`invoke`（经 `_error`，`emerge/agent/tool.py:284-285`）、循环里的未知工具（`emerge/agent/loop.py:248`）、主 Agent 的 `StaleCallGuard`（`emerge/agent/agent.py:137`）和 `Approval`（`emerge/agent/permissions.py:98, 104, 109`）。

### 返回值 → `ToolResult`（均实测）

| 返回值 | 结果 |
|---|---|
| `ToolResult` | 原样返回，可以带 `is_error=True`，也可以带多张图片 |
| `str` | `content` 就是这个字符串 |
| `""` 或 `None` | `content=""`，消息文字是 `"(no output)"` |
| `ImagePart` | `content="Image: <path>"`，`images=[path]` |
| Pydantic 模型 | `content=model_dump_json()` |
| `bool` / `int` / `float` / `dict` / `list` / `tuple` | `json.dumps(ensure_ascii=False, default=str)`：`Path`、`datetime` 等转成 `str()`；`int` 键转成字符串键；`NaN` 输出为 `NaN` |
| `dict` 的键是 `tuple` 等类型 | `json.dumps` 抛 `TypeError`，转成错误结果 |
| `list[ImagePart]` | 按 list 处理，每个 `ImagePart` 变成 `str()` 文字，**不会附上图片**；要返回多张图，得返回 `ToolResult(images=[...])` |
| `set`、`bytes`、异步生成器等 | `TypeError("tool returned set; expected ...")`，转成错误结果 |
| 图片路径不存在或读不出来 | 工具这里不检查。要到下一次组装模型请求、provider 读图时才抛 `ModelError("cannot read image ...")`（`emerge/models/base.py:186-188`，实测），这一轮因此失败（见疑点 8） |

### `Toolset`

| 情况 | 处理 | 位置 |
|---|---|---|
| `add` 时重名（和已注册的重名，或和同一次 `add` 里前面的重名） | 抛 `ToolError("duplicate tool name: x")`；同一次调用里排在它前面的工具已经注册了，不会撤销（实测）。构造 `Toolset([...])` 时同样检查 | `emerge/agent/tool.py:131-139` |
| `remove` 一个不存在的名字 | 抛 `KeyError` | `emerge/agent/tool.py:141-142` |
| `get` 一个不存在的名字 | 返回 `None` | `emerge/agent/tool.py:144-145` |
| `specs()` | 按注册顺序返回 `ToolSpec` 列表，这就是发给模型的顺序 | `emerge/agent/tool.py:147-148` |
| `RequestBuilder` 建好之后再增删工具 | `RequestBuilder` 构造时拷贝了 specs，发给模型的工具列表不会变；循环却按名字实时查找。所以删掉的工具被调用时返回 unknown tool 错误，新加的工具模型看不到 | `emerge/agent/context.py:89`、`emerge/agent/loop.py:246` |

## middleware.py

中间件包在模型调用和工具调用外面，另外还有一轮开始和结束时的通知。`AgentLoop` 持有一个 `MiddlewareChain`。主 Agent 的链从外到内依次是 `TurnControl`、`StaleCallGuard`、`Approval`、`PromptCacheKey`、`CompactionMiddleware`（`emerge/agent/agent.py`）；robot_agent 节点的 agent 是 `PromptCacheKey`（会话 id 加实例，`NodeAgentDeps.cache_key`）、`CompactionMiddleware`（`emerge/nodes/robot_agent/agent.py:95-107`）；verify 节点是 `PromptCacheKey`、它自己的 `_RequireTool`（每次请求都 `tool_choice="required"`，第三次只留 `verdict`）、`CompactionMiddleware`（`emerge/nodes/verify/node.py:95-108`）。每个 agent 都有 `CompactionMiddleware`，都排在 `PromptCacheKey` 后面。

### 钩子

| 钩子 | 何时调用 | 返回值的含义 |
|---|---|---|
| `on_turn_start(ctx)` | 每次 `run_turn` / `continue_turn` 开始时，按注册顺序，每个调一次 | 忽略 |
| `on_turn_end(ctx, result)` | 一轮以 stop、触发限额、closed 或 cancelled（包括任务被取消、`StopRequested`）结束时，按注册顺序，每个调一次；以其他异常（如 `ModelError`）结束时不调 | 忽略 |
| `wrap_model_call(ctx, request, handler)` | 每次模型调用都调；先注册的在外层 | 返回值就是这次的回复。可以改了 request 再调 `handler`，可以不调（短路），也可以调多次 |
| `before_model(ctx, request)` | 在所有 `wrap_model_call` 里面、真正调用之前，按注册顺序 | `None` 表示不改；返回一个 `ModelRequest` 就替换掉原请求，后面的 `before_model` 和真正的调用都用新的 |
| `after_model(ctx, response)` | 真正调用返回之后，按注册的**逆序** | `None` 表示不改；返回一个 `ModelResponse` 就替换掉原回复 |
| `wrap_tool_call(ctx, call, handler)` | 每个真正要执行的工具调用都调（因预算耗尽或会话关闭而补结果的调用不经过这里）；先注册的在外层 | 返回值就是工具结果；不调 `handler` 就是拦截 |

### 洋葱顺序（中间件 `[A, B]`，实测）

1. `A.wrap_model_call` 中调用 `handler` 之前的部分
2. `B.wrap_model_call` 中调用 `handler` 之前的部分
3. `A.before_model`
4. `B.before_model`
5. 真正调用 `call_model`
6. `B.after_model`
7. `A.after_model`
8. `B.wrap_model_call` 中 `handler` 返回之后的部分
9. `A.wrap_model_call` 中 `handler` 返回之后的部分

工具调用的顺序是：`A.wrap_tool_call` → `B.wrap_tool_call` → 核心 `AgentLoop._tool_call`（发 `tool.started` → 查找工具并 `invoke` → 发 `tool.finished`）→ 结果依次经过 B、A 返回。

### 情况表

| 情况 | 处理 | 位置 |
|---|---|---|
| `wrap_model_call` 不调 `handler`，直接返回一个回复 | 内层中间件的 wrap、所有 `before_model` / `after_model` 和 provider 都不执行；返回的回复照常写入历史，计一次迭代，也计入用量（实测） | `emerge/agent/middleware.py:59-75`、`emerge/agent/loop.py:176-181` |
| `wrap_model_call` 多次调用 `handler`（比如自己做重试） | 每次都重新执行全部 `before_model`（包括压缩检查）、真正的调用和 `after_model` | `emerge/agent/middleware.py:60-70` |
| `wrap_tool_call` 不调 `handler`（拦截） | 核心逻辑不执行，不发 `tool.started` / `tool.finished`；结果照常写入历史；这次调用已经计入 `max_tool_calls` 和 `TurnResult.tool_calls`（实测） | `emerge/agent/middleware.py:77-81`、`emerge/agent/loop.py:202-205` |
| 任意钩子抛异常 | 链本身不捕获，异常沿洋葱向外传。外层的 `wrap_*` 可以自己 `try`；没人接住就从 `run_turn` 抛出，后果见 loop.py 的"一轮怎么结束" | `emerge/agent/middleware.py:51-81` |
| "只有 `CompactionMiddleware` 可以在末尾以外改历史" | 只是 docstring 里的约定，代码不检查 | `emerge/agent/middleware.py:127` |
| 构造 `MiddlewareChain(列表)` | 构造时拷贝列表，之后改原列表不影响链 | `emerge/agent/middleware.py:48-49` |
| 各钩子在哪个 task 里跑 | 模型调用这条链在循环专门为它建的 task 里（这样 `close_turn` 能只取消回复）；工具调用和整轮通知在本轮自己的 task 里 | `emerge/agent/loop.py:213, 204, 138` |

`CompactionMiddleware` 放在下面"压缩"一节讲。

## state.py

一轮（turn）是 agent 循环跑一次：从开轮的消息起，模型调用和工具调用交替，直到模型说完或碰到限额。它和 run（图的一次执行）是两回事，所以这里的类都以 Turn 命名。`TurnLimits` 是每轮的预算，`TurnContext` 是一轮的上下文，两者都不发给模型。主 Agent 从配置读出 `TurnLimits`，每轮开始时用 `TurnContext.create(对话文件夹, deps=self.deps, intent_counter=当前意图, run_id=会话 id)` 新建一个（`emerge/agent/agent.py:388, 461`）。

### `TurnLimits`

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `max_iterations` | 本轮最多调用几次模型 | `None` 表示不限 |
| `max_input_tokens` | 本轮累计 input token 的上限 | `None` |
| `max_output_tokens_total` | 本轮累计 output token 的上限 | `None` |
| `max_tool_calls` | 本轮最多执行几个工具调用 | `None` |
| `from_config(limits)` | 有 `model_dump()` 就用它，否则用 `dict(limits)`；每个字段取 `data.get(name)`，缺的为 `None`，多出的键忽略（实测） | `emerge/agent/state.py:29-33` |

`TurnLimits` 是 frozen dataclass，自己不校验取值：设成 `0` 或负数，对应的限额在第一次检查时就会触发。要求 `> 0` 的是配置层的 `config.TurnLimits`（`emerge/config.py:102-108`）。

### 预算

| 预算 | 何时检查 | 超出的结果 |
|---|---|---|
| `max_iterations` | 每次调用模型前（迭代开头，在 boundary hook 和关闭检查之后）。`iterations` 是本次 `_run` 里已完成的模型调用次数 | `iterations >= 上限` 时不再调用模型，返回 `finish_reason="max_iterations"`，`text` 是本轮最后一条非空回复的文字；本轮保留在历史里，`on_turn_end` 照常调用。上限为 0 时一次模型都不调，历史里只有本轮的输入（实测） |
| `max_input_tokens` | 同上；比较的是 `ctx.usage.input_tokens`，即本轮各次模型调用加上写摘要那次调用的累计 | `>= 上限` 时返回 `"max_input_tokens"`。只在调用前检查，所以单次调用可以越过上限，上一次回复里的工具也会照样执行完（实测：上限 150、每次调用 100，第 2 次调用之后才结束） |
| `max_output_tokens_total` | 同上；比较的是 `ctx.usage.output_tokens` | `>= 上限` 时返回 `"max_output_tokens"` |
| `max_tool_calls` | 每个工具调用执行前；`executed` 是本次 `_run` 里已执行的调用数，被拦截、工具不存在、参数错误的调用都算 | `executed >= 上限` 时，这个调用和同一回复里剩下的调用各补一条 `"not executed: tool call budget exhausted"`（这些调用前不再调 boundary hook），补完返回 `"max_tool_calls"`。刚好用完时不会结束，要等模型下一次还要调工具才结束（实测） |

- 同一个边界上几个条件同时成立时，优先级是：boundary hook 返回 `False`（cancelled）→ 已请求关闭（closed）→ `max_iterations` → `max_input_tokens` → `max_output_tokens`（`emerge/agent/loop.py:167-172, 225-235`）。
- 因限额结束时历史是完整的：每个 tool_call 都有结果。
- `continue_turn` 会重新进入 `_run`，`iterations` 和 `executed` 从 0 开始计。`ctx.usage` 是否从 0 开始，取决于调用方传进来的 `TurnContext`。

### `TurnContext`

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `run_id` | 本轮事件带的 `run_id` | `create()` 没给时用 `uuid4().hex[:12]`。主 Agent 传入会话 id，它的事件包装层 `_RunEvents` 再换成当前运行的 id |
| `workspace` | 这一轮工作的目录，循环本身不用它；主 Agent 传的是对话文件夹 | 必填 |
| `deps` | 这一轮的工具要操作的东西，工具通过 `ctx.deps` 拿到。主 Agent 放 `MainAgentDeps`（`emerge/agent/tools/__init__.py`），节点里的 agent（robot_agent、verify）放 `NodeAgentDeps`（`emerge/nodes/deps.py`），里面带着节点的 `NodeContext`。工具签名里的 `TurnContext[X]` 写明它要 `deps` 是什么，也就定了哪些 agent 能用它：`TurnContext[LibraryDeps]` 是共享工具，任何 agent 都能用（`emerge/tools_library/__init__.py:22-38`）。工具怎么拿到它见 tool.py 一节 | 默认 `None` |
| `intent_counter` | 意图计数 | 默认 0。主 Agent 的 boundary hook 在每次调模型前的边界把它更新为最新的意图数（上一条回复的工具调用还没都得到结果时不更新，`emerge/agent/agent.py:496-502`）；`StaleCallGuard` 在模型调用时读取它，给这次回复里的工具调用打戳（`emerge/agent/agent.py:127-132`） |
| `usage` | 本轮累计用量 | 默认 `Usage()`。循环在每次模型响应后累加（`emerge/agent/loop.py:178`），压缩写摘要的那次调用也累加（`emerge/agent/context.py:219`） |
| `create(workspace, *, deps=None, intent_counter=0, run_id=None)` | classmethod，新建一轮的上下文，`usage` 从 `Usage()` 开始 | `emerge/agent/state.py:58-62` |
| `record_usage(usage)` | `self.usage = self.usage + usage` | `Usage.__add__` 不保留 `speed`；`cached_tokens` / `reasoning_tokens` 两边都是 `None` 时结果仍是 `None`（`emerge/models/types.py:121-132`） |

## context.py

这个文件负责让请求前缀保持稳定：`ContextBuilder` 组装并缓存固定开头（preamble：system 文本，后面跟全局 memory 那条 user 消息），并负责追加运行信息；`RequestBuilder` 是唯一组装请求的地方；`Compactor`（见下一节）是唯一会改写前缀的操作。`AgentLoop` 每次调用模型前都用到它们，主 Agent 处理节点提问的旁路请求也用 `RequestBuilder.build()`（`emerge/agent/agent.py:509`）。

### `ContextBuilder`

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `instructions` | 按顺序排列的指令片段，每段是 `str` 或返回 `str` 的回调 | 拷贝成 list |
| `global_memory` | 回调，返回全局 memory 那条消息，没有时返回 `None`（主 Agent 和 robot_agent 都传 `load_global_memory(工作区的 memory/MEMORY.md, 对话文件夹)`） | 必填 |
| `runtime_info` | 运行信息回调 | 默认 `None` |
| `preamble`（构造参数） | 直接作为缓存的固定开头，不再组装 | 默认 `None`。主 Agent 传入会话记录里存的固定开头 |
| `get_preamble()` | 缓存为 `None` 时组装一次，之后一直返回缓存；交出消息的元组 | |
| `rebuild_preamble()` | 清空"上次追加的运行信息"，然后重新组装：所有片段回调和 `global_memory` 都会重新求值，比如重读 AGENTS.md 和全局 memory | 只有 `Compactor.compact` 在写摘要之后调用它；清旧观测不调 |
| `append_runtime_info(history)` | 见下面的运行信息表 | 返回这次是否追加了 |

### 固定开头的组装

| 情况 | 处理 | 位置 |
|---|---|---|
| system 文本怎么组装 | 按顺序求值（回调就调用一次），每段 `strip()`，空段跳过，段之间用 `"\n\n"` 连接（实测：`"  A  "`、`""`、`" B "` 得到 `"A\n\nB"`） | `ContextBuilder._build` |
| 固定开头是什么 | `system` 消息（system 文本非空时才有），后面跟 `global_memory()` 交出的消息（不是 `None` 时才有） | 同上 |
| 第二次及以后的请求 | 直接用缓存，片段回调和 `global_memory` 不再被调用 | `get_preamble` |
| 构造时给了 `preamble` | 直接使用，不组装，直到下一次写摘要后重建 | `__init__`、`get_preamble` |
| 某个片段回调抛异常 | 异常传给调用方。如果发生在第一次请求，这一轮失败；如果发生在写摘要之后的重建里，历史已经改写了但固定开头没更新，这一轮也失败 | `_build`、`Compactor.compact` |

### 运行信息

| 情况 | 处理 | 位置 |
|---|---|---|
| 什么时候调用 | 每次调用模型前，在 boundary hook、关闭和限额检查之后，`build()` 之前 | `emerge/agent/loop.py:174` |
| `runtime_info` 为 `None` | 不追加，返回 `False` | `emerge/agent/context.py:94-95` |
| 回调返回空串或全是空白 | 不追加，`_last_info` 保持不变 | `emerge/agent/context.py:96-98` |
| 和上次追加的文字相同 | 不追加 | `emerge/agent/context.py:97` |
| 和上次不同 | 记为 `_last_info`，作为一条 user 消息追加到当前（最后一）轮末尾，监听者收到 `messages_appended` | `emerge/agent/context.py:99-101` |
| 回调依次返回 `A`、`""`、`A` | 第二个 `A` 不追加，因为 `_last_info` 还是 `A`（实测） | `emerge/agent/context.py:96-99` |
| 新建了 `ContextBuilder`（比如重开会话） | `_last_info` 是 `None`，第一次一定追加，即使历史末尾已经有相同的文字（实测） | `emerge/agent/context.py:75` |
| 写摘要之后 | `_last_info` 被清空，下一次请求会再追加一次。最近 `keep_steps` 步原样留着，如果最后追加的那条运行信息就在其中，历史里会有两条相同的（见疑点 3） | `emerge/agent/context.py:82-86` |
| 清旧观测之后 | `_last_info` 不变。运行信息是不带图的 user 消息，清旧观测不碰它们 | `emerge/agent/context.py:235-262` |
| 回调抛异常 | 异常传出，这一轮失败，本轮的输入留在历史里（实测） | `emerge/agent/loop.py:174` |
| 事件 | 不发 `agent.message` | `emerge/agent/context.py:100` |

### `RequestBuilder`

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `tools` | 构造时拷贝的 `ToolSpec` 列表 | 之后不再变化（见 tool.py 的 `Toolset` 表） |
| `build()` | 消息 = 固定开头 + `history.flatten_messages()`；`preamble_messages` 记下固定开头有几条，Anthropic provider 据此把缓存断点打在它末尾；`tools` 每次是新列表，但里面是同一批 `ToolSpec` 对象 | `native_items` 留空，原生 item 跟着 assistant 消息送回 |
| `rebuild(request)` | 重新 `build()` 一次，只替换 `messages`、`tools` 和 `preamble_messages`，`tool_choice`、`temperature`、`cache_key`、`extra` 等保持不变（实测） | 压缩后由 `CompactionMiddleware.before_model` 调用 |

### 前缀稳定靠什么

| 前缀部分 | 怎么保持不变 | 唯一的例外 |
|---|---|---|
| 固定开头（system 文本、全局 memory） | 缓存起来，只在写摘要后重建；主 Agent 还把它存进库，重开对话原样用 | 写摘要 |
| 工具列表 | 在 `RequestBuilder` 构造时固定，顺序就是注册顺序 | 无 |
| 消息 | 两次压缩之间 History 只在末尾追加；会变化的内容（运行信息、单任务 memory 的增删改）作为新消息或工具结果追加，不放进固定开头 | 压缩（清旧观测把旧消息原地换短，写摘要把前面换成一条摘要，两者都去 thinking）；取消回滚只丢掉最后一轮 |
| 调用方追加的消息 | boundary hook 用 `append_messages_to_current_turn` 追加到末尾；循环不检查它追加在什么位置 | — |

### `call_model(client, request, *, stream=True)`

| 情况 | 处理 | 位置 |
|---|---|---|
| `stream=False` | 调 `client.generate(request)` | `emerge/agent/context.py:267-268` |
| `stream=True` | 遍历 `client.stream(request)`，取 `StreamDone` 里的完整响应；有多个时取最后一个 | `emerge/agent/context.py:269-272` |
| 流结束了还没有 `StreamDone` | 抛 `ModelError("model stream ended without a response")` | `emerge/agent/context.py:273-274` |
| 两种方式有什么区别 | `ModelClient` 两种方式发的是同一个流式请求，发的 `model.token` 事件也一样，只有 `model.started` 的 `stream` 字段不同（实测） | `emerge/models/client.py:43-73` |

## 压缩：`Compactor`（context.py）、`CompactionMiddleware`（middleware.py）、prompts/compact.md

所有 agent（主 Agent、robot_agent、verify）用同一套压缩：每个 agent 的循环挂一个 `CompactionMiddleware`，里面是一个 `Compactor`，设置都取工作区配置的 `agent.compaction`（01「配置」）。一次请求估算的 input token 超过 `at_tokens` 时，在它发出之前改写历史里最近 `keep_steps` 步之前的部分。改写分两层，按顺序试，用第一个能省下至少 `min_freed_tokens` 的：

| 层（`how`） | 做什么 | 代价 |
|---|---|---|
| 清旧观测（`cleared`） | 每条工具结果换成一行说明，加上这个工具 `old_result` 留下的部分；user 消息里的图换成一行路径。agent 自己说的话、它的调用和参数一条不动；看过的图按路径还能再看 | 不调模型；丢掉的只有旧观测 |
| 写摘要（`summarized`） | 切点之前的全部消息换成一条：历史开头那条消息的文字（原样）、模型写的摘要、单任务 memory 全文和图 | 一次模型调用；摘要里没写的就丢了 |

先清旧观测，因为它不花模型调用，也不丢 agent 说过、要过的东西；清不出 `min_freed_tokens` 才写摘要。两层做完，改写过的前缀下一次请求都要整段重新发、错过一次缓存，`min_freed_tokens` 就是为了让这一次值得。固定开头和工具列表从不改。

"步"是 agent 的一条回复，加上它之后回来的东西：工具结果，以及下一条回复之前到达的消息。切点 `stop` 是倒数第 `keep_steps` 条 assistant 消息在 `flatten_messages()` 里的下标：它之前的都可以改写，从它起原样留着。切点按步算，不看轮，所以一个任务只有一轮的节点 agent 也能压缩。

### 谁挂着它

| agent | 怎么建 | 位置 |
|---|---|---|
| 主 Agent | `Compactor(self.client, context, tools, config.agent.compaction, task_memory=对话的 TaskMemory)`，`CompactionMiddleware(compactor, history, builder, callbacks=self.events)`，排在链的最里层 | `emerge/agent/agent.py:344-355` |
| robot_agent | 同上；`task_memory` 是实例文件夹里的 `TaskMemory`，`callbacks=node.emitter` | `emerge/nodes/robot_agent/agent.py:95-107` |
| verify | `task_memory=None`。它一次检查最多 3 次调用，回复数不超过默认的 `keep_steps`（6），按默认设置不会压缩 | `emerge/nodes/verify/node.py:95-108` |

每个 agent 的链里 `PromptCacheKey` 都排在 `CompactionMiddleware` 前面，所以它拿到的请求已经带着这个 agent 的缓存键，摘要请求也就带着。

### `Compactor` 的构造参数

| 参数 | 含义 |
|---|---|
| `client` | 这个 agent 的 client。构造时换成 `client.for_side("compaction")`：摘要请求的模型事件带 `side="compaction"`，用量记在旁路 client 自己那里（`emerge/agent/context.py:162`；01「客户端与事件」） |
| `context` | 这个 agent 的 `ContextBuilder`，写摘要后重建它的固定开头 |
| `tools` | 这个 agent 的 `Toolset`，清旧观测时按工具名查 `old_result` |
| `settings` | `CompactionConfig`：`at_tokens`、`min_freed_tokens`、`keep_steps` |
| `task_memory` | 这个 agent 的 `TaskMemory`，写摘要时整份接在摘要后面；没有时传 `None` |

摘要调用总是走流式（`call_model` 的默认值），不跟随 `AgentLoop(stream=...)`。

### `CompactionMiddleware`

| 方法 | 做什么 | 位置 |
|---|---|---|
| `__init__(compactor, history, builder, *, callbacks)` | 保存这几样；`_sent_messages` 初始为 0 | `emerge/agent/middleware.py:132-144` |
| `before_model` | `over_budget(request)` 为真时，先记下估算值 `before`，再调 `compact(history, request, ctx)`；做了压缩就 `builder.rebuild(request)`，并经 `callbacks` 发 `agent.compacted`（`how`、`before`、`freed`：`compact` 交回做了什么和估计清掉多少）。然后记下这次要发的消息条数；不管压没压缩都返回 request | `emerge/agent/middleware.py:146-159` |
| `after_model` | `record_usage(_sent_messages, response.usage.input_tokens)`，每次响应都记 | `emerge/agent/middleware.py:161-164` |
| `on_turn_end` | 这一轮以 `cancelled` 结束时 `forget_usage()`：循环丢掉了这一轮，之后条数相同的请求已经不是记下的那个前缀 | `emerge/agent/middleware.py:166-170` |

它的 `before_model` 拿到的是前面的中间件改过的请求；`rebuild` 只换 `messages`、`tools`、`preamble_messages`，`cache_key`、`tool_choice`、`extra` 等保留。

### 精确 token 计数怎么来

1. `before_model` 记下这次实际发送的消息条数 `_sent_messages`，其中包括固定开头（`emerge/agent/middleware.py:157`）。
2. `after_model` 用这次响应的 `usage.input_tokens` 调 `record_usage`；`input_tokens ≤ 0` 时不记（`emerge/agent/middleware.py:163`、`emerge/agent/context.py:181-188`）。
3. 之后估算时：如果有记录，并且这次的消息条数不少于记录的条数，就用"记录的 token 数 + `estimate_tokens(新增的消息)`"；否则对整个请求（消息、工具、`native_items`）做估算（`emerge/agent/context.py:173-179`）。
4. 做了压缩（哪一层都算），或这一轮被取消，清空记录（`emerge/agent/context.py:190-192, 209, 231`；`emerge/agent/middleware.py:166-170`）。

- 每次响应后都更新，所以同一轮里第 2、3… 次调用模型时，用的是上一次调用的精确值，加上之后新增消息的估算。
- 用最后一次响应的 `input_tokens` 而不是 `TurnResult.usage`：后者是整轮多次调用的总和，会成倍高估（决策记录［阶段 3］精确 token 计数，HANDOFF.md:153）。按阶段 2 的口径，Anthropic 的 `input_tokens` 已经包含缓存读写，所以等于整段前缀的大小。
- 估算由 `emerge/models/usage.py` 完成：装了 `tiktoken` 就用 `o200k_base`；没装时粗估为每 4 个 ASCII 字符算 1 token、每个非 ASCII 字符算 1 token，每条消息另加 4。`tiktoken` 不在 `pyproject.toml` 的依赖里，当前 conda 环境也没装。图片按 detail 计 85 或 765。清旧观测和写摘要能省多少，也是用它估的。

### 一次压缩（`Compactor.compact`）

1. 历史里的回复（assistant 消息）不超过 `keep_steps` 条：不压缩，返回 `None`（`emerge/agent/context.py:198-201`）。
2. `stop` = 倒数第 `keep_steps` 条回复的下标（`emerge/agent/context.py:202`）。
3. 清旧观测：算出 `stop` 之前每条要换的消息清后的样子（第 0 轮已经是摘要时跳过那条摘要），累计省下的 token；够 `min_freed_tokens` 就 `history.replace_messages(...)`，清空精确计数，返回 `("cleared", 估计省下的 token)`（`emerge/agent/context.py:203-210`）。
4. 不够：`stop` 之前除开头那条以外的消息估算起来不到 `min_freed_tokens`，写摘要也省不够，返回 `None`，不调模型（`emerge/agent/context.py:211-213`）。
5. 写摘要：读 `prompts/compact.md`，把 `{keep_steps}` 换成设置值，作为一条 user 消息接在这次要发的请求末尾，`tool_choice="none"`，经旁路 client 调模型；这次调用的用量计入 `TurnContext.usage`（`emerge/agent/context.py:214-219`）。
6. 摘要 strip 后为空：返回 `None`（`emerge/agent/context.py:220-222`）。
7. 拼摘要消息：开头那段文字（第 0 轮已经是摘要时沿用它的第一段，否则取历史第一条消息的文字）、`SUMMARY_PREFIX + 摘要`，有单任务 memory 时再加 `"\n\n" + task_memory.render()` 和 `task_memory.images()` 的图；调 `history.summarize(stop, 摘要消息)`（`emerge/agent/context.py:223-229`）。
8. 清空精确计数，`rebuild_preamble()`，返回 `("summarized", 切点之前的估算减去摘要消息的估算)`（`emerge/agent/context.py:230-233`）。
9. 回到 `before_model`：`builder.rebuild(request)`，这一次调用就发出新的前缀，并发 `agent.compacted`（`emerge/agent/middleware.py:151-156`）。

### 清旧观测把一条消息换成什么（`Compactor._cleared`）

| 消息 | 换成 |
|---|---|
| 工具结果，还没清过 | `[Cleared to save room: what this <工具名> call returned; its images: <路径>, …]`（结果没有图时没有分号后半句）。工具声明了 `old_result` 时换成 `[Cleared to save room: the rest of what this <工具名> call returned…]`，下一行接 `old_result(调用参数, 原结果文字)` 的返回值。图都不再随消息发出 |
| 工具结果，换掉也省不到 50 token（`_WORTH_CLEARING`，比如一条报错、一句短结果） | 不动 |
| 已经以 `CLEARED` 开头的工具结果 | 不动 |
| 带图的 user 消息（不是工具交来的图：robot_agent 第一条消息里的画面、用户发的图、连着的节点发来的图等） | 文字不动，图去掉，末尾加一行 `[Its images, cleared to save room: <路径>, …]` |
| assistant 消息、不带图的 user 消息（任务、运行信息、通知） | 不动 |
| 第 0 轮已经是摘要时的那条摘要 | 不动，里面的单任务 memory 和图原样 |

`emerge/agent/context.py:235-262`。

### 情况表

| 情况 | 处理 | 位置 |
|---|---|---|
| 估算值 ≤ `at_tokens` | 不压缩，发送原请求 | `emerge/agent/middleware.py:148`、`emerge/agent/context.py:170-171` |
| 超过了，但回复数 ≤ `keep_steps` | 不压缩，请求照样发出；之后每次调模型前都再判断一次 | `emerge/agent/context.py:200-201` |
| 两层都省不到 `min_freed_tokens` | 不压缩，请求照样发出；没走到写摘要那一步时，不花模型调用 | `emerge/agent/context.py:207-213` |
| 摘要为空或全是空白 | 返回 `None`，原请求照发；下一次调模型前会再试一次，再花一次摘要调用 | `emerge/agent/context.py:220-222` |
| 摘要调用抛 `ModelError` | 异常从 `before_model` 传出，这一轮以 `ModelError` 失败；历史没有改写 | `emerge/agent/context.py:216-218`、`emerge/agent/loop.py:136-158` |
| 摘要调用期间，这一轮被取消或被 `close_turn` | 摘要调用就在循环为这次模型调用建的 task 里，一起被取消：被取消则整轮丢弃，被关闭则以 `closed` 结束；两种情况历史都没有改写 | `emerge/agent/loop.py:211-223` |
| 清旧观测之后，这一轮被取消 | 轮的划分没变，`drop_current_turn` 照常丢掉整轮 | `emerge/agent/messages.py:92-98, 103-111` |
| 写摘要时切点落在当前轮中间，之后这一轮被取消 | `drop_current_turn` 丢掉的是摘要之后留下的那部分（这时的最后一轮）；当前轮切点之前的部分已经写进摘要，留在第 0 轮里 | `emerge/agent/messages.py:92-98, 113-125` |
| 最近 `keep_steps` 步本身就超过模型的上下文 | 压缩不动它们，解决不了；请求照样发出，会不会被拒由服务端决定（被拒时抛 `ModelError`，这一轮失败） | `emerge/agent/context.py:198-213` |
| 历史开头那条消息 | 写摘要时只留它的文字，原样放在摘要最前面，它带的图不留；清旧观测时它和别的 user 消息一样，图换成路径 | `emerge/agent/context.py:223-224, 255-258` |
| 留下的消息里的 Anthropic `thinking` / `redacted_thinking` | 两层都删，其他原生 item 保留。原因：thinking 的签名覆盖它之前的前缀，前缀改写后再送回会被拒（决策记录［阶段 3］压缩保留，HANDOFF.md:154） | `emerge/agent/messages.py:127-131, 136-151` |
| 新的固定开头 | 只在写摘要后重建：所有片段和全局 memory 重新求值，会话中改过的 AGENTS.md、全局 memory 等这时才生效 | `emerge/agent/context.py:230-232` |
| 单任务 memory | 写摘要时不交给模型复述（`compact.md` 要它别重复），由 `Compactor` 原样接在摘要后面，图也带着。清旧观测时，增删改单任务 memory 的工具结果和别的工具结果一样只剩说明：这三个工具没有声明 `old_result` | `emerge/agent/context.py:225-228`；`emerge/tools_library/memory.py` |
| 摘要调用的用量 | 计入 `TurnContext.usage`，因此也计入 `max_input_tokens` / `max_output_tokens_total`；不进精确计数 | `emerge/agent/context.py:219` |
| 直接调 `Compactor.compact(history, request, ctx)` | `ctx` 必须给：摘要调用的用量记到它上面 | `emerge/agent/context.py:194, 219` |
| 监听者收到通知的时机 | `rewritten` 在 `rebuild_preamble()` 之前发出。主 Agent 的 `Session` 用延迟求值的回调取固定开头，真正写库时拿到的已经是重建后的 | `emerge/agent/context.py:229-232`、`emerge/agent/session.py:152-157` |
| 事件 | 每次压缩一条 `agent.compacted`；摘要请求本身照常发 `model.*`，payload 带 `side="compaction"`，界面和转录不把它的 token 当成 agent 的回复 | `emerge/agent/middleware.py:151-156`、`emerge/agent/context.py:162`、`emerge/runtime/transcript.py:104-110, 259` |

### 摘要请求与 `prompts/compact.md`

摘要请求就是这次要发的请求：同样的固定开头、工具定义和历史，已经带着前面中间件设的缓存键；末尾多一条 user 消息，内容是 `compact.md` 全文（`{keep_steps}` 用 `str.replace` 换成设置值），`tool_choice="none"`。工具定义照带、只是不让调，前缀和这个 agent 刚发过的请求一致，provider 能用上整段对话的缓存。它不经过中间件链，直接调 `call_model`（`emerge/agent/context.py:214-218`）。

| 部分 | 内容 |
|---|---|
| 开头 | `[Compaction]`：上面的内容马上要换成你现在写的摘要，只有开头那条消息和最近 `{keep_steps}` 条回复及回来的东西原样留下，其余想留的都得写进摘要。写一份给自己接着干活用的交接说明；不要在这里接着干活，不要回答最后一条消息，不要调工具 |
| 按顺序保留 | 1 要做什么：任务和谁给的，之后的每次更正、约束、方向改变以及被替换掉的内容；2 做完了什么：完成的步骤和要紧的结果，带具体值（位置、尺寸、读数、文件路径、标识符、数量、报错）；3 没做完什么：待解决的问题、试过不行的和原因、当时的下一步；4 已经对世界做过的动作：按发生顺序，写明目标和结局，这些撤不回；5 现在的状态：要操作的东西在哪、每条臂拿着什么、和别人约定了什么、别人在做什么；6 再查一遍代价很高的事实 |
| 规则 | 用散文和短列表，不写成对话记录，不寒暄、不评论任务；名称、路径、数字和报错原文照抄，其余转述；去掉闲聊、重复和放弃了的计划；图留不下来，重要的话写出图里是什么和它的路径；单任务 memory（`[Task memory]` 部分）另外原样接在摘要后面，不要重复；不确定的地方明说 |

## loop.py

`AgentLoop` 跑一轮：调用模型 → 依次执行工具 → 把结果交回模型，直到回复里没有工具调用、触发限额、被取消或被关闭为止。它不知道 inbox 和控制通道，调用方通过 `boundary_hook` 在边界上插入消息或结束本轮。主 Agent 每轮用一个新 task 调用 `run_turn` 或 `continue_turn`，睡眠时攒下的多条消息一次传入（`emerge/agent/agent.py:447-465`）。

### 构造参数

| 参数 | 含义 | 默认 |
|---|---|---|
| `client` | `ModelClient` | 必填 |
| `tools` | `Toolset`，执行时按名字查找工具 | 必填 |
| `builder` | `RequestBuilder`；运行信息通过 `builder.context` 追加 | 必填 |
| `history` | 写入的 History | 必填；应当和 `builder.history` 是同一个对象，代码不检查 |
| `middleware` | `MiddlewareChain` | `None` 时用空链 |
| `limits` | `TurnLimits` | `None` 时全部不限 |
| `callbacks` | 事件发射器 | `None` 时不发事件 |
| `stream` | 调模型走 `stream()` 还是 `generate()` | `True` |

### `TurnResult`

| 字段 | 含义 | 约束/默认 |
|---|---|---|
| `text` | 本次 `_run` 里最后一条非空的 assistant 文字；最后一条回复没有文字时，保留更早的那条（实测） | cancelled 时为 `""`；`continue_turn` 只算续跑的部分 |
| `tool_calls` | 本次 `_run` 里进入执行的调用，包括被中间件拦截、工具不存在、参数错误的；补了 "not executed" 的不算 | cancelled 时为 `[]` |
| `usage` | 即 `ctx.usage`：本轮已经发生的全部用量，包括压缩写摘要的调用；被取消时也照算 | |
| `finish_reason` | `stop` / `max_iterations` / `max_input_tokens` / `max_output_tokens` / `max_tool_calls` / `cancelled` / `closed` | 和 `models.types.FinishReason`（模型自己的结束原因）同名但不是同一个类型；模型的 `length`、`content_filter` 不会反映在这里 |

### 一轮的步骤（`run_turn`）

1. 输入可以是 `str`、一条 `Message` 或一组 `Message`（`TurnInput`）：`str` 转成 `Message.user`，`Message` 原样使用、不检查 role，一组消息按顺序使用，空列表抛 `ValueError("a turn needs at least one message")`（`emerge/agent/loop.py:30, 267-274`）。
2. 用第一条 `start_turn` 新开一轮，其余用 `append_messages_to_current_turn` 追加到同一轮；所以它们都在第一次模型调用之前进入历史（`emerge/agent/loop.py:97-100`）。
3. 每条输入各发一次 `agent.message`，`role="user"`，只带文字（`emerge/agent/loop.py:101-102`）。
4. 依次调用每个中间件的 `on_turn_start`（`emerge/agent/loop.py:138`）。
5. 每次迭代开头依次检查：boundary hook → 是否已请求关闭 → 限额（`emerge/agent/loop.py:167-172`）。
6. 追加运行信息，`builder.build()`（`emerge/agent/loop.py:174-175`）。
7. 在单独的 task 里跑模型调用的中间件链（包括压缩）和 `call_model`（`emerge/agent/loop.py:176, 211-223`）。
8. `iterations += 1`，`ctx.record_usage`；把 assistant 消息写入历史，有正文或思考就发 `agent.message`，整段带上两者（`emerge/agent/loop.py:177-186`）。
9. 回复里没有工具调用：以 `stop` 结束（`emerge/agent/loop.py:187-188`）。
10. 按回复里的顺序逐个处理工具调用：预算检查 → boundary hook → 关闭检查 → 计数 → 工具中间件链加 `_tool_call`（它把本轮的 `ctx` 传给 `tool.invoke`）→ 把结果写入历史（`emerge/agent/loop.py:191-205, 250`）。
11. 有因预算耗尽而补了结果的调用：以 `max_tool_calls` 结束；否则回到第 5 步（`emerge/agent/loop.py:206-207`）。
12. 结束时调用 `on_turn_end`（以异常结束时除外）；`finally` 里清除关闭标记（`emerge/agent/loop.py:136-158`）。

### 工具执行

| 情况 | 处理 | 位置 |
|---|---|---|
| 一次回复里有多个工具调用 | 串行执行，按模型给出的顺序，前一个完成才开始下一个；每个调用前都经过一次 boundary hook；每个结果一出来就写入历史，监听者逐条收到 | `emerge/agent/loop.py:191-205` |
| 工具名不存在 | 返回错误结果 `"unknown tool; available: a, b"`（一个工具都没有时写 `none`）；`tool.started` / `tool.finished` 照常发 | `emerge/agent/loop.py:246-248` |
| 工具执行中被取消 | 不发 `tool.finished` | `emerge/agent/loop.py:250-259` |
| 回复因长度被截断（`ModelResponse.finish_reason="length"`），且没有工具调用 | 仍以 `stop` 结束 | `emerge/agent/loop.py:187-188` |
| 截断导致工具参数的 JSON 不完整 | 模型层存成 `{"_raw": …}`，工具返回"参数不是合法 JSON"的错误结果，模型下一次可以重试 | `emerge/agent/tool.py:106-107` |
| 回复既没有文字也没有工具调用 | 空的 assistant 消息照样写入历史，以 `stop` 结束；`text` 是更早的文字，没有就是 `""` | `emerge/agent/loop.py:182-188` |
| 同一个 `AgentLoop` 同时跑两轮 | 代码没有加锁，也不检查；两轮共用 `_closing`、`_inflight` 和历史。docstring 写的是一次只跑一轮，主 Agent 靠 serve 循环保证串行（`emerge/agent/agent.py:447-457`） | `emerge/agent/loop.py:55, 86-87` |

### 流式与非流式

| `AgentLoop(stream=)` | 行为 |
|---|---|
| `True`（默认） | `call_model(..., stream=True)`，走 `client.stream()`；循环只用最后 `StreamDone` 里的完整响应 |
| `False` | 走 `client.generate()`，发出的请求和事件与流式相同 |
| 两者共同点 | 文字和思考的增量由 `ModelClient` 用它自己的 callbacks 以 `model.token` 事件发出，只给实时显示；历史只写完整的回复，回复中途被取消时什么都不写；完整的回复（正文和思考）由 `agent.message` 发出 |

### 边界上的新消息（`boundary_hook`）

| 边界 | 位置 | hook 返回 `False` 时 |
|---|---|---|
| 每次调用模型前（每次迭代开头，包括第一次） | `emerge/agent/loop.py:167` | 整轮取消并回滚 |
| 每个工具调用前（因预算耗尽而补结果的调用除外） | `emerge/agent/loop.py:197` | 整轮取消并回滚，已执行工具的结果一起丢掉 |

| 情况 | 处理 | 位置 |
|---|---|---|
| hook 返回 `None`、`True`、`0` 等不是 `False` 的值 | 继续。判断用的是 `is False`，实测返回 `0` 不会取消 | `emerge/agent/loop.py:238` |
| hook 在边界上往历史末尾追加消息 | 循环不管追加在哪，下一次请求会带上（实测：追加的 user 消息成了第 2 次请求的最后一条） | `emerge/agent/loop.py:167, 175` |
| hook 在两个工具调用之间追加消息 | 循环不阻止，消息会夹在同一回复的工具结果中间。主 Agent 的 hook 在上一条回复还有工具调用没得到结果时不追加（`emerge/agent/agent.py:496-498`），见疑点 10 | `emerge/agent/loop.py:197` |
| hook 抛异常 | 不回滚，异常向上抛（见"一轮怎么结束"） | `emerge/agent/loop.py:237-239` |
| 回滚的范围 | 只回滚历史；已经执行的工具在外部产生的效果不会撤销，下一轮的模型也看不到这些调用 | `emerge/agent/loop.py:143, 149` |
| 主 Agent 怎么用（交接点） | 用户要求中断时返回 `False`；正在关闭、或上一条回复还有工具调用没得到结果时什么都不做，返回 `None`；否则把 inbox 里的消息追加到当前轮，并把 `ctx.intent_counter` 更新为最新的意图数 | `emerge/agent/agent.py:492-503` |

### 一轮怎么结束

| 结束方式 | 触发条件 | 历史 | `on_turn_end` | 调用方得到 |
|---|---|---|---|---|
| `stop` | 回复里没有工具调用 | 保留 | 调用 | `TurnResult` |
| 限额（4 种） | 见 state.py 的预算表 | 保留，每个 tool_call 都有结果 | 调用 | `TurnResult` |
| `closed` | 调了 `close_turn()` | 保留已经完成的部分（见下表） | 调用 | `TurnResult` |
| `cancelled`（hook 触发） | boundary hook 返回 `False` | 执行 `drop_current_turn()`，丢掉最后一轮（就是这一轮），监听者收到 `turn_dropped`；本轮压缩过也一样（见疑点 1） | 调用 | `TurnResult(text="", tool_calls=[])` |
| `cancelled`（取消或停止） | 任务被 `cancel()`，或者工具、中间件抛了 `StopRequested` | 同上 | 调用；`on_turn_end` 自己又被取消时会吞掉这个取消 | 原来的异常重新抛出（`CancelledError` / `StopRequested`） |
| 其他异常 | `ModelError`，或者中间件、hook、运行信息回调、指令片段抛出的异常 | **不回滚**，本轮已写入的内容保留 | 不调用 | 异常抛出 |

| 实测情况 | 结果 | 位置 |
|---|---|---|
| 模型调用中 `task.cancel()` | 历史回滚为空，调用 `on_turn_end(cancelled)`，然后抛出 `CancelledError` | `emerge/agent/loop.py:146-153` |
| 工具执行中 `task.cancel()` | 工具被打断，整轮回滚 | `emerge/agent/loop.py:146-153` |
| 工具抛 `StopRequested` | 整轮回滚，然后抛出 `StopRequested` | `emerge/agent/loop.py:146-153` |
| 第 2 次模型调用抛 `ModelError` | 历史保留 `U, A(calls), T`，不调用 `on_turn_end` | `emerge/agent/loop.py:136-158` |
| 中间件的 `wrap_tool_call` 在 3 个调用中的第 2 个抛异常 | 历史保留 `A(3 个调用), T[c1]`，c2、c3 没有结果（疑点 4） | `emerge/agent/loop.py:204` |
| `on_turn_start` 里被取消或抛异常 | 不回滚，本轮输入留在历史里（疑点 6） | `emerge/agent/loop.py:138` |
| 本轮压缩之后被取消 | 丢掉的仍是最后一轮；写摘要把这一轮切开过时，切点之前的部分留在摘要里（见疑点 1） | `emerge/agent/loop.py:143, 149` |
| 被取消之后循环自身的状态 | `_closing=False`，`_inflight=None`，`ctx.usage` 里保留已完成调用的用量 | `emerge/agent/loop.py:157-158, 222-223` |

### `close_turn()`

决策记录［阶段 8］（HANDOFF.md:779）要求关闭时保留这一轮已经做完的部分。代码的做法是把模型调用放进单独的 task，`close_turn` 只取消这个 task；再用 `current_task().cancelling()` 区分"关闭"和"整轮被取消"。

| 调 `close_turn()` 时循环在做什么 | 结果 | 位置 |
|---|---|---|
| 正在生成模型回复（包括正在为压缩写摘要） | 取消那个单独的模型调用 task；回复不写入；以 `closed` 结束（生成回复的情形实测）；写摘要被取消时历史不改写 | `emerge/agent/loop.py:132-134, 217-220` |
| 回复已写入，但第一个工具还没开始 | 在第一个工具前发现关闭标记，回复里的所有调用都补一条 `NOT_EXECUTED_CLOSED`（`"not executed: the session closed before this call ran. Call it again if it is still needed."`，`emerge/agent/loop.py:51`）；以 `closed` 结束 | `emerge/agent/loop.py:198-201` |
| 某个工具正在执行，后面还有调用 | 正在执行的工具做完，结果照常写入；同一回复里还没执行的调用各补一条 `NOT_EXECUTED_CLOSED`；以 `closed` 结束，不再调模型（实测 3 个调用：c1 的结果保留，c2、c3 补了结果） | `emerge/agent/loop.py:198-201` |
| 正在执行回复里的最后一个工具 | 工具做完，结果写入；下一次迭代开头发现关闭标记，以 `closed` 结束，不调模型（实测） | `emerge/agent/loop.py:168-169` |
| boundary hook 正在执行 | hook 返回后再检查关闭标记；如果 hook 返回了 `False`，按取消处理 | `emerge/agent/loop.py:167-169` |
| 同时还有 `task.cancel()` | 取消优先（`current_task().cancelling() > 0`）：整轮丢弃，抛出 `CancelledError`（实测） | `emerge/agent/loop.py:218-221` |
| 当时没有正在进行的轮 | 关闭标记一直留到下一轮结束，下一轮在第一个边界就以 `closed` 结束，一次模型都不调（实测，疑点 5） | `emerge/agent/loop.py:132, 157-158` |
| 重复调用 | 没有额外效果 | `emerge/agent/loop.py:132-134` |

### `continue_turn()`

| 情况 | 处理 | 位置 |
|---|---|---|
| 历史为空 | 和 `run_turn` 一样 | `emerge/agent/loop.py:117-118` |
| 历史不为空 | 把输入（一条或一组，同 `run_turn`）追加到最后一轮末尾（监听者收到 `messages_appended`），每条发一次 `agent.message(user)`，然后接着跑 | `emerge/agent/loop.py:119-123` |
| 预算 | `iterations` 和 `executed` 从 0 开始计 | `emerge/agent/loop.py:163-164` |
| 续跑被取消 | 整个最后一轮都丢掉，包括续跑之前的部分（实测） | `emerge/agent/loop.py:143, 149` |
| 续跑被关闭 | 全部保留 | `emerge/agent/loop.py:208-209` |
| 用在哪里（交接点） | 主 Agent 重开会话时，用它继续上次被关闭的那一轮 | `emerge/agent/agent.py:411-417, 449, 462` |

### 事件

| 事件 | 时机 | payload 字段 |
|---|---|---|
| `agent.message` | `run_turn` / `continue_turn` 把输入写入历史之后，每条输入一次 | `role="user"`，`text`（只有文字，图片不在事件里） |
| `agent.message` | 每次回复写入历史之后，且回复有正文或思考时 | `role="assistant"`，`text`、`reasoning`（都是整段；没有的那个为 `""`） |
| `tool.started` | 在工具中间件链的最内层，查找工具之前 | `tool`、`call_id`、`arguments` |
| `tool.finished` | `invoke` 返回之后（工具不存在、参数错误、工具抛异常时也发） | `tool`、`call_id`、`is_error`、`content`、`images`（工具交给模型的图片路径） |

- 事件的 `run_id` 取自 `ctx.run_id`；`callbacks=None` 时不发事件（`emerge/agent/loop.py:262-264`）。
- 这些事件是 agent 转录的来源：TUI 的对话和节点视图、节点的 `node.log` 都用 `emerge/runtime/transcript.py` 从它们做出同样的条目。
- 不发事件的有：运行信息、hook 追加的消息、补的 `not executed` 结果、被中间件拦截的工具调用。压缩的 `agent.compacted` 由 `CompactionMiddleware` 发，不是循环发的（见"压缩"一节）。
- `model.started` / `model.token` / `model.finished` / `model.usage` 由 `ModelClient` 用它自己的 callbacks 发出；表示整轮开始和结束的 `agent.turn` 事件由主 Agent 发出（`emerge/agent/agent.py:470, 489`）。

## skills.py

skill 跟着 agent 的代码走，放在它旁边的 `skills/` 文件夹里，随包发布：robot_agent 节点的 agent 是 `emerge/nodes/robot_agent/skills/`。工作区里没有 skill。`SkillStore(文件夹)` 在构造时读入其中全部 skill，之后不再访问磁盘；robot_agent 的 agent 在节点启动时建一个。主 Agent 现在没有 skill，也就没有 `use_skill`。

### 结构

| 字段/方法 | 含义 | 约束/默认 |
|---|---|---|
| `Skill.name` | 名字，按名查找时用 | 取 frontmatter 的 `name`；缺失或为空时用文件名（去掉 `.md`） |
| `Skill.description` | 什么时候该用这个 skill | 取 frontmatter 的 `description`；缺失时为 `""` |
| `Skill.body` | 正文：frontmatter 后面的部分，strip 过 | |
| `Skill.summary()` | 一个名字和描述相同、`body=""` 的副本 | `Skill` 是 frozen dataclass |
| `SkillStore(skills_dir)` | 构造时一次读完 | |
| `list()` | 所有 skill 的 `summary()`，按注册顺序（也就是文件名顺序） | |
| `get(name)` | 返回完整的 skill，找不到返回 `None` | 精确匹配，区分大小写（实测 `get("ALPHA")` 返回 `None`） |
| `in` / `len()` | 是否存在 / 一共几个 | |

### 加载

| 情况 | 处理 | 位置 |
|---|---|---|
| `skills_dir` 不存在，或者不是目录 | `glob` 什么都找不到，得到空的 store，不报错 | `emerge/agent/skills.py:41` |
| 扫描范围 | `skills_dir.glob("*.md")`，按路径排序。不进子目录；`.MD` 不匹配（Linux 区分大小写）；以点开头的 `.hidden.md` 会被读入（实测） | `emerge/agent/skills.py:37` |
| 有一个名叫 `x.md` 的目录 | 读取时抛 `IsADirectoryError`（属于 `OSError`），记 warning 后跳过（实测） | `emerge/agent/skills.py:60-64` |
| 文件不是 UTF-8 | 抛 `UnicodeDecodeError`，记 warning 后跳过（实测） | `emerge/agent/skills.py:60-64` |
| 文件不是以 `---` 开头（前面有空行，或者带 UTF-8 BOM） | 记 "has no YAML frontmatter" warning 后跳过（实测） | `emerge/agent/skills.py:15, 65-68` |
| frontmatter 是空的（`---` 下一行紧接着 `---`） | 正则要求中间至少有一个换行，匹配不上，当作没有 frontmatter，跳过（实测） | `emerge/agent/skills.py:15` |
| 结尾的 `---` 后面有空格，或者在文件末尾且没有换行；CRLF 换行 | 都能识别（实测） | `emerge/agent/skills.py:15` |
| 名字重复（区分大小写） | 记 warning，保留文件名排在前面的那个 | `emerge/agent/skills.py:41-43` |
| 加载之后磁盘上的文件变了 | 不会重新读，只有新建 `SkillStore` 才读得到 | `emerge/agent/skills.py:32-44` |

### frontmatter 解析（手写的最小解析，不是 YAML）

| 写法 | 解析结果 | 位置 |
|---|---|---|
| `key: value` | 在第一个冒号处切开，`value` 做 strip，所以值里可以有冒号（实测 `"Quoted: with colon"`） | `emerge/agent/skills.py:85-89` |
| 值两端是成对的 `"` 或 `'` | 去掉这对引号（实测），里面的转义不处理 | `emerge/agent/skills.py:93-96` |
| 缩进的行，且前面已经有 key | 用空格接到上一个 key 的值后面（实测） | `emerge/agent/skills.py:82-84` |
| 第一行就缩进（前面还没有 key） | 当成普通的 `key: value` | `emerge/agent/skills.py:82, 85-89` |
| `description: >` 后面跟缩进的多行（YAML 折叠块） | 不支持，得到的值是 `"> first line second line"`，`>` 保留在里面（实测） | `emerge/agent/skills.py:82-89` |
| 列表（`tags:` 后面跟 `  - x`） | 拼成 `"- x - y"`；除了 `name` 和 `description`，其他键都被忽略（实测） | `emerge/agent/skills.py:82-84` |
| 空行，或者以 `#` 开头的行 | 跳过（实测） | `emerge/agent/skills.py:80-81` |
| 行尾的 `# 注释` | 不去掉，成为值的一部分（实测得到 `name: trailing-spaces # inline comment`） | `emerge/agent/skills.py:88-89` |
| 不缩进、也没有冒号的行 | 跳过（实测）；之后的缩进行仍然接到上一个 key 上 | `emerge/agent/skills.py:85-87` |
| 同一个 key 写了两次 | 后面的覆盖前面的 | `emerge/agent/skills.py:89` |
| 带引号的值被续行续接 | 去引号只在第一行做（第一行的引号不成对就保留），续接之后不再去 | `emerge/agent/skills.py:83, 89` |

交接点：skill 渐进披露，正文不放进 system，也不放进运行信息。agent 启动时 `make_use_skill_tool(store)`（`emerge/agent/skills.py`）做出 `use_skill` 工具，工具描述里列出 `store.list()` 返回的名字和描述；调用时用 `store.get(name)` 返回 `"Skill <name>:\n\n<body>"`，名字不存在时抛 `ToolError`，变成错误结果。工具闭包住 store，不取 `ctx.deps`，所以哪个 agent 都能用。一个 skill 都没有时它返回 `None`，不注册这个工具。

## memory.py

两种 memory，主 Agent 和节点 Agent 用同一套（模块 docstring 写全了规矩）：

| | 全局 memory | 单任务 memory |
|---|---|---|
| 内容 | 用户预制的操作经验：工作区 `memory/MEMORY.md`，图用 `![说明](图.png)` 引用，路径相对 `memory/` | Agent 过程中总结的经验（`experience`）和对任务的记忆（`task`） |
| 谁写 | 只有用户 | 只有它的 agent，用三个工具 |
| 在哪 | 工作区，所有对话、所有 agent 一份 | agent 自己的文件夹下的 `task_memory/memory.json`：主 Agent 在对话文件夹，节点 Agent 在实例文件夹 |
| 怎么进上下文 | 固定开头里，紧跟 system 的一条 user 消息 | 工具结果追加在末尾；写摘要时整份接在摘要后面，清旧观测时这些旧结果只剩说明 |

### `load_global_memory(path, session_dir)`

| 情况 | 处理 |
|---|---|
| 文件不存在，或 strip 后为空 | 返回 `None`，固定开头里就没有这条消息 |
| 消息的样子 | 第一块是固定的标题（`_GLOBAL_MEMORY_HEADER`："[Global memory] …"），之后按原文顺序交替：图之前的文字（图的说明接在后面）、图本身 |
| 图 | 按内容（sha256）复制进对话文件夹的 `global_memory/`，消息里写副本相对对话文件夹的路径。模型层每次发请求都重读图片文件，复制是为了用户中途改图时，正在跑的 agent 发的还是原来那张；同一张图只存一份。先写临时名再改名，几个节点 Agent 同时启动、同时复制也读不到半截文件 |
| 引用的图不存在 | 打一条 warning，那段 `![…](…)` 原样留在文字里 |
| 只有空白的文字块 | 去掉（Anthropic 拒收空白文本块） |

### `TaskMemory(session_dir, agent_dir)`

放在 `agent_dir` 下的 `task_memory/` 里：主 Agent 传对话文件夹，节点 Agent 传实例文件夹。

| 方法 | 做什么 |
|---|---|
| `add(kind, text, images)` | 加一条；`images` 是 `(文件, 说明)`，各自按内容复制进 `folder`；交出副本路径 |
| `edit(number, text)` | 换掉一条的文字，图不变 |
| `delete(number)` | 删一条；图片文件留着，历史里的工具结果可能还引用它 |
| `render()` | 整份内容：`[Task memory]`，然后 `Experience:`、`Task:` 两节，编号连续（经验在前），每张图一行 `image <路径>: <说明>`；某节为空写 `none` |
| `images()` | 所有条目的图片路径，顺序同 `render` |

- 文件就是全部状态：每次调用都读 `memory.json`，改了就整个写回。编号按 `render` 的顺序，删掉一条后后面的往前挪。
- 编号不存在时抛 `ToolError("no entry 9; the last entry is 2")`，空的时候是 `the task memory is empty`。

### 三个工具（`emerge/tools_library/memory.py`）

`make_task_memory_tools(task_memory)` 做出 `add_memory(kind, text, images)`、`edit_memory(number, text)`、`delete_memory(number)`，闭包住这个 agent 的 `TaskMemory`，和 `make_use_skill_tool` 一个做法。每个都返回整份最新内容（`render()`），`add_memory` 带图时，结果里附上这几张副本，memory 全文里写着每张图的路径和说明。报错：内容为空、图片出了对话文件夹（同 `read_file` 的路径规则）、不是图片、文件不存在、`kind` 不对、编号不存在。

### 为什么不破坏缓存

- 全局 memory 在固定开头里，agent 活着期间一字不变；Anthropic 的断点打在它的最后一块（见模型层 `_cache_breakpoints`），同一种 agent 在不同对话、不同实例之间共用这段缓存。
- 单任务 memory 从不放在开头：写入只在对话末尾多一条工具调用和结果，前面的请求是后面的前缀（验收脚本按 OpenAI chat、OpenAI responses、Anthropic 三种格式转出来比过）。写摘要本来就要改写固定开头之后的部分，这时把它接在摘要后面，不额外断缓存。

## `emerge/agent/__init__.py` 的导出

| 来源 | 从 `emerge.agent` 导出的名字 |
|---|---|
| `context.py` | `ContextBuilder`、`Compactor`、`RequestBuilder`、`call_model` |
| `loop.py` | `AgentLoop`、`FinishReason`、`TurnResult` |
| `messages.py` | `History`、`HistoryListener`、`Turn` |
| `memory.py` | `MemoryKind`、`TaskMemory`、`load_global_memory` |
| `middleware.py` | `AgentMiddleware`、`CompactionMiddleware`、`MiddlewareChain`、`PromptCacheKey` |
| `permissions.py` | `PERMISSION_MODES`、`Approval`、`ApprovalRequest`、`Approver`、`Decision`、`PermissionMode` |
| `skills.py` | `Skill`、`SkillStore`、`make_use_skill_tool` |
| `state.py` | `TurnContext`、`TurnLimits` |
| `tool.py` | `Tool`、`ToolResult`、`Toolset`、`error_result`、`tool` |

- 上面这些在 `import emerge.agent` 时立即导入。主 Agent 的名字（`MainAgent`、`Session`、`Inbox` 等）通过模块级 `__getattr__` 在第一次访问时才导入，导入后存进模块全局，之后不再经过 `__getattr__`（`emerge/agent/__init__.py:30-58`）。实测 `import emerge.agent` 之后，`emerge.runtime`、`emerge.storage`、`emerge.graph`、`emerge.agent.agent` 都没有被加载；访问不认识的名字抛 `AttributeError`。
- 没有从包导出、要从子模块导入的名字：`SUMMARY_PREFIX`、`CLEARED`、`Compaction`、`COMPACT_PROMPT`、`Instruction`、`strip_thinking`、`NOT_EXECUTED_CLOSED`、`BoundaryHook`、`TurnInput`、`ModelHandler`、`ToolHandler`、`NeedsApproval`、`OldResult`。
- 依赖方向：这八个模块（加上 2026-11-25 的 `memory.py`）只 import `emerge.models`、`emerge.callbacks`、`emerge.events`、`emerge.exceptions`、`emerge.config` 以及彼此（用 grep 核对过；`emerge.config` 只有 context.py 用，取 `CompactionConfig`，它自己只依赖 `emerge.exceptions`），符合计划的硬性要求。同样在导入包时加载的 `permissions.py` 也只 import 其中的 `middleware`、`state`、`tool` 和 `emerge.models`。

## 疑点（待核实）

### 可能的 bug 和没处理的情况（4–7 实测过；1–3 按现在的代码推断）

1. **写摘要把当前轮切开之后再取消，这一轮没有全部撤掉。** 取消时 `AgentLoop` 调 `History.drop_current_turn()`，丢掉最后一轮（`emerge/agent/loop.py:143, 149`），不记下标，所以本轮做过压缩也丢得对：清旧观测不改轮的划分，历史里也不会留下没有结果的 tool_call。但写摘要的切点按步算，可以落在当前轮中间：切点之前那部分（包括这一轮的输入）已经写进第 0 轮的摘要，取消只丢掉切点之后留下的部分（`emerge/agent/messages.py:92-98, 113-125`）。之后的请求里，摘要还讲着这一轮被取消之前做过的事。主 Agent 里对应的情形是：本轮某次模型调用前写了摘要、切点落在本轮，之后用户中断。
2. **精确计数在压缩、取消之后都清空，不会拿一对对不上的值去估算。** `after_model` 在每次响应后记下这次发出的消息条数和 `input_tokens`（`emerge/agent/middleware.py:161-164`）；做了压缩就清空记录（`emerge/agent/context.py:209, 231`），这一轮被取消也清空（`emerge/agent/middleware.py:166-170`）。模型调用以 `closed` 结束或抛 `ModelError` 时历史没有回滚，之前记下的前缀仍然是后面请求的前缀，可以接着用。
3. **写摘要之后，可能重复追加一条相同的运行信息。** `rebuild_preamble` 清空 `_last_info`（`emerge/agent/context.py:82-86`），让被写进摘要的运行信息能再追加一次；但如果最后追加的那条落在原样留下的最近 `keep_steps` 步里，它还在，下一次请求又追加一条相同的。前缀没有被破坏，只是多了一条消息。清旧观测不清 `_last_info`，不会这样。
4. **在两个工具调用之间发生的非取消类异常，会在历史里留下没有结果的 tool_call。** `_drive` 只处理 `_Cancelled`、`CancelledError` 和 `StopRequested`（`emerge/agent/loop.py:141-153`）。如果中间件的 `wrap_tool_call` 或 boundary hook 在同一回复的两个调用之间抛异常，实测历史为 `A(calls=[fast, fast, fast]) T[c1]`。主 Agent 把这样的轮记为 `error`，会话回到 idle（`emerge/agent/agent.py:476-486`），之后的请求都会带着这两个没答复的调用。`StaleCallGuard` 现在只比较意图计数，不再检查路径，不会抛异常（`emerge/agent/agent.py:134-138`）；`Approval` 会把 `tool.approval` 抛的异常转成错误结果（`emerge/agent/permissions.py:95-98`），但界面给的 `approver` 抛的异常不接（`emerge/agent/permissions.py:106`），按代码推断这是主 Agent 里能触发的地方（未实测）。`ModelError` 不会造成这种不配对，因为它在调模型时抛出，那时所有工具结果都已经写入了。
5. **没有轮在进行时调用 `close_turn()`，会影响下一轮。** `_closing` 只在 `_drive` 的 `finally` 里清除（`emerge/agent/loop.py:132, 157-158`）。实测下一轮一次模型都没调就以 `closed` 结束。主 Agent 只在本轮 task 还没结束时才调用它（`emerge/agent/agent.py:425-426`），所以目前不会触发。
6. **`on_turn_start` 中被取消或抛异常时不回滚。** `notify_turn_start` 在内层 `try` 外面（`emerge/agent/loop.py:138`）。实测用户消息留在历史里，`on_turn_end` 也不调用。现有的中间件都没有覆盖 `on_turn_start`，所以目前不会触发。
7. **仅位置参数在定义工具时不报错，但这个工具永远调用失败。** `_args_model` 不检查参数的种类（`emerge/agent/tool.py:187-196`）；`fn(**kwargs)` 会抛 `TypeError`（`emerge/agent/tool.py:117`）。以下划线开头的参数现在定义时就由 Pydantic 抛 `NameError`，不再是"定义成功、调用失败"，只是报出来的不是 `ToolError`（实测）。
8. **工具返回的图片路径不存在时，会让历史"中毒"（只实测了读图这一步会报错）。** `ImagePart` 的路径在工具这一层不检查（`emerge/agent/tool.py:260-261`）。下一次组装请求时，provider 读图抛 `ModelError`（`emerge/models/base.py:186-188`）；`retry_stream` 对 `ModelError` 不重试，这一轮失败。这条工具结果已经在历史里了，按代码推断，之后每次请求都会再失败一次，直到压缩把它清掉（清旧观测把图换成路径，或写摘要把它并进摘要）。

### 与计划、决策记录不一致的地方

9. skill 正文的注入方式：计划（`phase-03-agent-core.md:54`）和决策记录［阶段 3 补充］（HANDOFF.md:160）都说通过 `context.py` 的运行信息回调追加；代码里是 `use_skill` 工具返回正文（`emerge/agent/tools/catalog.py:58-82`），`skills.py` 只提供 `list` 和 `get`。阶段 8 的记录说明了这一改动（HANDOFF.md:821）。
10. 计划写 checkpoint hook（代码里现名 boundary hook）"在每次调用模型前和每个工具执行前调用，用来在末尾追加新消息"（`phase-03-agent-core.md:98`）。但如果在同一回复的工具结果之间插入消息，tool_call 和结果就不再相邻了（Anthropic 要求 tool_result 排在 user 消息的最前面，见 `emerge/models/providers/anthropic/messages.py:186-187` 的注释）。循环不检查这一点（`emerge/agent/loop.py:197`），主 Agent 的 hook 自己避开了（`emerge/agent/agent.py:496-498`）。
11. 精确计数的来源：计划写的是在 `on_turn_end` 里用 `TurnResult.usage` 更新（`phase-03-agent-core.md:74`）；代码在每次响应后（`after_model`）用这次响应的 `input_tokens` 更新，不用 `TurnResult.usage`；`on_turn_end` 只在这一轮被取消时清空记录（`emerge/agent/middleware.py:161-170`）。决策记录（HANDOFF.md:153）说明了不用 `TurnResult.usage` 的原因。
12. 决策记录里的方法名和代码对不上：HANDOFF.md:148 写的是 `append` / `truncate` / `replace_prefix`，HANDOFF.md:155 写的是 `regenerate()`；代码里对应的是 `append_messages_to_current_turn` / `drop_current_turn` / `replace_messages` 和 `summarize`（`emerge/agent/messages.py:65, 92, 103, 113`）和 `rebuild_preamble()`（`emerge/agent/context.py`，2026-11-25 前叫 `rebuild_system_prompt()`）。
13. 工具描述的来源：决策记录［阶段 3］`@tool`（HANDOFF.md:149）写的是"首段作 description"；代码现在取 docstring 去掉参数段后的全部内容，并且要求每个参数都有 `Args` 条目、描述不能为空，否则定义时抛 `ToolError`（`emerge/agent/tool.py:84-86, 193-194, 219-229`）。
