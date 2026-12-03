# 代码风格

写代码之前读一遍，写完按最后一节逐条自查。这里的规则来自两处：一是这个仓库现有代码的写法（新代码要和它读起来像一个人写的），二是用户评审时反复提出的要求。用户对代码要求很严，"能跑"远远不够。

拿不准时，先找仓库里做同类事情的代码，照着写。`robot/base/client/robot_client.py`、`emerge/tools_library/robot.py`、`emerge/agent/tool.py`、`emerge/runtime/run.py` 是好的样板。

## 1. 总则

- **新代码要像原来就在那里。** 结构、命名、docstring 的口吻、报错的格式，都跟周围的代码一致。不要带进别的项目的习惯。
- **每样东西只有一个来源。** 同一个事实（一份说明、一个常量、一条校验、一种格式）只写在一处，别处引用它。发现同样的逻辑出现了两次，就把现有代码重构成共用的一份，不要再并排写一个新版本。
- **校验只做在一层。** 入口校验过的东西，下游就信任它，不再重复检查。
- **删干净。** 被取代的实现、不再用的定义、注释掉的代码、没人读的文件，直接删掉。不留 `TODO`、不留"以后再删"、不留兼容别名。
- **改名跟着行为走。** 函数做的事变了，名字也要改；改名后用 grep 把所有调用处、docstring、文档、提示词一起改掉。

## 2. 命名和术语

- **一个概念只用一个词**，代码、docstring、注释、报错、文档、提示词里都一样。仓库里已经定下的词：

  | 用这个 | 不要用 |
  |---|---|
  | body（本体） | robot、embodiment、agent 混着指本体 |
  | arm、camera、action type | |
  | tick（拍号）；回合的环境步数是 `steps`、`step_limit`（status.json），和拍号是两回事；RoboDojo 的配置项沿用它自己的 `step_lim` | frame、timestep、step 混用 |
  | run、node、instance（`<id>@v<版本>`） | job、task、worker |
  | outcome（节点声明的结局） | result、status 混着指结局 |
  | main agent，id 是 `main_agent` | orchestrator、planner |
  | connection（两个节点互发消息的边，图文件里的 `connected`）；peer（连着的节点）；request（`Node.Request`，连着的节点发来的请求） | link、channel、mailbox 混着指连接 |
  | conversation；代码里是 `session_dir`、`session_id` | |

  要引入新词之前，先 grep 看有没有现成的说法。

- **名字要具体。** 用 `run_id`、`node_id`、`session_dir`，不用泛泛的 `id`、`data`、`info`、`obj`。
- **不加多余前缀。** 类型里已经说明的就不再重复：`Run.status`，不写成 `Run.run_status`。
- **不加类型后缀**：不用 `_dict`、`_list`、`_str`、`Value`、`Class`。
- **大小写**：模块常量 `UPPER_CASE`，内部的加 `_`（`_SECTION`）；内部函数和方法以 `_` 开头；类用 `CapWords`。
- **异常类**：错误以 `Error` 结尾（`ToolError`、`NodeError`）。表示控制流信号的不加后缀（`StopRequested`、`InputClosed`、`ArmHeld`）。新异常先看 `emerge/exceptions.py` 或 `robot/base/errors.py` 里有没有含义合适的父类。

## 3. 函数和结构

- **只被调用一次的小逻辑直接内联**，不要单独抽函数。例外只有三种：
  - 按类型分派的各个分支；
  - 多步流水线里的每一步；
  - 作为参数交出去的函数（比如 `needs_approval=_send_action_approval_text`）。
- **不要嵌套函数**，除非是闭包本身就是要的东西（比如 middleware 的 `handler`）。
- **少一层就少一层。** 没有中间代码的嵌套 `if` 合并成 `and`；只用一次的中间变量直接 return；能用推导式就不写"空列表加循环 append"；查"有没有"用 `any()`，不用标志变量加 `break`。
- **跟默认值相同的参数不传。**
- **`x or default` 只在假值确实不合法时用**；`0`、`""`、`[]` 是合法值时，写成 `x if x is not None else default`。
- **正则、`TypeAdapter` 这类构造一次就够的对象，放在模块级常量里。**
- **类里方法多时按职责分段**，用仓库现有的分隔线：

  ```python
      # -- reading -----------------------------------------------------------------------
  ```

