# 怎么验证

写完代码、汇报之前读这份。

## 顺序

1. 先用假驱动或脚本化的假模型端到端跑通。
2. 能跑真实环境时，再在真实 RoboDojo 上跑一次。
3. 汇报时如实说：跑了什么、结果是什么、哪一步没跑。测试没过就贴输出。

## 临时文件放哪

验收脚本、临时文件、演示数据一律放在 `/data/yuqingchi/tmp/<任务名>/` 下。不要放系统的 `/tmp/`，也不要放进仓库。

## 现成的验收样板

照着写新的验收脚本时可以参考：

- `/data/yuqingchi/tmp/emerge-library/check_library_tools.py <临时目录>`：在假仿真上，主 Agent 和两个"节点 Agent"调用同一套 library 工具。检查以下几点：
  - 读本体不需要 run。
  - 动手的身份取自各自的 deps。
  - 别人占着的臂，占不到、也发不了动作。
  - 主 Agent 没有 run 时，报错是它自己的话。
  - 用 `main_agent` 当节点 id 会被拒绝。
  - `StaleCallGuard` 起作用。
- `/data/yuqingchi/tmp/emerge-agent-node/check_robot_agent.py <临时目录>`：节点进程里的 agent 要请求配置里的模型，所以它在本机起一个假的 OpenAI chat_completions 接口（流式），主 Agent 和节点 agent 都按脚本回话；配上假仿真和真实应用，放三个 robot_agent。检查：
  - 工具清单、旧图换成文字、主 Agent 消息进对话、提问拿到回答、内置 skill 读得到；主 Agent 没有 `use_skill`。
  - 结局入库；没调 `finish` 记为 failed；`finish` 填了没声明的结局会报错。
  - 模型调用进行到一半时停止，几秒内记为 stopped，臂被放开。
  - trace 里有节点的工具事件；TUI 的 `ViewState` 主对话不混入节点事件，节点视图（实时和从 trace 补回）内容正确。
- `/data/yuqingchi/tmp/emerge-node-log/check_node_log.py <临时目录>`：同样的假模型接口（回复带思考）、假仿真和真实应用，放一个 robot_agent、一对用端口通信的非 agent 节点和一个会抛异常的节点。检查：
  - 每个实例目录有 `node.log` 和 `process.log`；`node.log` 里有思考、回复、工具调用和结果（含图片路径）、收发的消息、logging/print/warnings/traceback、状态变化，没有 httpx 行。
  - trace 里没有 `model.token`，`agent.message` 带 reasoning。
  - TUI 实时的节点转录、从 trace 补回的、`node.log` 三者条目一一对应；主 Agent 重开后思考也在。
  - 节点的 WARNING 进了主进程日志；TUI 渲染时通信、日志、状态用各自的样式。
- `/data/yuqingchi/tmp/emerge-library/check_main_agent_turn.py <临时目录>`：脚本化的假模型加假仿真，驱动真实的主 Agent 跑一整轮。检查组装后的工具、deps、`TurnContext`、事件盖戳是否都对。

## 启动

```bash
conda activate EmergePolicy2.0
emerge
```

- `emerge` 的入口是 `tui.cli:main`。stdin 不是终端时进入 headless 模式。
- 权限模式：在 TUI 里按 Shift+Tab，或输入 `/permissions`，在 `ask` 和 `full` 之间切换。headless 时，`ask` 模式下需要批准的调用一律拒绝。

## 本机的坑

- 默认的 `https_proxy` 会劫持 localhost。连本地服务时要设 `no_proxy=localhost,127.0.0.1`。
- pip 下载慢时用阿里云镜像直连：`-i https://mirrors.aliyun.com/pypi/simple/`。
- RoboDojo 启动要 4～10 分钟（inotify 配额被占满），超时放宽到 20 分钟。
- GPU 同时最多用 4 张，超了评测进程会被成批关掉。
