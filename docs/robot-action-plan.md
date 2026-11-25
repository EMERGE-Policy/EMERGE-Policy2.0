# 机器人动作集扩展方案

更新记录：

- 2026-11-25：全局 memory 做好了（工作区的 `memory/MEMORY.md`），第 4 项不用再等，第 3 项做完就能画图放进去。
- 2026-11-25：定下四项：`move_ee` 改用避障规划、`go_home`、夹爪视角的增量动作、夹爪方向示意图。都还没做；示意图要等静态 memory 做好。

这份文档只记三件事：要加什么、各做什么用、做到哪了。具体怎么实现，动手时再写进这里。动作做出来以后，agent 读到的说明以驱动里的 `ACTIONS` 为准，也就是写进 body.json 的那份；文件格式、`RobotClient`、驱动接口如果有变化，记在 `docs/robot-interface.md`。

## 0. 现状

RoboDojo 的本体现在有四种动作：`move_joints`、`move_ee`、`set_gripper`、`stay`，定义在 `robot/robodojo/driver.py` 的 `ACTIONS`。

- `move_ee` 先解一次逆运动学，再在关节空间里走直线。所以末端走的是弧线，也不避障。
- 没有回原位的动作。agent 不知道原位的关节值，只能凭记忆把手挪回去。
- 所有位姿都在本体系里，要给绝对值。微调时 agent 得先把"再往前一点"换算成本体系的坐标和四元数。

## 1. 总览

| # | 加什么 | 做什么用 | 状态 |
|---|---|---|---|
| 1 | `move_ee` 改用避障规划 | 手臂伸向物体时绕开桌子 | 已定，未做 |
| 2 | 回到原位：`go_home` | 做完任务一步回到开局姿态，满足 RoboDojo 的回原位判定 | 已定，未做，先做这个 |
| 3 | 夹爪视角的增量动作（12 个） | 最后几厘米的微调和做完后后退，agent 只填厘米或度数 | 已定，未做 |
| 4 | 夹爪方向示意图 | 让 agent 看着腕部相机画面就知道该用第 3 项的哪个动作 | 已定，未做，等第 3 项 |

## 2. `move_ee` 改用避障规划

- **是什么**：动作名、参数都不变，还是给一个末端目标位姿。变的是手臂怎么走到那里：改用 RoboDojo 自带的 cuRobo 规划路径（`third_party/RoboDojo/env/planner_manager/curobo_planner.py` 的 `plan_path`）。RoboDojo 官方 L3 的 `move_eef` 用的就是它。
- **做什么用**：手臂伸向物体时不扫过桌面，也不会因为逆运动学解换了分支而穿到桌下。
- **限制**：cuRobo 的碰撞世界里只有桌子，桌上的物体避不开。
- **不动的**：`RobotDriver` 接口、`RobotClient`、工具都不改，只改 RoboDojo 驱动内部。

## 3. 回到原位：`go_home`

- **是什么**：一个新动作，不带参数。手臂的 6 个关节回到开局姿态，夹爪保持当前状态。原位的关节值写死在驱动代码里：RoboDojo 里 ARX X5 的初始关节 6 个都是 0（`third_party/RoboDojo/env/robot_manager/robot_config/x5.py:24`）。
- **什么时候用**：任务做完、末端已经离开被操作的物体以后，直接调用。
- **为什么要有**：RoboDojo 的 54 个任务配置里，有 47 个把"两臂回到原位"写进了成功条件（`all_robot_back_to_origin` 或 `is_robot_back_to_origin`，放在 `reward_manager.check` 的列表里，列表里每一项都满足才算成功）。判定标准是：末端位置每个方向和原点差不超过 15 cm，姿态差不超过 20°；原点是回合开始时末端的实测位姿。东西摆好了、手不回去，也不算成功。
- **前提**：必须先离开物体。回原位的路上同样只避得开桌子。
- **实现时要确认**：各个布局开局时的实测关节是不是都是 0。

## 4. 夹爪视角的增量动作

- **是什么**：一组新动作。以夹爪当前的位置和朝向为准，往某个方向走几厘米，或往某个方向转几度。方向写在动作名里，agent 只填一个正数。平移时朝向不变；转动时末端位置不变，只改朝向。

| 动作 | 填什么 | 意思 |
|---|---|---|
| `move_forward` / `move_backward` | 厘米 | 沿手指指的方向前进 / 后退 |
| `move_left` / `move_right` | 厘米 | 往夹爪的左边 / 右边平移 |
| `move_up` / `move_down` | 厘米 | 往夹爪的上方 / 下方平移 |
| `turn_left` / `turn_right` | 度 | 原地向左 / 向右转头 |
| `tilt_up` / `tilt_down` | 度 | 原地抬头 / 低头 |
| `twist_left` / `twist_right` | 度 | 原地绕手指方向拧，像拧门把手；从夹爪后面顺着手指方向看，向左拧是逆时针 |