- 一行不超过 120 个字符左右（现有代码的上限）。仓库没有配格式化工具，**不要顺手重排你没改的代码**。

## 4. 类型

- 所有函数签名都写全类型，包括返回值。
- 用新写法：`X | None`、`list[str]`、`dict[str, Any]`，抽象类型从 `collections.abc` 导入。不用 `Optional`、`List`、`Dict`。
- 新文件开头加 `from __future__ import annotations`，和大多数现有文件一致。只在类型检查时用到的 import 放进 `if TYPE_CHECKING:`。
- **取值固定的一组字符串用 `Literal`**，不用裸 `str`。
- **类型写到真正会出现的那些。** 一个值总会被赋值，就去掉 `| None`。
- `Any` 只用在内容确实不定的地方，比如驱动决定的动作参数，或者 JSON 的透传。
- **类型已经保证的事，不再写运行时检查。** `assert x is not None` 只在类型检查器看不出、但逻辑保证成立时用来收窄类型。
- 不写 `# type: ignore`。真要写，就在同一行注明错误码和原因。

## 5. 数据模型

- **跨进程、进库、给模型看、从文件读的结构**，用 Pydantic `BaseModel`，加 `model_config = ConfigDict(extra="forbid")`；不可变的记录再加 `frozen=True`。字段说明写在字段上方的注释里，给模型看的写在 `Field(description=...)` 里。
- **只在进程内用的小记录**，用 `@dataclass(frozen=True, slots=True)`。
- **接口形状**（比如 `NodeContext`、`LibraryDeps`）用 `Protocol`，属性用 `@property` 并写 docstring。

## 6. 错误处理

- **不过度防御。** 不为不会发生的情况加检查、兜底、重试；不为"万一"包一层 try。内部逻辑出错就让它抛出来。
- **只捕获具体的异常。** `except Exception` 只能出现在边界处，比如工具包装、节点进程入口、回调分发、加载用户代码。出现时要在同一行注释写明为什么这里必须兜住：

  ```python
  except Exception as e:  # a broken module is a startup error, not a node failure
  ```

- **`StopRequested` 是 `BaseException`**，不要吞掉它：要清理就按名字捕获，清理完再抛出。
- 转换异常时用 `raise ... from None`（不需要原始栈时），或 `from e`（需要时）。
- **报错信息**：
  - 小写开头，不加句号；
  - 名字用 `!r` 引起来；
  - 说清楚是什么东西、哪里不对；能说的话，加上该怎么办或有哪些可选项：

  ```python
  raise NodeError(f"node {cls.name!r}: outcome {outcome!r} is not a valid name")
  raise RobotError(f"no body {body!r}; the robot's bodies are {body_names(self.session_dir)}")
  ```

- **给模型看的错误和说明**（工具返回值、工具报错），只提调用方能用的东西；共享库里的报错不提某个 agent 私有的工具。

## 7. Docstring

docstring 用英文、完整的句子，写给读代码的人；工具的 docstring 是写给模型的。

- **模块 docstring 每个文件都要有**，而且是最重要的一段。它说明：
  - 这个模块是什么、负责什么、不负责什么；
  - 它守着哪些规则（不变量）、和谁打交道；
  - 必要时给一两行用法示例。

  规则多时，可以排成对齐的小表，参照 `robot_client.py` 开头那张 who / own / held / busy 表。
- **函数和类的 docstring 说"它是什么、交出什么"**，写成名词短语或陈述句，不写 "This function..."：

  ```python
  def body_names(session_dir: Path | str) -> list[str]:
      """The bodies of the conversation's robot, by name: those its simulation has described. Empty before it has."""
  ```

  ```python
  class Run(BaseModel):
      """What a caller sees of a run."""
  ```

