# 一段动作程序怎样运行

在已有的 EMERGE 会话中，同时启动一个操作节点和一个编程节点。两者之间只有连接，不加相互等待的启动边。编程节点只读当前本体的观测和操作经验，收到请求才写程序。操作节点仍可逐步操作。

```python
graph = (
    GraphBuilder(app.registry)
    .add_node("operator", "robot_agent", params={"body": "right", "task": "Inspect the block and try one pickup."})
    .add_node("author", "coding")
    .connect_nodes("operator", "author")
    .build()
)
run = await app.runtime.start_run(graph)
```

## 请求和交付

操作节点用现有的 `send_to_node` 向 `author` 发送 `request`。填入 `name`、`body`、`arm`、`goal` 和 `poses`。位姿以本体为坐标系，格式为米和单位四元数 `[x,y,z,qw,qx,qy,qz]`。首次请求的 `previous` 为 0。等待时用 `wait_for_message`，预览到达后检查本体、臂、位姿、版本、源程序和图。

例如操作节点从观测中量出 `pre`、`close`、`lift` 三个目标后，可以请求下面这一段。开度门限用于 X5 积木试验，别的物体应重新选择。

```python
grip(1, 0.9, 1)
move("pre", 1.5, 8)
move("close", 0.8, 6)
grip(0, 0.21, 0.90)
move("lift", 1.5, 8)
stay(3)
```

- `grip(command, low, high)` 发开度指令。动作结束后的实测开度必须在闭区间内。X5 夹空时通常读到约 0.19。
- `move(name, cm, degrees)` 查请求中同名目标，动作结束后检查位置误差和四元数最短夹角。上限分别为 5 cm 和 30°。
- `stay(steps)` 等 1 至 10 拍。只允许位置字面量和一层 `for _ in range(n)`，n 取 1 至 3。展开后最多八步。使用语法树解析，不执行任意 Python。

`dry_run` 读取这一拍的臂状态，把目标投到相机上，分别报告目标深度和该像素当前的实测深度。视野外或无深度时对应值为 null。尚未执行的动作结果是未知的。空跑不发动作，也不模拟碰撞。`deliver_program` 把源程序、请求、读数和版本写进 `programs/<key>/program.json`，用原有的夹爪网格生成 `preview.png`。数字是动作序号，虚影表示第一次计划合爪处的张开姿态。

## 调用和改版

操作节点单独占住目标臂，持有的臂中只能有这一条处于空闲状态。在同一拍调用 `run_program(author, name, version, digest)`，其中 digest 是消息显示的 12 位摘要。调用前复核完整摘要和接收者。每步通过现有 `send_action` 等待结果，失败或超过门限立即停止。程序只尝试一次。停止节点会打断后续步骤，已发送的动作无法撤回。图的运行授权沿用原机制，摘要用来识别版本。

操作节点把结果记入 `trials/<key>/trial.json`。可用 `request_revision` 回传实际试验和指定步骤应当停止还是继续的要求。例如对第 4 步的空夹，传 `after=4, expected="stop"`。作者调用 `revise_grip(after=4, low=0.21, high=0.90)` 只改这一处检查，也能用 `dry_run` 重写全段。

复查从第一个动作起逐项核对动作类型与实参。变动发生后的记录不能当成新版本的实测结果。明确违背已有要求会挡住交付，证据不足时要重新观察，执行前须明确设置 `accept_unverified`。同一作者实例在内存中保留各程序的上一个版本和已收到的试验。实例结束后文件仍在会话里，不自动恢复旧调用权限。

### 读懂修正提示

修正请求会列出可比较的夹爪读数。空跑时可以检查 `grip_evidence`。其中 `after` 从 1 开始计算展开后的所有动作，等待和移动也各算一步。只有动作及之前的实参相同、前面的检查通过、给定动作确实执行完成时，才会列入对应读数。

假设一次合爪后开度为 0.20，应当停止，另一次为 0.24，应当继续。当其他读数允许时，下限可取的范围为 `0.20 < low <= 0.24`。收到的 `must_include` 和 `must_exclude` 分别标明必须接受和排除的读数。仅有停止样例时无法确定接受区间位于哪一侧。需要排除的值位于两个必须接受的读数之间时，`conflict` 提示单一区间无法满足全部要求。作者仍须根据观测选取检查条件并重新空跑。

## 验证

在仓库根目录用 Python 3.11 和已安装的项目环境运行。每轮选择新的输出目录。前四条命令使用本地脚本化模型和测试驱动，不需要 API 或 GPU。

```bash
python -m unittest discover -s tests -v
out="$HOME/emerge13/runs/local-test"
python -m tests.check_coding "$out"
python -m tests.compare_revisions "$out" "$out/ablation"
```

在已配置 RoboDojo、X5 和官方 `stack_blocks` 评测布局的 GPU 主机上，可以改用真实物理和相机。工具调用顺序仍由本地脚本控制，固定目标取自布局文件，避免把视觉定位波动混入程序检查的对比。在有权使用 Isaac Sim 且已同意许可的环境中运行。

```bash
for i in 0 1 2; do
  for mode in center above; do
    for guard in broad guarded; do
      python -m tests.run_coding_scene "$HOME/emerge13/runs/block-$i-$mode-$guard" \
        --layout "$i" --mode "$mode" --guard "$guard"
    done
  done
done
```

`center` 把目标设在积木中心上方 3 mm，`above` 再升高 65 mm。两个版本分别从新场景运行。`broad` 的合爪检查接受 0 到 1，结束后请求修订。另一次启动的 `guarded` 使用修订后的检查并重新交付。每个输出目录的 `result.json` 分别记录合爪读数、是否发出抬升、积木中心高度变化、任务自身的成功标记。评估器单独读取场景文件，将最终升高至少 4 cm 作为这段动作的抬升判据。抬升一块积木仍未完成整项堆叠任务。

已有程序修正实验的记录时，运行 `python -m tests.ablate_coding 路径/repairs.jsonl` 可以离线复核。它按实际工具参数重建候选程序，保持动作序列和其他检查不变，再核对合成读数。程序无效、未能交付或未通过全部留出读数，都会计入未通过。这一项只检验检查条件，物理任务的结果另由仿真环境给出。