- **方向怎么认**：把自己当成夹爪，顺着手指指的方向看出去，那就是"前"；左右、上下都以此为准。body.json 的臂说明里已经定义了夹爪的轴：x 是手指指的方向，y 是两指闭合的方向，z = x × y。前后对应 x；左右、上下各对应哪根轴，实现时定下来，写进每个动作的说明。
- **做什么用**：
  - 最后几厘米的微调，比如"再往前一点、往左一点、手腕拧一下"。agent 不用换算坐标，也不用算四元数。
  - 做完后往回退，比如沿手指方向后退几厘米，再 `go_home`。
- **不用它的时候**：走向物体这种大移动，还是用 `move_ee` 加 `locate_pixels`。`locate_pixels` 给的点和 `move_ee` 要的位姿都在本体系里，看到哪个点就直接发哪个点，不用换算。
- **为什么只用来微调**：JustRUA 在 RoboDojo 上试过"相对当前位姿给偏移"，总分从 38.0 降到 33.9，撞到物体从 7 次增到 20 次。作者的解释是：模型读到的坐标全在世界系里，用偏移就要多做一次换算。这组动作只做小幅调整，方向用夹爪自己的方向词，再配上第 5 节的示意图，好让 agent 看到的方向和动作的方向一致。

## 5. 夹爪方向示意图

- **是什么**：一张图。画出第 4 节每个动作在夹爪上指向哪边，同时标出这些方向在腕部相机画面里各朝哪边。左右两只腕部相机的装法如果不一样，就分开标。
- **放在哪**：放进全局 memory：图存在工作区的 `memory/` 下，在 `memory/MEMORY.md` 里用 `![说明](图.png)` 引用。全局 memory 紧跟 system 放在每次请求的开头，内容一字不变，能命中缓存；主 Agent 和每个节点 Agent 都看得到（`emerge/agent/memory.py`）。
- **做什么用**：agent 看着腕部相机的画面，就知道该调哪个动作。
- **现在**：全局 memory 已经有了，等第 3 项的动作做出来就画图。在那之前，agent 只能从每个动作的说明文字里了解方向。

## 6. 讨论过、决定不做的

2026-11-24 讨论时提过，用户定下不做：

- `locate_pixels` 再给出点在夹爪系里的坐标。
- 动作结束时报到位误差、停止原因、夹爪实际开度。
- 带夹爪的 `move_ee` 先到位再动夹爪（现在两者同时动）。
- 单独一个让末端走直线的动作。
- 守护停止：碰到就停、夹住就停、走满若干拍就停。

## 7. 参考

讨论时看过的 RUA（Robot-Use Agent：让 LLM agent 通过工具调用操作机器人）工作：

- RoboDojo 官方 L3（本地 `third_party/RoboDojo/XPolicyLab/policy/GPT_6_Astra_Direct_EEF/`）：只有 `move_eef` 和 `give_up`。`move_eef` 用 cuRobo 规划，姿态按"相对竖直向下抓取"的角度给，同时给位姿和夹爪时，夹爪等手臂到位后才动。
- [JustRUA](https://arxiv.org/html/2611.16009)：以官方 L3 为起点，在 RoboDojo 上比较了几种动作接口。每次动作只走规划的前 20 步：34.7 → 38.0；加 pick、handover 这类语义动作：34.6，没提升；改用相对目标：33.9；一次发多个动作：42.0，作者说主要是省了决策次数。
- [uni-robot-agent](https://arxiv.org/html/2611.01560)：`move` 同时收位姿和夹爪，一边走一边查进度，到位、卡住或超限就停，报误差和停止原因。
- [OpenRUA](https://arxiv.org/html/2610.02459v1)：不给高层动作，agent 直接用 ROS 2 写闭环程序。它没有避障规划，有一次逆运动学解换了分支，手穿到了桌下。
- [CaP-X](https://arxiv.org/abs/2603.22435)：原语越高层，成功率越高；多轮交互能补回一部分差距。
- 夹爪 / 相机视角的动作表示：[Human-like Whole-Body Manipulation](https://arxiv.org/pdf/2507.17141)（ego 系的相对轨迹最好）、[Zeva-Ego](https://arxiv.org/pdf/2609.24411)（动作目标用模型观察时的那个视角表达）、[EgoLAP](https://www.researchgate.net/publication/415322798_EgoLAP_Learning_from_Egocentric_Human_Data_through_Language-Action_Reasoning)（"move left 2 cm, tilt left 10 degrees" 这类相机系语言动作）。