- **写签名和实现里看不出的东西**：返回值的结构、单位和坐标系（"metres"、"in the body's own frame"）、什么时候返回 `None`、会抛什么、有什么副作用、调用时要注意的顺序。不要复述参数名和类型。
- **会抛的异常用句子写进正文**（"Raises BodyViolation for an arm that is not the body's"），不另起 `Raises:` 段。
- **`Args:` 段只给工具用**：`emerge/agent/tool.py` 把它拆成参数说明发给模型，缺了会被拒绝。普通函数不写 `Args:`。
- 标识符一律用反引号：`` `RobotClient` ``、`` `ctx.deps` ``。
- 改了行为，docstring 跟着改。读 docstring 得到的信息必须和代码一致。

## 8. 注释

- **只写代码里看不出来的东西**：
  - 为什么这样做，或者为什么显而易见的写法是错的；
  - 守着的不变量、外部约束、取舍。

  不要用注释复述代码在做什么。
- **常量和字段上方用一行注释说明含义**：

  ```python
  # Statuses a run does not leave while this service holds it.
  ENDED_STATUSES = frozenset({"finished", "stopped", "closed"})
  ```

- **只描述现在的约束**，不写历史（"以前是……后来改成……"）。历史归 git 和 `docs/robot-interface.md` 开头的更新记录管。
- 引用其他代码时写符号名或文件路径（`graph/validation.py`），不写行号。
- 不留注释掉的代码，不留 `TODO`。

## 9. import 和模块边界

- import 放在文件顶部，按标准库、第三方、本仓库分三组。除非是为了延迟加载重依赖或避开循环 import，否则不放进函数里。
- 守住依赖方向（见 SKILL.md 第 2 节）。动手前想清楚新代码属于哪一层；不要为了方便，从下层 import 上层。
- 包的公开名字在 `__init__.py` 里导出，增删时同步改导出列表。
- 删掉不用的 import。

## 10. 日志和输出

- 用模块级 `logger = logging.getLogger(__name__)`，参数用 `%s` 传，不用 f-string 拼。
- 库代码里不 `print`。
- 运行中的事实优先作为事件（`emerge/events.py`、`CallbackManager`）发出去，不往日志里塞。

## 11. 改动的样子

- **一次改动只做一件事，但要把这件事做彻底**：代码、docstring、注释、文档、提示词、导出列表一起到位，grep 确认旧说法一处不剩。
- **没被要求的不改。** 不顺手重命名、重排、"优化"跟这件事无关的代码。看到别处有问题，告诉用户，不擅自修。
- **不改 driver 接口、公开接口来迁就内部实现。** 必须改时先说理由。
- 新增的文件、函数、参数，每一样都要说得出是谁在用。没人用的就不加。

## 12. 写完自查

逐条过一遍，有一条不满足就先改掉：

1. 新代码和周围的代码读起来像同一个人写的吗？
2. 有没有只调用一次、本该内联的小函数？有没有不该有的嵌套函数？
3. 有没有为不会发生的情况加的检查、try、兜底、重试？
4. 同一个事实是不是只有一个来源？有没有并排的两份实现？
5. 被取代的代码、旧名字、旧说法删干净了吗？grep 过了吗？
6. 术语和第 2 节的表一致吗？有没有引入新词？
7. 每个签名都有完整类型吗？有没有多余的 `| None`、`Any`、`# type: ignore`？
8. 每个新文件都有模块 docstring 吗？docstring 说的和代码做的一致吗？
9. 注释是在解释"为什么"，还是在复述"做什么"？
10. 报错信息格式对吗：小写开头、名字用 `!r`、说了怎么办？
11. 依赖方向守住了吗？`__init__` 的导出列表同步了吗？
12. diff 里有没有跟这件事无关的改动？
