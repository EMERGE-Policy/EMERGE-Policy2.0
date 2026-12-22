# 动作前后对比

将 `before_after` 和操控同一本体的 `robot_agent` 同时放入图，用 `connected` 连接。完整的可解析示例见 [graph.json](../tests/before_after/graph.json)。比较节点只读快照，不占臂，不调用模型，不要求操作者发请求。一个节点观察一个本体，每条臂每次动作分别反馈。

## 输入和输出

- `body` 必填。可选参数 `empty_limit` 是完全合爪时空夹读数的上界。ARX X5 默认 0.20，其他本体未标定时输出不确定。物理测试夹具按自身行程取 0.02。
- 客户端在发送动作时保存 `sender`。仅凭 `holder` 无法找到发出动作的节点，因为允许不占臂发指令。每次执行的最后一拍在最新 `state.json` 发布前写好本体自己的 `obs/<tick>/execution.json`。执行过程中没有快照的拍号不会被猜测。
- `RobotClient.read_execution(tick)` 返回 `before_tick` 及按臂组织的 `actions`。每项含 id、run、sender、action_type、parameters、status。初始或中断时没有完整配对，返回 None。时间线遇到缺档就停止回溯。节点不读调试历史、场景存档、其他本体的指令或任务分数。
- 每 100 ms 检查一次状态。积压时按拍号逆向找回、正向处理，同一实例通过游标去重。只向属于当前 run 且仍连接的发起操作节点发送。底层绘图和计算在线程中执行，操作节点不等待。所有相连的操作节点结束后返回 done。重建比较实例时可能重放同一 run 的先前记录，消息携带 action_id 便于识别。
- 消息携带两个拍号和定量摘要。引用目录 `comparisons/<tick>-<action_id>/` 存放 `metrics.json` 和可用时的 `comparison.png`。蓝色为测得的抓取中心，橙色为可逆匹配中的一条真实对应。厘米读数来自三维计算，箭头仅表示投影。两张图像共用同一相机几何时才画跨拍箭头。

## 数值与限制

夹爪位移在本体系计算，角度是相对旋转的最小角。move_ee 和 ego 系列输出末端指令残差。move_joints 与 go_home 按 RoboDojo 的关节约定提供最大关节误差。驱动完成指令不代表零误差，任务容差由操作者决定。

局部表面以动作前抓取中心 9 cm 邻域为起点，优先固定 RGB-D 视角。利用夹爪网格屏蔽手指，生成灰度变化超过 20 和三维变化超过 1 cm 的像素占比。在局部选择最多 40 个角点，以 19×19 图块做归一化相关匹配。保留分数至少 0.82、与次峰差至少 0.06 且反向误差不超过 1.5 px 的点。两端各自反投影后取三维位移中位数。8 mm 范围内至少 3 点且占比至少 65% 才给估计。位移不超过 8 mm 记为 stationary，夹爪也移动超过 8 mm 且两位移向量相差不超过 15 mm 记为 co_moving，其他有效运动记为 moved。深度缺失、视角变化、纹理不足、对应冲突会给 unknown，不补零。

仅在明确要求完全合爪、动作完成且空夹标定已知时，读数不高于上界给 empty_like。高于上界 0.02 且相较动作前收窄超过 0.01 给 contact_possible。灰区保留 uncertain。没有合爪命令时为 not_requested。一个局部表面可能属于桌面或邻近物，不能保证目标身份。大旋转、重复纹理、遮挡和没有夹爪网格时的手指运动都可能误导估计。

## 复现

在仓库根目录和独立 Python 环境中运行。常规节点只依赖项目核心包。MuJoCo 只用于本目录的可选测试，在仓库已有环境中可跳过第一条。按顺序运行，输出目录须为新目录。

```bash
python -m pip install -e . "mujoco==3.3.7"
python -B -m unittest tests.before_after.test_comparison -v
python -B -m tests.before_after.physics results/physics
python -B -m tests.before_after.evaluate results/physics results/evaluation
```

最后一条也可以直接使用已提供的物理快照，不启动 MuJoCo。Windows 测试包为上游 Unix 文件锁和权限位提供仅限该测试进程的适配。上游生产环境安装仍按仓库 README 执行。

物理测试使用 MuJoCo 的双指平移夹具、带表面图案的自由刚体和固定俯视相机。通过真实 RobotClient、仿真循环、写盘线程、RuntimeNodeContext 和内存消息回执运行。用 1 ms 物理步积分，每 40 步对应一个项目拍号。先合爪 15 拍，再平移抬升 25 拍。独立评估器以方块中心上升超过 3 cm 作为本实验的提起标签，节点从不读取该标签。测试不覆盖生产多进程总线、模型服务、RoboDojo/Isaac Sim 或实机。

评估程序计时包括读盘、网格遮罩、估计和写图，不含轮询或跨进程传输。噪声测试只对 6 个正常提起样本的两拍光轴深度添加零均值独立高斯噪声，沿同一像素射线更新坐标。每档复用 10 个随机种子序列，零噪声重复是对照。统计有效估计覆盖率和有估计时的三维误差。
