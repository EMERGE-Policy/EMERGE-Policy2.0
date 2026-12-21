# 机器人底层接口（设计草案）

2026-12-21：动作记录补上发起节点和快照拍号，供 `action_comparison` 节点做异步的前后对比。`Action` 新增 `node`（`RobotClient.send_action` 从调用者写入，`run` 内哪个节点发的）、`before_tick`、`after_tick`；一次执行结束、快照写好以后，这三项写进这条动作的记录（结束后的 `action.json` 和 `history.jsonl` 都有）。被替换、被停止、换 run、仿真重启等没有完成一次执行的动作可以没有拍号。多拍执行在中途被打断（换 run 或被替换）时，下一执行开始前先补发当前状态的快照，`before_tick` 不会指向没有落盘的拍。完成的记录只写进 `history.jsonl` 的 `execution_id`、`execution_size` 标明同一批执行；`execution_size` 按本体分别计数，因为每本体有各自的 history；同批记录可能逐行追加，读的人要收齐这一批。`RobotClient` 新增 `read_history(after=0) -> (records, next_offset)`：从字节偏移读换行结尾的完整记录并交出下次的偏移，写到一半的行留给下次。`read_action` 仍是当前或最近一条动作；历史不再只给人看，节点也可以增量读。快照格式不变。新增的 `action_comparison` 只读节点见 README 第 3 项。

2026-12-04：RoboDojo 规划的路径避开头部相机看到的东西（6.2）。以前 cuRobo 的碰撞世界里只有桌子，模型只到手腕：起点终点都在牌上方 10 cm，路径中途照样沉下去扫过一排立着的麻将牌（make_kong v1、v2 各一次）。现在每次规划前，驱动用这一拍头部相机的深度建 2 cm 的方块（12 cm 以下的格子从桌面填实），去掉手臂自己（碰撞球 2 cm 内）和起点姿态碰到的、目标抓取点 6 cm 内的方块，和桌子一起交给规划器（路径和逆运动学两边）；工具连杆上多 128 个球位，放手指（按夹爪网格和读数）和夹着的东西（夹爪按指令合上、读数大于合空时，抓取点 8 cm 内的点）。RoboDojo 建规划器时给碰撞缓存留 4000 个方块。Isaac 自带的 warp 1.8.2 跑 cuRobo 的碰撞核函数，场景里不止桌子就非法访问内存，驱动在 Isaac 启动前先导入环境里装的 warp（1.11）。找不到路径的原因改成说明会撞到桌子或桌上的东西。仿真复现两次扫牌：原来碰动 2 张、推开 10 张，现在 0 张（一次绕开，一次报无路径）；每次规划多 1.4～2.9 s。试验在 `/data/yuqingchi/tmp/emerge-obstacle/`。

2026-12-04：RoboDojo 的 `stay` 多一个可选参数 `steps`（整数，至少 1，默认 1）：臂停在上一次的指令上走这么多拍，其间场景照常往前走，用来等场景里的事发生（比如 make_kong 等对手出牌），不用一拍一拍地调。说明里写明一般不填、只在等场景里的事时才填，每拍都算进任务的步数上限（RoboDojo 各任务 200 到不到 2000 步）。`steps` 不是至少 1 的整数时动作被拒（6.2）。

2026-12-03：RoboDojo 的 `go_home` 默认在回程开始时全开夹爪；中途脱困需要保持夹持时传 `open_gripper: false`（6.2）。

2026-12-03：RoboDojo 的 `move_ee` 和 ego 动作不再让 cuRobo 的 `plan_path` 挑终点关节。手指侧着指向另一条臂的位姿，`plan_path` 常挑底座转半圈、臂翻到另一侧的解（12-02 完整吐司 v5、v6 各遇到一次，之后附近的位姿都规划不到路；离线复现 3 次里 3 次、3 次里 2 次翻面）。现在驱动让 cuRobo 的逆运动学交出 32 个种子的全部解（`IK_SEEDS`），没有底座转动在 120°（`MAX_BASE_TURN`）以内的就换种子再解，最多 3 次（`IK_TRIES`），关节 1～5 各换到离起点最近的 2π 等价值，取最大关节变化最小的那组，再 `plan_joint` 过去；逆运动学一个解都没有时退回 `plan_path`。终点要底座转超过 120° 或任一关节转超过 π（手腕拧一整圈）的，动作失败，原因说明要绕底座甩过去或把手腕拧一圈。`go_home` 不受这个限制，是脱困的路。原来"`plan_path` 的路径转超过 π 才改用最近解"那条去掉。离线回放 2288 个历史动作：成功率 92.9% → 93.4%，底座转超过 120° 的 7 次 → 0，两种都成功的 2117 个里 2106 个终点不变（6.2）。`go_home` 的说明改成"步骤之间只在脱困时用"，`move_ee` 的失败原因多一种。

2026-12-02 晚：RoboDojo 设夹爪的动作（`set_gripper`，或带 `gripper` 的 `move_ee`、`move_joints`）走完自己的拍数后，停在最后的指令上接着走，等手指停下（一拍里读数变化小于 `FINGERS_STILL` = 0.01：到了开度，或夹在东西上）才结束，最多多走 `FINGERS_WAIT` = 25 拍。原来指令一到位动作就结束，手指还在半路：实测从全开合到 0，动作结束时读数 0.454，再 2 拍才到 0.185；从全合张到 1，结束时 0.621，再约 7 拍才到 0.99；节点拿到的状态和画面里手指没到位，下一个动作也就在手指没夹紧时开始了。臂的说明（`ARM`）写明：抓取点在指尖后约 1.3 cm，两指最多张开约 8.8 cm，全开读数 1，合空读数约 0.19 而不是 0（`gripper_scale` 是 -0.01～0.044 m，手指关节下限是 0，指令越过它是为了压紧中间的东西），夹着东西时两指相距约 (10.8 × 读数 − 2) cm（6.2）。

2026-12-02：录像打开时，`robot/recorder/` 里多了每个相机的最新画面 `<相机>_latest.jpg`，每秒覆盖几次，仿真跑着的时候就能看机器人在干什么（mp4 要等收尾才完整）。

2026-11-30：本体描述加上夹爪的形状，给画夹爪、查夹爪会撞到什么的程序用（emerge 的 `grasp_preview` 节点）。驱动接口新增可选方法 `gripper(arm) -> list[GripperPart]`，默认空（4.1）：夹爪一块块刚体，每块一个网格文件（trimesh 能读的格式，米）、开度为 0 时它在末端坐标系里的位姿 `pose`，和开度从 0 到 1 时它在末端坐标系里移动的距离 `opening`（不动的部分，比如手掌，为零）。底层启动时把网格拷进 `robot/<本体>/gripper/<臂>/`，body.json 多一项 `grippers`：`{臂: [{"mesh", "pose", "opening"}]}`，`mesh` 是相对对话文件夹的路径，驱动没描述的臂是空列表（2.1、2.8、4.6）。`RobotClient.read_body()` 交出时把 `mesh` 换成绝对路径（第 5 节）；`protocol/paths.py` 新增 `gripper_dir`。共享工具 `list_bodies` 交给模型时去掉 `grippers`，网格是给程序用的。RoboDojo 驱动从 X5A.urdf 读出 link6 和 joint7、joint8 带动的两根手指，关节值按 RoboDojo 自己的夹爪控制换算：开度 g 时主关节 = `gripper_scale` 的下限 + g ×（上限 − 下限），从动关节按 mimic 系数跟随；link6 在末端后面 `gripper_bias` 处（6.2）。

2026-11-29：共享工具库交给模型的观测不再带相机的内外参：`read_observation` 和 `send_action` 结束后附带的观测里，每个相机只有 `image`、`depth` 两个路径，加上 `extra`，图片照旧交给模型。内外参每次观测都跟着进历史、之后每次请求重发，是观测文字的大头，模型却很少用：按 tiktoken 的 o200k_base 数，扔瓶子成功案例里 80 次 `send_action` 的返回平均 708 token，去掉内外参后 299。observation.json 照旧存完整的内外参，`locate_pixels` 照旧在内部按图取同一拍的深度和内外参。新增共享工具 `read_camera_geometry(body, image)`，共 9 个：按一张相机图交回拍它那一拍的相机名、内参和外参，不带图，相机不测深度也能查。`RobotClient` 新增 `read_camera(image)`：按图找回拍它的那一拍、那个相机在观测里的记录（`{"camera", "image", "depth", "intrinsics", "extrinsics"}`），不是这个本体快照里的相机图就抛 RobotError；按图找同一拍、校验图属于这个本体只在这里做，`locate_pixels` 和 `read_camera_geometry` 都用它（2.5、第 5、7 节）。

2026-11-28 补充：共享图像工具 `image_process`（包括 `locate_pixels` 生成的标注图）按源图片拍号归档到 `images/<tick>/`，文件名包含调用节点名、时间和随机串。已加工图再次加工沿用拍号，多拍拼图取最新来源拍号，来源都没有拍号时放 `images/unassigned/`（2.1、第 5 节）。

2026-11-28：RoboDojo 驱动的关节路径改成从手臂实测的关节出发（`set_gripper`、`stay` 仍停在上一次的指令上，夹爪仍从上一次的指令出发）；`plan_path` 给出转动超过 π 的路径时，改用逆运动学解换到离起点最近的 2π 等价值、再 `plan_joint` 规划过去；`go_home` 回离起点最近的那个 HOME 等价姿态（6.2）。

2026-11-27 补充：共享工具库的 `send_action` 改为发完等动作结束再返回，像 computer-use 的动作带回截图：交回每条臂的动作怎么结束的（`status`、`result`），加上这个本体同一拍的状态和观测（和 `read_state`、`read_observation` 交出的一样，图片一并交给模型），agent 一次调用就发了动作、看到结果，不再反复调 `read_action` 等。等待在工具这一层，异步轮询，节点一停就取消；`RobotClient` 的方法照旧立即返回。发完时调用者自己还占着没有动作的臂（这个本体或别的本体上），底层要等它，等下去就是等自己，所以立即返回，说动作还没开始。`RobotClient` 新增 `held_without_action()`：这个节点占着、没有 pending 或 running 动作的臂。`read_action` 留给别人发的动作，和这样没开始的动作（第 5 节）。

2026-11-27：RoboDojo 的动作从 4 种扩到 17 种，方案和进度见 `docs/robot-action-plan.md`（6.2）。`move_ee` 改走 RoboDojo 自带的 cuRobo 规划的路径（`plan_path`），绕开桌子，找不到路径就失败；新增 `go_home`（用 cuRobo 的 `plan_joint` 回到写死在驱动里的开局关节 `HOME`，6 个都是 0，夹爪不动；说明里写明只在整个任务做完后用一次）和 12 个 `ego_` 动作（按夹爪自己的方向平移若干厘米，或绕抓取点转若干度；目标从末端的实测位姿算起，再像 `move_ee` 一样规划）。驱动在动作开始时算出一条从上一次指令出发的关节路径，拍数按路径的总行程算，每拍沿路径等距取点；路径是直线时和以前一样（6.2）。驱动不再自己解逆运动学。腕部相机的说明补上画面方向和夹爪方向的对应（6.2）。RoboDojo 的 manifest 去掉 `allowed_actions`，两个本体都能发驱动的全部动作，动作清单只在驱动的 `ACTIONS` 里（2.8、2.9）。删掉没有调用方的 `RoboDojoClient`（`robot/robodojo/client.py`），`robot.robodojo` 只导出 `RoboDojoDriver`；节点用 `RobotClient.send_action` 发 body.json 里列的动作（第 0、5、6、7 节）。实测：规划只管到手腕，cuRobo 的碰撞模型里没有手指，桌面比真实的低 2.5 cm；开局的折叠姿态往下走，PhysX 里臂会和自己碰上。这些情况规划得出、走不到，动作照样报 "Ran"（6.2、6.3）。

2026-11-25：只改 2.1 的目录树，机器人文件不变：工作区多了全局 memory `memory/MEMORY.md`，对话文件夹里的 `memory/` 换成 `global_memory/`（全局 memory 的图的副本）和 `task_memory/`（主 Agent 的单任务 memory）。

2026-11-24 补充：去掉 `robot/base/config.py` 和 `Config`。config.json 只由 `python -m robot` 读：构造驱动、记录启动之前先校验全部键（报错带上文件路径），`log_level`、`driver` 只在启动时用，其余四项作为关键字参数交给 `run_simulation(driver, session_dir, *, poll_interval=0.01, jpeg_quality=95, save_scene=True, record=False)`，取代原来的 `config` 参数；直接调用时只传要改的几项（2.10、4.8）。去掉 `capture.JPEG_QUALITY`，`cut` 的 `jpeg_quality` 改为必填，四项的默认值只写在 `run_simulation` 的签名里。config.json 的格式不变。同日早些时候：驱动注册表 `frontend/registry.py` 只登记驱动：两层的 `ENVIRONMENTS` 改为私有的 `_DRIVERS`，直接是「环境名 → `模块:类`」，比如 `"robodojo": "robot.robodojo.driver:RoboDojoDriver"`；对外只剩 `environment_names()` 和 `load_driver_class(name)`，用法不变，驱动照旧用到时才导入。去掉没有调用方的 `load_client_class()`，`robot`、`robot.base`、`robot.base.frontend` 不再导出它；环境的客户端（比如 `RoboDojoClient`）由用它的代码直接导入（第 7 节）。同日早些时候：`SimulationProcess` 改为 `SimulationProcess(session_dir, launch)`：前端把手上已有的 `Launch` 交给它，它不再读 `launch.json`，子进程 `python -m robot --session` 照旧自己读。子进程对象收为私有，前端只用 `status`、`tick` 和 `stop()`；`status` 交出 `SimulationStatus`，一次查询同时有阶段 `phase`（`starting` / `running` / `exited`）和退出码 `exit_code`（退出后才有），只看 status.json 的修改时间、不打开它；拍号仍由 `tick` 按需读；`stop()` 遇到已经退出的进程直接交出退出码。`robot` 新导出 `SimulationStatus`、`SimulationPhase`。TUI 的启动改为收到配置先 `record_launch` 再直接用这份配置，没收到才 `read_launch` 读一次（4.9）。同日早些时候：读取启动记录的接口改为 `read_launch()`（2.7）。CLI 入口的配置读取和日志设置内联到 `main()`，新建与恢复各自取得 `Launch` 后共用一次驱动加载。新建时先读配置、构造驱动，成功后才写 `launch.json` 并删旧场景；构造失败保留原记录和场景。构造时的 `TypeError` 直接保留 traceback（4.8）。

更新于 2026-11-24：机器人文件夹顶层的 `tick.json` 改名 `status.json`，除了拍号，还写这一拍的任务回合：`score`、`success`、`ended`、`end_reason`、`steps`、`step_limit`（2.11）。新增的这些只给人看，底层不据它做任何决定，`is_finished()` 和 `finish_on_episode_end` 照旧。驱动接口新增五个只读查询 `get_score()`、`is_success()`、`get_steps()`、`get_step_limit()`、`get_end_reason()`（4.2），和快照同一拍读；`ended` 由底层按 `end_reason` 是否为 null 得出。`protocol/paths.py` 的 `tick_path` 改名 `status_path`；`protocol/snapshots.py` 新增 `Episode`、`EndReason`，`publish_all` 多收一个 `Episode`。底层因 `is_finished()` 正常退出时，最后一拍没发过快照就补发，回合在长动作中途结束也能看到结果（4.6）。`launch.json` 和 `config.json` 的 `driver` 里写成 `null` 的项都等于没写（2.10）。RoboDojo：`get_extra` 只给 `instruction`，去掉 `steps`、`step_lim`；`step_lim` 不再默认 100000，不写就用任务自带的上限（比如 `stack_bowls_random` 800），`config.json` 去掉这一项（6.1）；恢复场景时，因步数用完而结束的回合 `env.success` 记为 false，以前是 true（6.2）。同日早些时候：动作不再带拍数和观测拍号，agent 不和拍号打交道。动作去掉 `step` 字段，读到旧记录里的 `step` 照样忽略（2.2）；RoboDojo 的动作去掉 `ticks` 参数和 `DEFAULT_TICKS`，驱动按动作幅度自己算拍数：受控部分从上一次的指令出发，每拍指令最多变 `max_joint_delta_per_tick`（关节，默认 0.034906585 rad）、`max_gripper_delta_per_tick`（夹爪，默认 0.1），这两项在 `config.json` 的 `driver` 里，构造时检查；不受控的部分沿用上一次指令；`stay` 走 1 拍；结果句子不再报拍数（6.2）。同一次执行里先走完的动作原地不动、在 action.json 里仍是 running，等最后一个动作走完、发了观测，才一起写结束：节点看到动作结束，读到的就是之后的世界，不用比拍号（第 3 节）。`RobotClient.send_action(actions)` 去掉 `step`，`locate_pixels(image, pixels)` 改收快照图的路径、按图找回同一拍的深度和内外参，返回 `{"camera", "points"}`；`RoboDojoClient` 各方法去掉 `step`、`ticks`。共享工具库：`send_action` 去掉 `step`，`locate_pixels` 改为 `(body, image, pixels)`，`read_state`、`read_observation` 去掉 `tick` 参数、交出去时去掉 `tick`（第 5 节）。`protocol/paths.py` 新增 `snapshot_tick`。2026-11-23：录像归底层。`config.json` 新增 `record`（默认 false）：打开后，底层在起始那一拍和之后每走一拍，都向驱动要一次图（`get_images()`），在自己的线程里交给 ffmpeg（`imageio-ffmpeg`），每个相机一个 mp4，按真实速度播放，存成 `robot/recorder/<开始录像的时间>_<相机>.mp4`（2.1、2.10、3、4.6、4.8）。驱动接口新增 `tick_seconds()`：一拍在仿真里是多少秒，录像的帧率就是它的倒数（4.1）。帧不取自快照：快照只在一次执行结束时发，仿真走一拍时也不一定渲染（RoboDojo 的 `take_action` 就不渲染），所以 `get_images()` 写明要交出按此刻的世界渲染的图（4.2）。驱动接口去掉 `folder` 属性（4.5）；RoboDojo 驱动去掉 `record` 参数和 RoboDojo 自带的回合录像，视频文件名里不再有 `success|fail|unfinished`（6.1、6.2）。同日早些时候：观测加上深度，末端位姿改为夹爪的抓取中心。驱动接口新增可选的 `get_depths()`，`get_images()` 不变；`get_extrinsics` 的相机系定为 OpenCV 光学系（x 向图像右、y 向图像下、z 沿视线），`get_ee_pose` 和动作里的末端位姿定为夹爪的抓取中心（4.2）。有深度的相机每拍存一个 `obs/<拍号>/<相机>_depth.npz`（float32，米，到像平面的距离），observation.json 每个相机多一个 `depth` 字段，相机不测深度时为 `null`（2.4）。RoboDojo 驱动打开了深度，外参换成 OpenCV 光学系，末端从 `link6` 改为它沿 x 前方 `gripper_bias` = 0.145 m 的抓取中心：`ee_pose` 的数值和以前不同（6.2）。`RobotClient` 新增 `locate_pixels(camera, pixels, tick)`，用深度把图上的像素换成本体系的点（第 5 节）；共享工具库多一个同名工具，共 8 个，并把画好标记的图交给模型；`read_observation` 也交出深度文件的路径。`protocol/frames.py` 新增 `matrix_pose(matrix)`（`pose_matrix` 的反函数），`compute` 一并交给 agent。2026-11-22：共享工具库的 `read_observation` 不再把图像路径从 JSON 里去掉，而是把 client 给的绝对路径换回相对对话文件夹的路径，写在每个相机的 `image` 里，图片本身照样交给模型（第 5 节）；`protocol/frames.py` 新增 `pose_matrix(pose)`（位姿的 4x4 矩阵，`matrix_to_body` 也改用它），emerge 的共享工具 `compute` 把它和 `pose_to_body`、`pose_to_world` 交给 agent 做坐标计算。2026-11-21：按代码改正。`RobotClient(session_dir, body, run=None, node=None)`：读（`read_body()`、`read_state`、`read_observation`、`read_action`）不要 run 和 node，占臂、放臂、发动作才要；本体信息改由 `read_body()` 读，不是属性；`send_action` 收 `{臂: {"action_type", "parameters"}}`；`read_observation` 交出绝对图像路径；补 `body_names()`。emerge 里调它的是共享工具库 `emerge/tools_library/robot.py` 的 7 个工具，以调用者的 `run_id`、`node_id` 作 run 和 node，主 Agent 是 `MAIN_AGENT_ID`（第 5、7 节）。2.1 目录树、2.3/2.4 例子按本体分文件夹、位姿在本体系；拍号取自 `tick.json` 和 `obs/`；失败判断写全（4.6）；场景与写盘同时存（2.6、第 3 节）；补 `config_path()`、`--robot-config`、manifest 自身校验、TUI 的"不要机器人"和启动提示、第 7 节的 `config.py`。2026-11-20：重置改成重启底层。TUI 的 `/reset` 停掉底层、把对话的 launch 再记一遍（删掉 `robot/scene`）、再启动，世界回到对话开始时的场景（2.7、4.9）；底层退出了（比如回合结束）也能重置。从哪个场景开始写进驱动配置（RoboDojo 的 `layout_id`），驱动 `start()` 起来就在这个场景上，`load_scene` 只用来恢复存档（4.4、4.5）。去掉 `robot/first_scene`、`python -m robot` 的 `--scene`、`SceneChoice.scene`，以及命令口 `command.json`（它只有重置一个命令）和只为它存在的 `lifecycle.py`（并进 `actions.py`）。同日早些时候：TUI 在底层没启动起来时，会在对话区弹出失败提示（4.9）。本体只在一处描述。底层启动时按 manifest，用驱动对每条臂、每个相机、每种动作的说明，给每个本体合成一份 `body.json`（2.8），节点和主 agent 了解本体都只读它；会话里不再写顶层的 `manifest.json`，也没有 `body.md` 了。驱动接口的 `describe`、`arm_names`、`camera_names`、`pose_parameters` 换成 `arms()`、`cameras()`、`actions()`（4.1），一种动作的说明和它哪些参数是位姿合在一个 `ActionSpec` 里；启动时多核对一项：manifest 的 `allowed_actions` 只能写驱动有的动作。`RobotClient.read_description()` 去掉，本体信息成了 client 的属性（第 5 节）。RoboDojo 的动作说明只留在驱动的 `ACTIONS` 里（6.2）。2026-11-06：RoboDojo 驱动可打开 RoboDojo 自带的回合录像，存进对话的 `robot/recorder/`（6.2 录像）；驱动多了 `folder` 属性（4.5）。早些时候：机器人文件名统一小写（`manifest.json`、`command.json`、`tick.json`、`body.json`、`action.json`、`state.json`、`observation.json`），`ROBOT.md` 改名 `body.md`，`actions.jsonl` 改名 `history.jsonl`；下面以前的记录里用的还是旧名。同日早些时候：加入本体隔离（见 2.9）：每个本体一个文件夹，`ACTION.json`、`STATE.json`、`OBSERVATION.json`、`ROBOT.md`、`obs/` 都在本体文件夹里，不再放在 `robot/` 顶层；`RobotClient` 构造时绑定本体；位姿用本体系；新增 `config.json`。2.1～2.8、第 4、5 节里按"整机一套文件"写的地方，以 2.9 为准。2026-11-04：TUI 搬到顶层，由它为每个对话启动底层（4.8～4.10）。接通 RoboDojo（第 6 节）。机器人文件改成每个对话一套，放在 `sessions/<对话>/robot/`；底层每走一拍就覆盖保存一次场景，启动时从这个场景文件恢复；节点不碰场景，场景操作走留给 TUI 的命令口 `COMMAND.json`。2026-11-03：本体状态和观测分成 `STATE.json`、`OBSERVATION.json` 两个文件。RoboDojo 部分对照 `third_party/RoboDojo`（`f57e163`）的源码核实过。

## 0. 一句话

每个对话有自己的一套机器人文件，放在对话文件夹 `sessions/<对话>/robot/` 下。一个底层进程服务一个对话。节点写 `action.json` 占臂、发动作，读 `state.json` 拿本体状态，读 `observation.json` 拿观测。底层只有一个时钟，按"发观测 → 节点决策 → 一起执行 → 全部做完再发观测"的循环推进仿真；"发观测"指在同一拍写出本体状态和观测这两个文件，它们都带拍号。动作只说要做什么，走几拍由驱动按幅度算。底层每走一拍就把整个场景覆盖保存到 `robot/scene`，进程被杀掉后再启动，会从这个文件回到原来的场景。节点不做场景操作；重置场景是 TUI 的事：停掉底层、删掉 `robot/scene`、再启动，世界回到对话开始时的场景。节点通过 `RobotClient` 读写这些文件。

## 1. 分工

```
节点 A（左臂）、节点 B（右臂）……   sessions/<对话>/robot/            底层（跑在仿真器进程里）
  占臂、发动作、等结果 ──写──▶  action.json       ──读──▶  按节拍推进仿真，回填结果
  读本体状态          ◀──读──  state.json        ◀──写──  仿真停下来时，同一拍写出本体状态
  读观测              ◀──读──  observation.json  ◀──写──  和观测
  了解本体            ◀──读──  body.json         ◀──写──  启动时写：臂、相机、动作，各自是什么
TUI
  选机器人和场景      ──写──▶  launch.json       ──读──▶  启动时读：用哪个驱动、从哪个场景开始
  重置：停、删、再启动 ──删──▶  scene             ◀─读写─  启动时有就读；每走一拍覆盖写
```

| 谁 | 负责 |
|---|---|
| 节点（用户写） | 什么时候占住、放开一条臂；什么时候发动作；动作还在 pending 时怎么等；怎么避免互相等 |
| TUI | 给每个对话启动、停止底层；记下用哪个驱动、从哪个场景开始（`launch.json`）；重置：停掉底层、删掉 `robot/scene`、再启动 |
| 底层 `run_simulation`（所有仿真器共用） | 启动仿真，有 `robot/scene` 就从它恢复；节拍：决定什么时候走一拍；停下来时上传本体状态和观测；标动作状态；每走一拍保存场景；退出时关闭仿真 |
| 驱动（每种仿真器一个） | 按配置在指定的场景里启动仿真环境，关闭它；说明每条臂、每个相机、每种动作是什么；拍观测；把两条臂的动作合成一拍推进下去（RoboDojo 就是一次 `take_action`）；把整个场景存成文件、从文件原样恢复 |

- 实际操作机器人的是图里的节点。节点类型还没做，这里不预设。
- 动作集不定：动作的类型、参数、结果内容都由驱动决定。
- 不提供任何真值。

## 2. 文件

### 2.1 放在哪

机器人文件和对话的 `runs/`、`task_memory/` 平级，每个对话一套，互不相干：

```
workspace/
  config.json  AGENTS.md  USER.md  memory/
  sessions/
    <对话>/                      对话文件夹，节点的 ctx.session_dir
      .emerge/  trace.jsonl  global_memory/  task_memory/  code/  runs/
      images/<拍号>/              图像工具生成的标注图、裁剪图、拼图，按源图片拍号归档
      images/unassigned/          来源都没有拍号的加工图，例如只加工参考图片
      robot/
        status.json              最新一拍的拍号和这一拍的任务回合，所有本体的快照都写完才写（2.11）
        launch.json              这个对话的底层怎么启动：驱动名和驱动配置，配置里写了从哪个场景开始（2.7）
        scene                    整个场景，底层每走一拍覆盖保存；重置时删掉
        simulation.log           底层作为独立进程运行时的输出
        recorder/                每个相机的录像，一拍一帧；还有每个相机的最新画面 <相机>_latest.jpg，每秒覆盖几次，跑着的时候看；config.json 打开 record 时底层写（2.10）
        <本体>/                   每个本体一个文件夹（2.9），比如 left/、right/
          body.json              本体是什么：臂、相机、动作，各自的说明，每条臂夹爪的形状（2.8）
          gripper/<臂>/           那条臂夹爪各部分的网格，body.json 的 grippers 指向它们（2.8）
          action.json            每条臂：谁在用、当前动作
          history.jsonl          结束了的动作，一行一个；调试和 action_comparison 读
          state.json             最新的本体状态
          observation.json       最新的观测
          obs/<拍号>/             每一拍的 state.json、observation.json、各相机的 .jpg，和测深度的相机的 _depth.npz
```

- 文件里出现的路径（比如图像和深度文件的路径）一律相对对话文件夹，和 2.0 的约定一样，主 agent 拿到就能用 `read_file` 打开；`RobotClient.read_observation` 交出去时换成绝对路径（第 5 节）。
- 一个底层进程只服务一个对话，启动时指定（见 4.8）。换对话就是换个参数重启底层；TUI 会替你做（见 4.9）。

下面以对话里正在跑的 run `R3` 为例：节点 A 管左臂，B 管右臂，当前是第 15 拍。

### 2.2 action.json

每个本体一份，每条臂两样东西：谁在用这条臂（`holder`），以及它的当前动作（`action`：正在做的，或者最近做完的那个）。

```json
{
  "left_arm": {
    "holder": {"run": "R3", "node": "A"},
    "action": {"id": "a3f9c2e17b04", "run": "R3", "node": "A", "action_type": "...", "parameters": {},
               "status": "running", "started_at": "2026-11-04T10:00:01.000Z"}
  }
}
```

动作的字段沿用 1.0 ACTION.md 的写法，多了 `run`，去掉了取消相关的字段。动作只说臂要做什么，不说做多少拍：拍数由驱动按动作幅度算（6.2）。读文件时不认识的键一律忽略：

| 字段 | 谁写 | 说明 |
|---|---|---|
| `id` | 节点 | 动作编号 |
| `run` | 节点 | 发这个动作的节点属于哪个 run（`ctx.run_id`） |
| `node` | 节点 | 在这个 run 里发动作的节点 id（`ctx.node_id`，即 `RobotClient` 构造时的 `node`） |
| `action_type`、`parameters` | 节点 | 动作类型和参数，由驱动定义 |
| `status` | 底层 | `pending` → `running` → `completed` / `failed` |
| `result` | 底层 | 一句人能读懂的话，由驱动给出 |
| `started_at`、`finished_at`、`duration_ms` | 底层 | 开始时间、结束时间、用时 |
| `before_tick`、`after_tick` | 底层（结束时） | 这次执行前后的快照拍号；没有完成一次执行的动作可以没有 |
| `execution_id`、`execution_size` | 底层（只进历史） | 同一批结束的一次执行共用一个 id；size 是该本体 history 内这个批次的记录数；没有完成一次执行的记录没有 |

- **holder**：谁在用这条臂，由节点写，记 run 和节点名；为 null 表示没人用。节点做完任务、不再发动作时，把它清成 null（即"放开"），底层就不再等这条臂。
- **没占住也能发**：没人占的臂也能接动作，只是仿真不会为它停下来等。被同一个 run 里别的节点占着的臂，发动作会被拒（`ArmHeld`）。
- **一次一个**：一条臂同时只能有一个没结束的动作，本 run 的动作还没结束时再发会被拒（`ArmBusy`）；新动作直接取代当前动作，所以文件大小固定，每拍读它的开销不随对话变长。
- **历史（调试和 `action_comparison` 读）**：每个动作结束时（完成、失败、换 run、重启、停止；重置也是停止再重启），底层往本体文件夹的 `history.jsonl` 追加一行完整记录（多一个 `arm` 字段）。一次执行走到最后一个动作结束、快照写好后，这一批结束的记录还带上 `before_tick`、`after_tick`：同一次执行的动作共用一对拍号；并带 `execution_id`、`execution_size` 标明同一批（size 只数这个本体的 history 行），记录可能逐行追加。动作本身没有走完一次执行（被替换、被停止等）时，拍号和这两个批次字段可以没有。只有底层写、只追加，不加锁，也不在每拍的读写路径上。节点用 `RobotClient.read_history` 读；`tail -f robot/left/history.jsonl` 也能看。
- **被取代**：节点可以用新动作顶掉别的 run 留下、还没结束的动作。底层记得上一轮看到的未结束动作，发现它不见了，就在 `history.jsonl` 里记一行 "Failed: replaced by another action."，历史不会漏。
- **换 run**：同一个对话里，主 agent 结束一个 run、再开一个新的，场景和拍号都接着用。上一个 run 的节点已经停了，它留下的 holder 和没做完的动作不能留给新 run：别的 run 占着的臂，对新 run 的节点来说算没人占；底层一看到新 run 的请求，就把旧 run 的 holder 清掉，把它没做完的动作记为 failed，结果写 "Failed: run ended."。
- **加锁**：两边写这个文件都要加锁，写完后整体替换。

### 2.3 state.json（本体状态）

机器人自身的状态，按臂组织，只有这个本体自己的臂（下面是本体 `left` 的）。

```json
{
  "tick": 15,
  "arms": {
    "left_arm": {"joint_positions": [j1, j2, j3, j4, j5, j6], "ee_pose": [x, y, z, qw, qx, qy, qz], "gripper": 0.9}
  }
}
```

| 字段 | 内容 |
|---|---|
| `tick` | 第几拍 |
| `arms.<臂>.joint_positions` | 关节角，单位 rad |
| `arms.<臂>.ee_pose` | 末端位姿 `[x, y, z, qw, qx, qy, qz]`，本体系（manifest 没写 `base_pose` 时是世界系），单位米 |
| `arms.<臂>.gripper` | 夹爪实测开度，0~1，1 = 全开 |

末端是夹爪的抓取中心：夹在两指之间的东西就在这个点上。动作里给末端的位姿（比如 RoboDojo 的 `move_ee`）也是这个点，所以从相机看到物体上的一个点（`locate_pixels`，第 5 节），就是夹爪要去抓它的位置。末端坐标系的各轴在夹爪上怎么朝，由驱动写在 body.json 里臂的说明中（2.8）。

### 2.4 observation.json（观测）

相机看到的外部世界，按相机组织，只有 manifest 列给这个本体的相机（下面是本体 `left` 的）。

```json
{
  "tick": 15,
  "cameras": {
    "cam_head":       {"image": "robot/left/obs/15/cam_head.jpg", "depth": "robot/left/obs/15/cam_head_depth.npz",
                       "intrinsics": [[fx, 0, cx], [0, fy, cy], [0, 0, 1]], "extrinsics": [[...], [...], [...], [...]]},
    "cam_left_wrist": {"image": "robot/left/obs/15/cam_left_wrist.jpg", "depth": "robot/left/obs/15/cam_left_wrist_depth.npz",
                       "intrinsics": "...", "extrinsics": "..."}
  },
  "extra": {"instruction": "..."}
}
```

| 字段 | 内容 |
|---|---|
| `tick` | 第几拍 |
| `cameras.<相机>.image` | 图像文件路径，相对于对话文件夹 |
| `cameras.<相机>.depth` | 深度图文件路径，相对于对话文件夹；相机不测深度时为 `null`。`.npz`，`np.load(路径)["depth"]` 是 H×W 的 float32 数组，单位米，和图像逐像素对齐，没测到的像素是 NaN |
| `cameras.<相机>.intrinsics` | 3×3 内参矩阵，单位像素 |
| `cameras.<相机>.extrinsics` | 4×4 外参矩阵，相机到本体系（没有 `base_pose` 时是相机到世界）；相机系是 OpenCV 光学系：x 向图像右，y 向图像下，z 沿视线向前 |
| `extra` | 驱动额外给的字段里，manifest 让这个本体看的那些 |

**像素怎么变成点。** 深度值 d 是到像平面的距离，也就是点在相机系里的 z，不是点到相机中心的直线距离。图上第 u 列、第 v 行的像素（都从 0 数，u 从左往右，v 从上往下），对应的点是：

- 相机系：`p_cam = [(u − cx)·d/fx, (v − cy)·d/fy, d]`，fx、fy（焦距）和 cx、cy（主点）取自 `intrinsics`，单位像素；
- 本体系：`p_body = extrinsics · [p_cam, 1]`。

例：RoboDojo 的头部相机 fx = fy ≈ 288.1，cx = 320，cy = 240；像素 (320, 400) 处 d = 0.70 m，相机系里是 (0, 0.389, 0.70)，再乘外参就到了本体系，和末端位姿在同一个坐标系里。`RobotClient.locate_pixels` 做的就是这件事（第 5 节）。腕部相机跟着臂动，用的是同一拍的外参，算法一样。

### 2.5 本体状态和观测的共同规则

- **同一拍**：本体状态和观测在同一拍一起拍，两个文件带同一个拍号；图像、深度、臂的状态、相机内外参都来自这一拍。
- **什么时候上传**：一次执行里所有动作都做完、仿真停下时上传一次。停着期间不重复上传，执行过程中也不上传。底层刚启动时也是停着的，所以启动后马上会上传一次。
- **拍号**：每走一拍加 1，只增不减，按对话计数。对话第一次启动底层时从 0 开始；之后底层重启，接着上次最后的拍号往下数（上次最后一拍加 1）；重置场景就是重启，拍号也不归零。
- **按拍号存**：每拍的内容存在 `obs/<拍号>/` 下：`state.json`、`observation.json`、各相机的 `.jpg` 和测深度的相机的 `_depth.npz`，存了就不再覆盖，底层重启也不清。`state.json`、`observation.json` 永远是最新一份的副本。图像路径里带着拍号目录，所以拿着一张图，就能找回和它同一拍的深度、相机内外参（`RobotClient.read_camera` 就是这样做的，`locate_pixels` 用它，第 5 节）。
- **写的顺序**：先把 `obs/<拍号>/` 下的文件写全，再换 `observation.json`，最后换 `state.json`。所以 `state.json` 一显示新拍号，这一拍的所有文件都已经就位：要和它配对的观测，就按它的拍号去读 `obs/<拍号>/observation.json`（`read_observation(state["tick"])`）。
- **约定**：位姿格式是 `[x, y, z, qw, qx, qy, qz]`；末端位姿和相机外参在同一个坐标系里：本体系（驱动给的是世界系，底层发布时换算，见 2.9）。夹爪取实测开度，范围 0~1，1 表示全开。
- **扩展**：驱动通过 `get_extra()` 往观测里加别的字段，放在 `observation.json` 的 `extra` 下，比如 RoboDojo 的任务指令。

### 2.6 scene（整个场景）

这个对话此刻的整个世界，用来在底层进程被杀掉、或者换对话后重新启动时，原样回到原来的场景。节点不碰它，也不需要知道它。

- **存什么**：回到一模一样的场景所需的全部东西，比如每个物体的位姿和速度、关节角和关节速度、布料和流体的状态、机器人上一次下发的指令、任务进行到哪一步。具体存什么、用什么格式，由驱动的 `save_scene` 决定，底层不看内容。
- **怎么来的**：对话第一次启动底层时、重置之后，`robot/scene` 都不存在，世界就是驱动 `start()` 按配置摆出来的初始场景（2.7）；走完第一拍才有 `robot/scene`。
- **什么时候存**：底层每走一拍（每调一次 `execute_action`）就调一次驱动的 `save_scene`，覆盖保存。仿真停着时世界不变，不用存。只留最新的一份。实测每拍约 2.5 ms，同步做。
- **快照写盘不拖慢节拍**：快照的 JPEG 编码和 json 由后台写盘线程按交给它的顺序写（`robot/base/simulation/writer.py`），这是 base 内部的事，驱动接口不变。仿真线程只在世界停住时调驱动的 `get_*` 取数据、拷一份交过去。一批动作结束时，动作的结束状态跟在快照后面由写盘线程写进 `action.json`；写完之前仿真不会再读 `action.json`，所以节点看到动作结束时，那一拍的快照一定已经能读到。
- **整体替换**：底层让驱动先存到同目录的临时文件，存完再整体替换 `robot/scene`。存到一半进程被杀掉，留下的仍是上一份完整的。
- **不拖慢节点**：最后一个动作做完的那一拍，仿真线程取完观测交给写盘线程（它先发观测、再写动作结果），自己接着存场景。存场景和写盘、节点思考同时进行，节点不用等它。`config.json` 的 `save_scene` 关掉时不存（2.10）。
- **什么时候读**：只在底层启动时读一次：`start()` 之后，有 `robot/scene` 就 `load_scene(robot/scene)` 接着跑，没有就从初始场景开始。

### 2.7 launch.json（底层怎么启动、从哪个场景开始）

前端（TUI 或命令行）写，底层启动时读。记的是这个对话用哪个驱动、驱动的构造参数；从哪个场景开始也是构造参数（RoboDojo 是任务 `task` 和评测布局号 `layout_id`），驱动 `start()` 起来就站在这个场景上。没有单独的"第一个场景"文件。

```json
{"driver": "robodojo", "config": {"task": "stack_bowls", "layout_id": 0, "env_cfg": "arx_x5", "layout_seed": 0}}
```

- **读取**：`read_launch(session_dir)` 读取 `launch.json`，没有记录就返回 `None`。
- **记录就是从头开始**：`record_launch(session_dir, launch)` 写 launch.json，同时删掉 `robot/scene`，下次启动从配置里的场景开始，不接着旧场景。底层还在跑的时候不要记录：它每走一拍都会再存一次 `robot/scene`。
- **重置**：停掉底层，把同一份 launch 再记一遍，再启动。世界回到对话开始时的场景；Isaac、RoboDojo、cuRobo 都是新起的，上一回合在仿真器里留下的状态一点不剩。TUI 的 `/reset` 就是这么做的（4.9），命令行再用一次 `--driver` 也是。底层进程已经自己退出（比如回合结束）时照样能重置。
- **为什么要重启进程**：同一个进程里做不到"先 close 再 start"。Isaac Sim 的 `SimulationApp.close()` 会调 `shutdown_and_release_framework()`，把整个 Kit 框架释放掉，同一进程里起不来第二次；RoboDojo 自己遇到 PhysX 致命错误时，也是 `close()` 之后 `os.execv` 换一个新进程。所以重置是旧进程里 `close()`、新进程里 `start()`，由管进程的前端来做。
- **重置时节点看到什么**：停的时候没做完的动作记为 "Failed: simulation stopped."；停着期间发的动作，新进程启动时记为 "Failed: simulation restarted."；所有 holder 清空，还要用臂的节点得重新 `hold`。拍号接着数，`obs/` 不清（4.7）。重置要重新起仿真器，和启动一样慢。

### 2.8 body.json

这个本体是什么。底层每次启动时写一次，放在本体文件夹里；节点和给本体分工的主 agent 了解本体都只读它（`RobotClient.read_body()`；emerge 的 agent 用共享工具库的 `list_bodies` 一次读到所有本体的这份文件），别处不再描述本体。

```json
{
  "base_pose": [-0.3, -0.45, 0.765, 0.7071, 0, 0, 0.7071],
  "arms": {"left_arm": "ARX X5 arm of a RoboDojo dual-arm robot (Isaac Sim): 6 joints, parallel gripper; joint speed limit 5 rad/s. Its end effector is the grasp point between the fingers: ..."},
  "cameras": {"cam_head": "fixed, above and behind the table", "cam_left_wrist": "on the wrist of left_arm, above its gripper, looking along the fingers: ..."},
  "actions": {
    "move_joints": "joints: 6 angles, rad; gripper: 0..1, optional, left out it keeps its last command. A straight line in joint space from where the arm is, not planned, ...",
    "move_ee": "pose: [x, y, z, qw, qx, qy, qz] of the end effector in this body's frame, metres; ...",
    "go_home": "...", "set_gripper": "...", "stay": "...",
    "ego_move_forward": "The direction is the gripper's own, unrelated to the body's frame and the world's. cm: how many centimetres, above 0. ...",
    "...": "..."
  },
  "grippers": {
    "left_arm": [
      {"mesh": "robot/left/gripper/left_arm/link6.STL", "pose": [-0.145, 0, 0, 1, 0, 0, 0], "opening": [0, 0, 0]},
      {"mesh": "robot/left/gripper/left_arm/link7.STL", "pose": [-0.0584, 0.0149, -0.0002, 1, 0, 0, 0], "opening": [0, 0.054, 0]},
      {"mesh": "robot/left/gripper/left_arm/link8.STL", "pose": [-0.0584, -0.0149, -0.0002, 1, 0, 0, 0], "opening": [0, -0.054, 0]}
    ]
  }
}
```

| 字段 | 从哪来 | 内容 |
|---|---|---|
| `base_pose` | manifest | 本体系在世界里的位置；manifest 没写就是 `null`，本体用世界系 |
| `arms` | manifest 给它的臂，说明取自驱动的 `arms()` | 臂 → 是什么 |
| `cameras` | manifest 给它的相机，说明取自驱动的 `cameras()` | 相机 → 在哪 |
| `actions` | manifest 的 `allowed_actions`，没写就是驱动的全部；说明取自驱动的 `actions()` | 动作类型 → 参数、默认值和含义；位姿用本体系 |
| `grippers` | manifest 给它的臂，形状取自驱动的 `gripper(arm)` | 臂 → 夹爪的各部分：网格（拷到 `gripper/<臂>/` 后相对对话文件夹的路径）、开度为 0 时在末端坐标系里的位姿、开度从 0 到 1 时的移动；驱动没描述时为空列表 |

- 只有这个本体自己的东西，不提别的本体。
- `actions` 就是这个本体能发的全部动作类型：client 和底层都按它拦下别的（2.9），驱动只会收到它们。
- `grippers` 是给程序用的（画夹爪、查它会撞到什么），共享工具 `list_bodies` 交给模型时不带它。

### 2.9 本体隔离（manifest）

**本体**是一个节点操作的对象：它的臂、它的相机、它自己的位姿坐标系、它能发的动作。本体之间互相不知道对方，谁拥有什么只在一个地方写明：每个环境手写的 `manifest.json`（RoboDojo 的在 `robot/robodojo/manifest.json`）。

```json
{
  "bodies": {
    "left":  {"arms": ["left_arm"],  "cameras": ["cam_head", "cam_left_wrist"], "extra": ["instruction"], "base_pose": [-0.3, -0.45, 0.765, 0.7071, 0, 0, 0.7071]},
    "right": {"arms": ["right_arm"], "cameras": ["cam_head", "cam_right_wrist"], "extra": ["instruction"], "base_pose": [0.3, -0.45, 0.765, 0.7071, 0, 0, 0.7071]}
  }
}
```

| 字段 | 含义 |
|---|---|
| `arms` | 本体的所有臂；一条臂恰好属于一个本体 |
| `cameras` | 这个本体看得到的相机；两个本体都看得到的相机（如头部相机拍得到对侧的臂，这是物理事实）各写一遍 |
| `extra` | 观测的 `extra` 里这个本体看得到的字段，其余丢掉 |
| `base_pose` | `[x, y, z, qw, qx, qy, qz]`，本体系在世界里的位置。本体读到和发出的位姿都在这个系里；不写就用世界系 |
| `allowed_actions` | 本体能发的动作类型；不写就是驱动 `actions()` 里的都能发 |

**启动时检查**：manifest 必须恰好拥有驱动 `arms()`、`cameras()` 里的臂和相机，多一个或少一个都不行；`allowed_actions` 只能写驱动 `actions()` 里有的动作。不符合时 `run_simulation` 直接拒绝运行（`ManifestError`）。manifest 本身读进来时也要合规，否则同样抛 `ManifestError`：只认上表这些键（顶层只有 `bodies`，且不能为空），每个本体至少一条臂，一条臂不能写进两个本体，名字列表不能重复，`base_pose` 的四元数要是单位四元数。manifest 只有底层读；别人了解本体，读各本体的 body.json（2.8）。

**文件**：

```
robot/
  status.json              最新一拍的拍号和这一拍的任务回合，所有本体的快照都发完才写（2.11）
  scene  launch.json  simulation.log  recorder/     底层和前端自己的，留在顶层
  <本体>/
    body.json              这个本体是什么（2.8）；不含其他本体
    action.json  history.jsonl  state.json  observation.json  obs/<拍号>/
```

- 一个本体的文件里只有它自己的臂和 manifest 里列给它的相机，位姿和相机外参换算到本体系；对侧的数据不会出现在里面。
- 所有本体的快照取自同一拍，各自发布；全部发完才写 `status.json`。`SimulationProcess` 的状态看它的修改时间，拍号读它的内容。

**节点这一侧**：`RobotClient(session_dir, body, run=None, node=None)` 构造时绑定一个本体，只读写这个本体的文件夹。对 body.json 里没有的臂和动作类型，在碰 action.json 之前抛 `BodyViolation`；报错里只出现本体自己的内容。谁绑哪个本体由上层决定，不由节点自己选。

**执行这一侧**：底层每一轮都对每个本体的 `action.json` 再校验一次，防的是绕过 client 直接写文件：

- 出现不属于该本体的臂：丢弃。
- 动作类型不是这个本体能发的（body.json 的 `actions`）：记为 failed，结果写 "Failed: body '<本体>' may not send '<动作>'." 所以驱动只会收到它 `actions()` 里的动作类型。
- 动作参数里的位姿（驱动在 `actions()` 里用 `ActionSpec.poses` 声明，如 `move_ee` 的 `pose`）从本体系换算成世界系再交给驱动，读和写用同一对函数（`protocol/frames.py`），所以驱动始终在世界系里工作。不像位姿的值（不是 7 个有限数、或四元数为零）原样交给驱动，由驱动用自己的话拒绝。
- 动作结果只写回发起的本体，结果里别的本体的臂名换成 "another arm"。

**边界**：隔离的是内容，不是时序。时钟仍然只有一个，所有被占着的臂都有动作才一起开始，所以一个节点能从延迟里推测对面在忙。防的是误用和顺手一读，不防存心去读同一文件系统里别的文件。

### 2.10 config.json

每个环境自带一份 `config.json`，放在环境文件夹里（RoboDojo 的在 `robot/robodojo/config.json`，由驱动的 `config_path()` 指明；`python -m robot --robot-config <文件>` 可换），每个键都可省略，写错键名或值不对会直接报错。只有 `python -m robot` 读它（4.8），在构造驱动、记录启动之前校验完全部键：`driver`、`log_level` 只在启动时用；其余四项原样作为 `run_simulation` 的同名关键字参数交给仿真循环，没写的取参数的默认值，即下表的默认值。

| 键 | 默认 | 含义 |
|---|---|---|
| `driver` | `{}` | 驱动构造参数的默认值（RoboDojo 的 `env_cfg`、`device_id`、`layout_seed`、`step_lim`、`finish_on_episode_end`、`headless`、`max_joint_delta_per_tick`、`max_gripper_delta_per_tick`）；对话的 `launch.json` 里的同名项优先。哪边写成 `null` 都等于没写：往下一层取，最后是驱动自己的默认值 |

其余键：

| 键 | 默认 | 含义 |
|---|---|---|
| `poll_interval` | 0.01 | 没有东西在动时，每隔多少秒看一次文件 |
| `jpeg_quality` | 95 | 各本体 `obs/` 下图像的 JPEG 质量，1～100 |
| `log_level` | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR` |
| `save_scene` | `true` | 每走一拍存一次场景；关掉后再启动，是从上一份存下的场景接着跑，不是从停下的地方 |
| `record` | `false` | 录像：每个相机一个 mp4，一拍一帧，按真实速度播放（帧率是驱动 `tick_seconds()` 的倒数），存在 `robot/recorder/`（见下）。打开后驱动每走一拍都要渲染一次相机，仿真会变慢 |

**录像**：`record` 打开时，底层在起始那一拍和之后每走一拍，都调一次驱动的 `get_images()`，把图拷一份交给录像线程（`simulation/recorder.py`），由每个相机一个 ffmpeg 子进程编成 H.264 的 mp4，时钟不等编码。mp4 要等收尾才完整，跑着的时候看不了，所以录像线程同时把每个相机的最新一帧覆盖写到 `robot/recorder/<相机>_latest.jpg`，两次之间至少隔 0.25 秒；先写到旁边再改名替换，打开的人看到的总是一张完整的图。帧不取自快照：快照只在一次执行结束时发，动作进行中的画面全在这些帧里。一个底层进程录一段，存成 `robot/recorder/<开始录像的时间>_<相机>.mp4`；重置就是重启，所以重置前后各是一段。世界停着等节点时不走拍，视频里没有这段。退出时收尾；ffmpeg 在自己的进程组里，底层被强杀时它读到输入结束，也会把文件写完整。录像只给人看，节点和主 Agent 都不读，`RobotClient` 也不知道它。

### 2.11 status.json（拍号和任务回合）

机器人文件夹顶层一份，底层写，所有本体共用。它说两件事：最新一拍的拍号（所有本体这一拍的快照都已写完），和这一拍任务回合进行到哪里。

```json
{"tick": 728, "score": 15.0, "success": false, "ended": false, "end_reason": null, "steps": 320, "step_limit": 800}
```

| 字段 | 类型 | 内容 |
|---|---|---|
| `tick` | int | 最新一份完整发布的快照的拍号，底层自己数（2.5）。用来定位快照，不是回合用了多少步；重置后历史快照保留，拍号接着数 |
| `score` | float | 任务当前得分，用环境自己的尺度，不归一化，也不按 `success` 推算；尺度写在驱动文档里（RoboDojo 见 6.2） |
| `success` | bool | 这一回合是否已经达成任务 |
| `ended` | bool | 环境的这一回合是否已经结束，不表示底层进程是否退出。就是 `end_reason` 不为 null |
| `end_reason` | str 或 null | 进行中为 null；`"success"`：完成了任务；`"step_limit"`：步数用完且没成功；`"failure"`：环境判定这一回合失败 |
| `steps` | int | 这一回合实际用掉的环境步数，不按 agent 的工具调用、动作次数或臂数算。新回合从 0 数；恢复同一回合时，接着环境恢复后的步数 |
| `step_limit` | int 或 null | 这一回合实际生效的步数上限：配置了就是配置的，没配置就是任务自带的；环境确实没有上限时才是 null。剩余步数用 `step_limit − steps` 算，不另存 |

| 情况 | `success` | `ended` | `end_reason` |
|---|---|---|---|
| 进行中 | false | false | null |
| 完成了任务 | true | true | `"success"` |
| 步数用完且没成功 | false | true | `"step_limit"` |
| 环境判定失败 | false | true | `"failure"` |

- **只给人看**：读它的是人和前端。底层不据它做任何决定：动作的执行、等待、调度，底层的退出、重置都和它无关；什么时候退出只看驱动的 `is_finished()`（4.5）。节点和 agent 不读它，它不进观测，也不进提示词。
- **同一拍**：所有字段取自同一拍。回合信息在仿真线程拍快照时向驱动读（4.2），和本体状态、观测一起拷给写盘线程；写盘线程不调驱动。
- **什么时候写**：跟着快照发布，所有本体的快照写完后最后整体替换它（4.6）；没有每拍单独写它的机制。底层因 `is_finished()` 正常退出时，如果最后一拍还没发过快照（回合可能在一次执行中途结束），关闭仿真前补发这一拍的快照和 status.json，不再推进环境。出错或 Ctrl+C 退出时不补发，它停在最后一次发布的内容。
- 一次动作失败不等于回合失败；用户停掉底层、切换对话，也不会写成失败。
- 前端以它判断底层是否已经起来、显示拍号（4.9）；底层启动时，从它和各本体的 `obs/` 找下一个拍号（4.6）。

## 3. 节拍

一拍就是底层调一次驱动的 `execute_action`，在仿真里多长由驱动的 `tick_seconds()` 给出（4.1）；在 RoboDojo 里就是一次 `take_action`，0.04 秒。

底层按这个循环走：

```
发观测 → 节点看观测、做决策、发动作 → 一起执行 → 所有动作都做完 → 再发观测 → ……
```

**什么时候开始执行**

1. 仿真停着时，等所有"有人用"的臂都发来动作，再让这些动作在同一拍一起开始。有人用的臂还没有动作，说明它的节点还在想，就继续等。
2. 没人用的臂不用等，原地不动。"没人用"包括从来没被占过，以及节点做完任务后已经放开。
3. 一份观测对应一次执行：这次执行里的动作都是根据同一份观测做的决策。
4. 一个动作走几拍由驱动按动作幅度算（RoboDojo 见 6.2），节点不填。

**什么时候发观测**

1. 执行开始后一直往下走，直到这次执行里所有动作都做完。先做完的臂原地不动，等其他臂做完；它的动作在 action.json 里还是 running。
2. 所有动作都做完了，仿真停下，发一次观测，标上当前拍号。停着期间不再重复发，执行过程中也不发。
3. 执行过程中新发来的动作不会插进当前这次执行，要等下一次。

**每一轮循环**

1. 有新 run 的请求，先清掉旧 run 留下的 holder 和动作（见 2.2）；再按 manifest 校验各本体的 action.json（见 2.9）。
2. 有正在执行的动作：让驱动走一拍，拍号加 1；开着录像（2.10）就取这一拍的图交给录像。驱动这一拍里结束的动作先记在底层自己那里，臂不再交给驱动、原地不动；这次执行的最后一个动作结束时，发观测，再把这次执行的所有动作一起按结果记为 completed 或 failed。然后保存场景。
3. 没有正在执行的动作：如果所有有人用的臂都有了新动作，就把它们改成 running，开始下一次执行；否则停着。刚停下时发一份观测，然后等一会儿。
4. 回到第 1 步。

**一个顺序要求**：最后一个动作做完时，要先发这一拍的观测（本体状态和观测两个文件），再写这次执行所有动作的结束状态；这两步由写盘线程按这个顺序做，仿真线程交出快照后同时保存场景（2.6）。所以节点看到自己的动作结束，最新的本体状态和观测就是这次执行之后的，不用比拍号。

**例子**

A 管左臂，B 管右臂。L1 幅度小，驱动算出要 15 拍；L2 幅度大，要 25 拍。

| 第几拍 | 左臂（节点 A） | 右臂（节点 B） | 底层 |
|---|---|---|---|
| 0 | 读观测 0，开始想 | 读观测 0，开始想 | 刚启动，停着：发观测 0 |
| 0 | 下发 L1 | 还在想 | B 还没有动作，继续等 |
| 0 | | 下发 L2 | 两条臂都有动作了，一起开始 |
| 1→15 | 执行 L1 | 执行 L2 | 在走，不发观测；每拍存一次场景 |
| 15 | L1 走完，原地不动；L1 仍是 running | 继续执行 L2 | 还有动作没做完，不发观测，先记下 L1 的结果 |
| 16→25 | 等着 | 执行 L2 | 在走；每拍存一次场景 |
| 25 | | L2 执行完 | 全部做完：先发观测 25，再把 L1、L2 记为 completed；同时存场景 |
| 25 | 看到 L1 结束，读观测 25，下发 L3 | 看到 L2 结束，读观测 25，下发 L4 | 两个都发来了，一起开始下一次执行 |

## 4. 驱动接口

接入一个新的仿真器，就是写一个 `RobotDriver` 的子类。方法分六组：机器人有什么、观测、任务回合、执行、场景、生命周期；另有两个类方法 `scenes()`（4.10）、`config_path()`（4.5）。带 `@abstractmethod` 的必须实现，其余可选。

### 4.1 机器人有什么（`start()` 之后调一次）

```python
@dataclass(frozen=True)
class ActionSpec:
    text: str                      # 参数、默认值和含义，原样写进 body.json；位姿按本体系写
    poses: tuple[str, ...] = ()    # 哪些参数是位姿：底层把它们从本体系换算成世界系，再交给 execute_action

@dataclass(frozen=True)
class GripperPart:
    mesh: Path                     # 这块的网格文件，trimesh 能读的格式，米
    pose: tuple[float, ...]        # 开度为 0 时，网格坐标系在末端坐标系里的位姿 [x, y, z, qw, qx, qy, qz]
    opening: tuple[float, float, float] = (0.0, 0.0, 0.0)  # 开度从 0 到 1 时它在末端坐标系里移动多远，按比例；不动的为零

class RobotDriver(ABC):

    @abstractmethod
    def arms(self) -> dict[str, str]:
        """所有臂，和各自是什么，例如 {"left_arm": "ARX X5 arm ...: 6 joints, parallel gripper; ...", ...}。"""

    @abstractmethod
    def cameras(self) -> dict[str, str]:
        """所有相机，和各自在哪，例如 {"cam_head": "fixed, above and behind the table", ...}。"""

    @abstractmethod
    def actions(self) -> dict[str, ActionSpec]:
        """execute_action 能做的所有动作类型。"""

    def gripper(self, arm: str) -> list[GripperPart]:
        """这条臂的夹爪，一块块刚体，随末端一起动；驱动不描述时为空（默认）。"""

    @abstractmethod
    def manifest(self) -> Manifest:
        """谁拥有哪些臂和相机、能发哪些动作（2.9），手写。"""

    @abstractmethod
    def tick_seconds(self) -> float:
        """一拍（一次 execute_action）在仿真里是多少秒。录像一拍一帧，帧率取它的倒数，按真实速度播放。"""
```

驱动只说每个部件是什么，不分本体：怎么分是 manifest 的事，每个本体的 body.json 由底层按 manifest 从这些说明里挑出来合成（2.8）。本体改名、或者一个本体拥有几条臂，驱动都不用跟着改。

### 4.2 观测（仿真停下来时，在同一拍里依次调用）

```python
    @abstractmethod
    def get_joint_positions(self, arm: str) -> list[float]:
        """这条臂的关节角，单位 rad，实测值。"""

    @abstractmethod
    def get_ee_pose(self, arm: str) -> list[float]:
        """这条臂的末端位姿 [x, y, z, qw, qx, qy, qz]，世界系，单位米，实测值。
        末端是夹爪的抓取中心：夹在两指之间的东西就在这个点上。动作里给末端的位姿（ActionSpec.poses）
        也是这个点。末端坐标系的各轴在夹爪上怎么朝，由驱动写在 arms() 的说明里。"""

    @abstractmethod
    def get_gripper(self, arm: str) -> float:
        """夹爪实测开度，0~1，1 = 全开。"""

    @abstractmethod
    def get_images(self) -> dict[str, np.ndarray]:
        """所有相机当前的图像：{相机名: H×W×3 的 uint8 RGB}。一次拍全。
        "当前"指按此刻的世界渲染出来的：走一拍时不渲染的仿真器，要在这里渲染。开着录像时，底层每走一拍也会调它。"""

    def get_depths(self) -> dict[str, np.ndarray]:
        """可选：测深度的相机的深度图，和 get_images 同一时刻：{相机名: H×W 的 float32}，单位米，没测到的像素是 NaN，
        和这个相机的图像逐像素对齐。值是到像平面的距离（点在相机系里的 z），不是到相机中心的距离。
        不测深度的相机不出现；默认为空。"""
        return {}

    @abstractmethod
    def get_intrinsics(self, camera: str) -> np.ndarray:
        """这个相机的 3×3 内参矩阵 [[fx, 0, cx], [0, fy, cy], [0, 0, 1]]，单位像素：像素 (u, v) 是从左数第 u 列、从上数第 v 行。"""

    @abstractmethod
    def get_extrinsics(self, camera: str) -> np.ndarray:
        """这个相机的 4×4 外参矩阵，相机到世界，和末端位姿用同一个世界系。
        相机系是 OpenCV、ROS 的光学系：x 向图像右，y 向图像下，z 沿视线向前，
        相机系里的点 [x, y, z] 落在像素 (fx·x/z + cx, fy·y/z + cy)。"""

    def get_extra(self) -> dict:
        """可选：想额外放进观测的字段，比如任务指令。默认为空。"""
        return {}
```

图像是 H×W×3 的 uint8 numpy 数组，底层在写盘线程里用 Pillow 存成 JPEG（质量取 `config.json` 的 `jpeg_quality`，默认 95）；深度图是 H×W 的 float32 数组，底层在写盘线程里用 `np.savez_compressed` 存成 `.npz`，数值原样保留（640×480 的一张约 0.4 MB，压缩约 50 ms）；内外参是 numpy 矩阵。底层只取 manifest 里有的相机。真机驱动的相机没有深度，就不用实现 `get_depths`，这些相机在 observation.json 里的 `depth` 是 `null`。

**任务回合**：和观测在同一拍里读，只写进 status.json（2.11），底层不据它做任何决定。都是只读查询，读的是环境已经算好的结果：不推进仿真、不执行动作、不重新登记评分规则，也不额外触发回合结算。

```python
    @abstractmethod
    def get_score(self) -> float:
        """任务当前得分，用环境自己的尺度（驱动的文档写明是什么尺度）。"""

    @abstractmethod
    def is_success(self) -> bool:
        """这一回合是否已经达成任务。"""

    @abstractmethod
    def get_steps(self) -> int:
        """这一回合用掉的环境步数：新回合从 0 数，load_scene 恢复的回合接着数。"""

    @abstractmethod
    def get_step_limit(self) -> int | None:
        """这一回合实际生效的步数上限：配置了就是配置的，否则是任务自带的；没有上限时为 None。"""

    @abstractmethod
    def get_end_reason(self) -> EndReason | None:
        """回合为什么结束："success"、"step_limit"（步数用完且没成功）或 "failure"（环境判定失败）；进行中为 None。
        一次动作失败不算回合结束。"""
```

`EndReason` 是 `protocol/snapshots.py` 里的 `Literal["success", "step_limit", "failure"]`。`ended` 没有单独的接口，底层按 `end_reason is not None` 得出；拍号由底层自己数。驱动只把环境已有的信息换成这几个约定，不写 status.json；底层也不读环境的私有属性。

### 4.3 执行（每走一拍调用一次）

```python
    @abstractmethod
    def execute_action(self, actions: dict[str, dict]) -> dict[str, str]:
        """让仿真走一拍，每条臂做它当前的动作。

        actions 是 {臂: {"id", "action_type", "parameters"}}，只包含有动作的臂；不在里面的臂原地不动。
        第一次见到的 id 是这一拍开始的新动作；不再传进来的 id，驱动可以忘掉。两条臂怎么合成一拍，在这里决定。

        返回这一拍结束的动作：{臂: 结果}。结果是一句人能读懂的话，和 1.0 一样，以 "Error:" 或 "Failed:" 开头算失败，
        其余算完成。只会收到 actions() 里、而且这条臂的本体能发的动作类型；参数不对时，立即以 "Failed: ..." 结束。抛异常则传进来的动作都算失败。"""
```

底层实际判断失败的规则比这里写的宽一些（`protocol/actions.py` 的 `status_of`，见 4.6），驱动照上面写就不会判错。

### 4.4 场景（只给底层用，节点看不到）

```python
    @abstractmethod
    def save_scene(self, path: Path) -> None:
        """把此刻的整个场景存到这个文件，要能原样恢复：物体的位姿和速度、关节、布料和流体、上一次的指令、任务进度等。
        格式由驱动自己定。底层每走一拍调一次，所以要快；慢的话可以先把状态拷到内存，再在后台线程写盘。"""

    @abstractmethod
    def load_scene(self, path: Path) -> None:
        """把 save_scene 存的场景恢复回来，盖在 start() 起来时的场景上；返回时世界和存的时候一模一样，可以拍观测。
        只在启动时调一次：start() 之后，对话有 robot/scene 才调。
        文件不存在、格式不对、或者不是这份配置的场景（比如任务、布局对不上），就直接抛异常。"""
```

重置不需要单独的接口：重置就是这个驱动在旧进程里 `close()`、在新进程里 `start()`，中间删掉 `robot/scene`（2.7）。

### 4.5 生命周期

```python
    @abstractmethod
    def start(self) -> None:
        """启动仿真环境，世界摆在配置指定的场景上，可以直接拍观测。对话有存下的场景时，底层随后调 load_scene 恢复。"""

    @abstractmethod
    def close(self) -> None:
        """关闭仿真环境，释放资源。启动失败后调用、或者被调用多次，都要能安全执行。"""

    def is_finished(self) -> bool:
        """可选：要不要结束运行，比如回合已经结束。返回 True 后 run_simulation 退出。默认 False。"""
        return False
```

`is_finished()` 是底层唯一据以行动的任务信息，和 4.2 的任务回合查询互不相干：那几个查询返回什么，都不会改变动作怎么执行、底层什么时候退出。

驱动的构造函数只接收配置参数（包括从哪个场景开始），不做耗时的事；真正启动仿真放在 `start()` 里，和 1.0 的 `load_environment()` 一样。

类方法 `config_path()` 给出这个环境的 `config.json`（2.10），基类默认 `None`，即全用默认值；`python -m robot` 用它找配置。

### 4.6 底层什么时候调哪个方法

```text
启动：
    start()：把仿真环境跑起来，世界在配置指定的场景上；随后把 SIGINT 收回给 Python（4.7）
    robot/scene 存在：load_scene(robot/scene)，接着上次跑；不存在（第一次启动、重置之后）：就从这个场景开始
    manifest()、arms()、cameras()、actions() 核对
    拍号：取 status.json 和各本体 obs/ 下最大的拍号加 1，都没有就是 0
    按 manifest 给每个本体写 body.json；gripper(arm) 给出的网格拷进本体文件夹的 gripper/<臂>/
    各本体 action.json 的臂按 manifest 重排；上次留下的、没做完的动作记为 failed，所有 holder 清空
    上传观测
    开着录像：按 1 / tick_seconds() 的帧率开录，get_images() 作为第一帧交给录像线程

每一轮：
    is_finished() 为真：退出循环
    写盘线程还有快照或跟在它后面的结束状态没写完：先等它写完，再读 action.json
    上一轮看到的未结束动作不见了：在 history.jsonl 记 "Failed: replaced by another action."
    来了新 run 的请求：清掉旧 run 的 holder，它没做完的动作记为 failed，结果写 "Failed: run ended."
    按 manifest 校验各本体的 action.json（2.9）
    有正在执行的动作，或者所有有人用的臂都发来了新动作（新动作改成 running，一起开始）：
        results = execute_action({正在执行动作的臂: 它的动作})，位姿参数先换成世界系
        拍号加 1
        开着录像：get_images() 交给录像线程，一拍一帧（这一拍要发快照的，快照再调一次）
        results 里每个结束的动作：按结果判断 completed 或 failed（status_of：去掉首尾空白、不分大小写，
            以 "error:"、"failed:"、"unknown action" 开头，或句中含 " failed"，算 failed；其余算 completed）
            如果这是最后一个动作，取观测交给写盘线程，写盘线程写完快照再写状态、finished_at、duration_ms；否则直接写
        save_scene：先存到临时文件，再整体替换 robot/scene（config 的 save_scene 关掉时不存）
    否则停着：如果是刚停下，上传观测；然后等 poll_interval 秒
is_finished() 为真、正常退出循环：最后一拍还没发过快照（回合在一次执行中途结束），就再上传一次观测
退出（is_finished()、出错或 Ctrl+C）：等写盘线程写完，没做完的动作记为 failed，开着录像就等它编完、收尾，调用 close()

上传观测：
    仿真线程（世界停着，在同一拍里调完，结果拷一份）：
        每条臂：get_joint_positions(arm)、get_ee_pose(arm)、get_gripper(arm)    → 本体状态
        get_images()、get_depths()                                            → 观测
        每个相机：get_intrinsics(camera)、get_extrinsics(camera)                → 观测
        get_extra()                                                           → 观测的 extra
        get_score()、is_success()、get_steps()、get_step_limit()、get_end_reason() → status.json 的任务回合
    写盘线程：按 manifest 切成各本体的一份，位姿和外参换到本体系
        图像存成 <本体>/obs/<拍号>/<相机名>.jpg，深度图存成 <本体>/obs/<拍号>/<相机名>_depth.npz
        每个本体：写 obs/<拍号>/state.json、obs/<拍号>/observation.json，再换 observation.json，最后换 state.json
        所有本体写完，最后整体替换 status.json（拍号和任务回合）
```

### 4.7 出错时

- `start()` 或启动时的 `load_scene` 抛异常（manifest 核对不过也一样）：仿真没起来。`run_simulation` 调一次 `close()` 后把异常往外抛。`robot/scene` 不动；它恢复不了（比如任务、布局和配置对不上）时，重置（2.7）会删掉它，从头开始。
- `execute_action` 抛异常：和 1.0 一样，这一拍传进去的动作都记为 failed，结果写 "Error: <异常类型>: <异常信息>"。
- `save_scene` 抛异常：记日志，`robot/scene` 保持上一份，下一拍再存。
- 写盘线程写快照出错：记日志，跟在后面的结束状态照样写，等着动作的节点不会卡住。
- 观测相关的方法抛异常：说明仿真本身出了问题。底层把所有没做完的动作记为 failed，然后退出。
- 启动时，上次留下的、没做完的动作一律记为 failed，结果写 "Failed: simulation restarted."，从不重放；所有 holder 清空。`obs/` 不清，拍号接着数。
- 退出时，这次没做完的动作记为 failed，结果写 "Failed: simulation stopped."。场景已经在每一拍存好了，退出时不用另存。
- 出错或 Ctrl+C 退出时不补发快照：status.json 停在最后一次发布的内容，不编造结果，也不因此写成回合失败。
- **Ctrl+C 要收回给 Python**：Isaac Sim 会装自己的 SIGINT 处理，收到信号时直接关掉自己的 app 并从信号落点结束进程，不抛 `KeyboardInterrupt`——上面那条"退出时记为 failed"就执行不到，动作会留在文件里显示成还在跑。`run_simulation` 因此在下层 `start()` 之后把 SIGINT 恢复成 Python 默认的处理（`_take_back_sigint()`），Ctrl+C 才是一次正常的 `KeyboardInterrupt`。

### 4.8 底层入口：run_simulation

`run_simulation` 负责把仿真环境运行起来，所有仿真器共用一个。它依次做四件事：

1. 调 `driver.start()` 启动仿真环境，世界在配置指定的场景上；有 `robot/scene` 就再用它恢复，接着上次跑。
2. 核对 manifest，给每个本体写 body.json，上传一次观测。
3. 按 4.6 的循环一直运行：读 action.json，按节拍调用驱动的方法，再把观测、结果和场景写回文件。
4. `driver.is_finished()` 为真（最后一拍没发过快照就先补发）、出错，或者被 Ctrl+C 停下时，开着录像就先让它收尾，再调 `driver.close()` 关掉仿真（Isaac Sim 的 close 会直接结束进程）。

```python
def run_simulation(
    driver: RobotDriver,
    session_dir: Path | str,
    *,
    poll_interval: float = 0.01,
    jpeg_quality: int = 95,
    save_scene: bool = True,
    record: bool = False,
) -> None:
    """启动仿真环境（有 robot/scene 就接着它），按节拍运行，直到 is_finished() 为真、最后一拍已发布，最后关闭仿真。
    驱动出错或 KeyboardInterrupt 也会结束它，异常照样往外抛；那时没做完的动作都记为 failed。"""
```

| 参数 | 含义 |
|---|---|
| `driver` | 某个仿真器的驱动对象，此时还没启动；它的配置里写了从哪个场景开始 |
| `session_dir` | 要服务的对话文件夹 `sessions/<对话>/`；机器人文件在它下面的 `robot/` |
| `poll_interval`、`jpeg_quality`、`save_scene`、`record` | 仿真循环的旋钮，含义和默认值见 2.10。`python -m robot` 从 config.json 取来，已经校验过；直接调用时按类型传，这里不再检查 |

命令行有两种用法：

```bash
# 给对话记录一个新的底层并启动：从配置里的场景重新开始
python -m robot --session <对话文件夹> --driver robodojo [--config robodojo.json] [--robot-config <config.json>]
# 按对话记录的底层接着跑：从 robot/scene 恢复
python -m robot --session <对话文件夹> [--robot-config <config.json>]
```

- **参数**：`--driver` 是注册的环境名，也可以写 `模块:类`；`--config` 是一个 JSON 对象，作为驱动的构造参数，只能和 `--driver` 一起给；`--robot-config` 换掉环境自带的 `config.json`（2.10）。
- **记录**：第一种用法从命令行取得驱动名和配置，先读配置并构造驱动，成功后才用 `record_launch` 写进 `robot/launch.json`、删掉旧的 `robot/scene`，所以是从配置里的场景重新开始。配置读取或驱动构造失败时，原记录和场景保留。对已有的对话再用一次（先把在跑的底层停掉），就是手动重置。
- **启动**：新建从命令行取得 `Launch`，恢复从 `launch.json` 读取；之后共用同一流程：找到驱动类（驱动注册表）、读并校验 `config.json`，以它的 `driver` 为默认值、`Launch.config` 覆盖同名项构造驱动，再把 config.json 其余的旋钮作为关键字参数调 `run_simulation`。构造时的 `TypeError` 直接保留 traceback。
- 对话从没记录过底层时，第二种用法直接报错退出。`RobotError` 都打印成 `robot: <原因>`，退出码 1；Ctrl+C 退出码 130。

**一个例子**：对话 S1 第一次用第一种用法启动，拍号从 0 开始。跑到第 120 拍时把进程杀掉，`robot/scene` 是第 120 拍存下的。再用第二种用法启动，载入它，世界回到第 120 拍的样子，拍号从 121 接着数。要是停掉后改用第一种用法再启动（或者在 TUI 里 `/reset`），`robot/scene` 被删掉，世界回到初始场景，拍号还是从 121 接着数。

### 4.9 谁来启动底层：TUI

平时不用手动启动。TUI（顶层包 `tui/`）替每个对话管底层，用的是 `robot.SimulationProcess(session_dir, launch)`：它以子进程运行 `python -m robot --session <对话>`，输出写进 `robot/simulation.log`，环境变量（包括 `CUDA_VISIBLE_DEVICES`）跟 TUI 一样，自成一个进程组（终端里的 Ctrl+C 只到 TUI）。

- **启动记录只在前端读一次**：`launch` 是对话记下的那份，由 TUI 交进来，`SimulationProcess` 自己不读 `launch.json`，子进程照旧自己读（命令行单独用时也一样）。TUI 收到选择（`/new`、`/reset`）时先 `record_launch`，再直接用这份 `Launch`；打开旧对话时用 `read_launch` 读一次，没有记录就不启动。
- **子进程归它自己管**：外面拿不到子进程对象，只用下面三样。

| 用什么 | 交出什么 |
|---|---|
| `status` | `SimulationStatus`：阶段 `phase` 和退出码 `exit_code`，一次查询同时拿到。`phase` 是 `starting`（还没发出本次启动的第一拍快照）、`running`（进程还活着，本次启动后写过 status.json）或 `exited`（进程已结束，此时才有 `exit_code`）。只看 status.json 的修改时间，不打开它，适合高频轮询 |
| `tick` | 最新一拍的拍号，按需打开 status.json 读；不是 `running` 时为 `None` |
| `stop()` | 像 Ctrl+C 一样发 SIGINT 并等它退出，60 秒还没退出就杀掉；交出退出码。进程已经退出时不发信号，直接交出退出码 |

| 时机 | TUI 做什么 |
|---|---|
| 启动 `emerge`、`/new` | 依次选环境（也可以选"不要机器人"，对话就没有底层）、选任务（`group`）、选布局（`name`），选项来自驱动的 `scenes()`（见 4.10）；先停掉当前对话的底层，开新对话，用 `record_launch` 记下选择，再启动底层 |
| `/sessions` 打开旧对话（即 `/open <id>`）、`emerge -s <id>` | 停掉当前对话的底层，打开那个对话；它记录过底层的话就启动，从保存的场景接着跑 |
| `/reset` | 重置（2.7）：停掉这个对话的底层，用 `record_launch` 把它的 launch 再记一遍（删掉 `robot/scene`），再启动，世界回到对话开始时的场景。底层已经退出（比如回合成功后自己退了）也能用。重置或切换对话进行中不能再 `/reset`、`/new` 或 `/open` |
| `/quit`、退出 | 对话关闭后停掉底层 |

侧边栏的 ROBOT 一栏显示驱动、配置、状态（`starting` / `running` / `exited (<退出码>)`，最后这种由 TUI 用 `phase` 和 `exit_code` 拼）和当前拍号；退出了就给出日志路径。状态以 `status.json` 为准：本次启动后写过它才算 `running`。底层发出第一拍快照时，对话区提示它已起来，带上拍号和各本体名。底层在发出第一拍快照之前就结束了，就是没启动起来：对话区会弹出一条红色的失败提示，带上日志路径（原因在日志末尾：最后一个 Traceback，或者以 `robot:` 开头的那一行）。TUI 刚启动底层时就把它记作 `starting`，不先查一次状态，所以第一次轮询之前就已退出的进程也会弹出这条提示。判断不看退出码：Isaac Sim 关闭时会自己结束进程，异常传不回 `python -m robot` 的入口，所以没启动起来时退出码也可能是 0。

### 4.10 能从哪些场景开始：scenes()

```python
@dataclass(frozen=True)
class SceneChoice:
    group: str               # 给人挑的第一级，比如任务 "stack_bowls"
    name: str                # 第二级，比如 "layout 0"
    config: dict             # 驱动的构造参数，里面写了从哪个场景开始；选中后原样进 launch.json

class RobotDriver(ABC):
    @classmethod
    def scenes(cls) -> list[SceneChoice]:
        """能从哪些场景开始；不启动任何东西，要快。说不出来就返回空（默认）。"""
```

RoboDojo 的实现是 `scenes(env_cfg="arx_x5", layout_seed=0)`，扫描 `Assets/Eval_Layout/RoboDojo/arx_x5/0/` 下的布局文件：54 个任务、2690 个布局，`config` 是 `{"task", "layout_id", "env_cfg", "layout_seed"}`。

## 5. 节点这边：RobotClient

`RobotClient` 是节点用的接口：读本体、占臂、放臂、发动作、读本体状态和观测，对节点来说就是一组可以直接调用的工具。它是一个具体的类，只做一件事：读写对话文件夹下 `robot/<本体>/` 里的文件，和 `run_simulation` 交流。

- 动作用 `send_action` 发，`{臂: {"action_type": ..., "parameters": {...}}}`：动作类型和参数照本体 body.json 的 `actions`（2.8）。动作只说做什么，不给拍数。
- 以后接真机，改的是仿真这一侧：在 `robot/` 下新建一个环境文件夹，写一个新的驱动，照样读写这个文件夹，节点这一侧不用改。

所有方法都立即返回，不会在里面等：每个方法就是读一次本体文件夹，或者在锁下改一次它的 action.json。要等动作结束，由用它的一方自己轮询；emerge 的共享工具 `send_action` 就在工具里等（见本节末）。下面是它的方法：

```python
def body_names(session_dir: Path | str) -> list[str]:
    """这个对话的机器人有哪些本体：robot/ 下有 body.json 的文件夹名，排好序。底层还没写过时为空。"""

class RobotClient:

    def __init__(self, session_dir: Path | str, body: str, run: str | None = None, node: str | None = None) -> None:
        """body 是它操作的本体；run 和 node 是使用者是谁：哪个 run 里的哪个节点。只读的话不用给，
        占臂、放臂、发动作时才要（写进 holder 和动作），没给就抛 RobotError。
        构造时读这个本体的 body.json（2.8），没有时抛 RobotError，报错里列出有哪些本体。"""

    # 本体
    def read_body(self) -> dict:
        """这个本体是什么（body.json）：{"base_pose", "arms", "cameras", "actions", "grippers"}，不含别的本体。
        grippers 里每块的 "mesh" 换成绝对路径。"""

    # 臂
    def hold(self, arm: str) -> None:
        """占住一条臂。已经是自己占着的，什么都不做。这条臂已被同一个 run 里别的节点占着时，抛 ArmHeld；
        别的 run 占着的算没人占。"""

    def release(self, arm: str) -> None:
        """放开这条臂。做完任务、不再发动作时调用，底层就不再等这条臂。没人占的，什么都不做；
        被同一个 run 里别的节点占着时，抛 ArmHeld。"""

    # 动作
    def send_action(self, actions: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
        """下发动作：{臂: {"action_type": ..., "parameters": {...}}}，"parameters" 可省略，可以一次给几条臂。
        动作只说做什么，走几拍由驱动算。返回 {臂: 动作 id}。
        只要有一条臂或动作类型不是这个本体的（抛 BodyViolation）、还有本 run 没结束的动作（抛 ArmBusy），
        或者被本 run 别的节点占着（抛 ArmHeld），这一次就一个动作都不写。别的 run 留下的没结束的动作会被顶掉。"""

    def read_action(self, arm: str) -> dict | None:
        """这条臂当前的动作（或最近做完的那个），包括状态、结果等。没有过动作时返回 None。
        更早的在本体的 history.jsonl 里，用 read_history 读。"""

    def read_history(self, after: int = 0) -> tuple[list[dict], int]:
        """从 history.jsonl 的字节偏移 after 起，读换行结尾的完整动作记录，交出 (records, next_offset)。
        records 每条有 arm 和动作的字段，完成一次执行的还有 node、before_tick、after_tick；写到一半的行
        留给下一次调用。下一次把 next_offset 作为 after 传回来就接着读。"""

    def held_without_action(self) -> list[str]:
        """这个本体上这个节点占着、却没有 pending 或 running 动作的臂，按本体里的顺序。要给 run 和 node，没给抛 RobotError。
        有这样的臂时（不论在这个本体还是别的本体上），底层不开始下一次执行，这个节点发的动作就在等它自己。"""

    # 本体状态和观测
    def read_state(self, tick: int | None = None) -> dict | None:
        """读本体状态：不给 tick 就读最新一份（state.json），给了就读 obs/<tick>/state.json。
        没有这一份时返回 None。"""

    def read_observation(self, tick: int | None = None) -> dict | None:
        """读观测：不给 tick 就读最新一份（observation.json），给了就读 obs/<tick>/observation.json。
        没有这一份时返回 None。交出去的图像和深度路径是文件的绝对路径（文件里存的是相对对话文件夹的路径）；
        不测深度的相机，depth 是 None。"""

    def read_camera(self, image: Path | str) -> dict:
        """拍下一张快照图的相机，照那一拍的观测记录交出：{"camera", "image", "depth", "intrinsics", "extrinsics"}，
        camera 是相机名，其余和 read_observation(那一拍) 里这个相机的一样（路径是绝对路径）。腕部相机跟着臂动，
        外参是拍这张图时的，不会拿后来的一拍顶替。image 是 read_observation 交出的图像绝对路径；
        不是这个本体快照里的相机图（别的本体的图、深度文件、加工过的图都不是），抛 RobotError。"""

    def locate_pixels(self, image: Path | str, pixels: Sequence[Sequence[float]]) -> dict:
        """一张快照图上的像素 [u, v]（u 从左数的列，v 从上数的行，可以带小数），按深度换成本体系的点（2.4）。
        image 是 read_observation 交出的图像绝对路径；用的深度和相机内外参是 read_camera 按这张图找回的，
        同一拍、同一个相机，不会拿后来的深度去解释旧图。返回 {"camera", "points"}：points 按像素的顺序，每个是
        {"pixel", "point", "depth", "depth_around"}：point 是本体系的 [x, y, z]（米，和末端位姿同一坐标系），
        没测到深度时是 None；depth_around 是周围 EDGE_RADIUS（3）个像素内最近和最远的深度，两者差几厘米说明像素在边缘上。
        image 不是这个本体快照里的相机图、相机不测深度、像素在图外，抛 RobotError。"""


class RobotError(Exception): ...     # 机器人这一层所有错误的基类，比如臂名不存在、仿真还没启动、没给 run 和 node 就去动臂
class ArmHeld(RobotError): ...       # 这条臂已被本 run 别的节点占着
class ArmBusy(RobotError): ...       # 这条臂上还有没结束的动作
class BodyViolation(RobotError): ... # 不是这个本体的臂，或它不能发的动作类型
```

节点能做的就是上面这些：读本体、占臂、放臂、发动作、读本体状态和观测。场景的保存和恢复由底层自己做，重置由 TUI 做（2.7），节点都碰不到。

emerge 里的 agent（主 agent 和 agent 节点都一样）不直接写这些调用，而是用共享工具库 `emerge/tools_library/robot.py` 的 9 个工具：`list_bodies`、`read_state`、`read_observation`、`locate_pixels`、`read_camera_geometry`、`read_action`、`hold`、`release`、`send_action`。agent 不和拍号打交道：工具参数里没有 step、tick、ticks，`read_state`、`read_observation` 只读最新一份，交出去时去掉 `tick`。每个工具调用都新建一个 `RobotClient`：读的工具只给 `session_dir` 和本体，`read_observation` 交出每个相机的图像和深度路径（换成相对对话文件夹的路径）和 `extra`，不带 `tick`，也不带相机的内外参，同时把图片（只有 RGB）交给模型：内外参每次观测都跟着进历史、之后每次请求重发，模型却很少用；`locate_pixels(body, image, pixels)` 收的是 `read_observation` 给的图像路径，把算出的点交给模型，同时用 `image_process` 在那张图上给每个像素画一个带编号的方框，把画好的图也交给模型，让它核对点得对不对；`read_camera_geometry(body, image)` 收同样的图像路径，交回 `RobotClient.read_camera` 找到的相机名、内参、外参（`{"camera", "intrinsics", "extrinsics"}`），不带图，相机不测深度也能查；它的说明写明找点、抓东西直接用 `locate_pixels`，要矩阵本身（相机在哪、朝哪，选视角，把点投到图上等计算）时才用它；`hold`、`release`、`send_action` 以调用者 deps 里的 `run_id`、`node_id` 作为 run 和 node。`send_action` 发完就在工具里等：异步轮询 `read_action`，节点一停就取消；等这次发的动作都结束，交回每条臂的 `status`、`result`，加上这个本体同一拍的状态和观测（和 `read_state`、`read_observation` 交出的一样，图片一并交给模型），agent 一次调用就发了动作、看到结果。发完时调用者还占着没有动作的臂（`held_without_action`，这个本体或别的本体上），底层要等它，等下去就是等自己：这时立即返回，说动作还没开始；给那条臂发了动作（那一次会等全部结束）或者放开它，动作才开始。`read_action` 用来看别人发的动作，或者这样没开始的动作。主 agent 的 node 是 `emerge/graph/node.py` 的 `MAIN_AGENT_ID = "main_agent"`，图校验不许节点用这个 id。`send_action` 标了 `needs_approval`：在会先问用户的 agent 里（比如 TUI 的 `ask` 模式），要等用户批准才发。

图像工具的输出统一写到 `images/<tick>/<node_id>-<时间>-<随机串>.png`。拍号从源相机图的快照路径取得，已加工图再次加工时沿用其目录的拍号；多拍拼图取最新来源拍号，来源都没有拍号的放 `images/unassigned/`。`locate_pixels` 的标注图也遵循这套规则，由 `image_process` 一处负责落盘；工具结果仍给出可以直接读取的相对路径。

节点里大概这样用：

```python
from robot import RobotClient

robot = RobotClient(ctx.session_dir, "left", run=ctx.run_id, node=ctx.node_id)    # 文件在 ctx.session_dir / "robot" / "left"；只读时 RobotClient(ctx.session_dir, "left")
robot.hold("left_arm")
state = robot.read_state()
obs = robot.read_observation(state["tick"])    # 和 state 同一拍的观测
ids = robot.send_action({"left_arm": {"action_type": "<动作类型>", "parameters": {...}}})
# 动作还是 pending 或 running 时怎么等，由节点自己决定；动作结束时，最新的本体状态和观测就是它之后的
robot.release("left_arm")
```

写节点规则时要注意两点：

- 自己的动作结束时，这次执行已经全部做完、新的本体状态和观测已经发出（第 3 节"一个顺序要求"），直接读就是动作之后的世界。先走完的动作会一直是 running，等同一次执行里别的臂也走完。
- 动作结束只表示它走完了驱动算出的拍数，不表示臂到了目标、夹爪抓住了东西：看动作之后的本体状态和观测才知道。
- 节点占着臂又去等别的节点，会卡死。比如 A 占着左臂、等 B 拉开门：下一次执行要等所有占着臂的节点都发来动作，A 不发，B 拉门的动作就开始不了。等别人之前，要先放开臂，或者发一个原地保持的动作。

## 6. 接 RoboDojo（已接通）

代码在 `robot/robodojo/`：`RoboDojoDriver`（驱动），注册名 `robodojo`。RoboDojo 本身一行没改。

### 6.1 怎么跑起来

平时由 TUI 启动（4.9）。手动启动：

```bash
python -m robot --session <对话文件夹> --driver robodojo --config robodojo.json
```

- `robodojo.json`（驱动配置）：`{"task": "stack_bowls", "layout_id": 0, "device_id": 5}`。`task` 和 `layout_id` 就是从哪个场景开始：`layout_id` 指 `Assets/Eval_Layout/RoboDojo/<env_cfg>/<layout_seed>/stack_bowls_<layout_id>.json` 这个评测布局，默认 0。其余可选项：`env_cfg`（默认 `arx_x5`）、`layout_seed`（评测布局集，默认 0）、`step_lim`（这一回合的步数上限，见下）、`finish_on_episode_end`（RoboDojo 判回合结束时底层退出，默认 true）、`headless`（默认 true）、`max_joint_delta_per_tick`、`max_gripper_delta_per_tick`（每拍指令最多变多少，默认 0.034906585 rad 和 0.1，见 6.2）。录像不是驱动的选项，在 `config.json` 里开（2.10）。
- **步数上限**：不写 `step_lim`，就沿用 RoboDojo 为这个任务定的上限（任务构造时自己设的 `env.step_lim`，比如 `stack_bowls_random` 800 步、`stack_blocks` 550 步）；写了才覆盖。按这个顺序取：对话 `launch.json` 的 `step_lim` → 环境 `config.json` 的 `driver.step_lim` → 任务自带的上限。哪一处省略或写 `null` 都算没写，不表示不限步数；环境 `config.json` 默认不写这一项。驱动拿到值才覆盖 `env.step_lim`，步数检查照旧由 RoboDojo 自己在 `take_action` 后做，不另加限制。例：两处都没写，`stack_bowls_random` 是 800；`config.json` 写 2000、`launch.json` 没写，是 2000；`launch.json` 再写 3000，是 3000。status.json 的 `step_limit` 显示的就是这个生效值（2.11）。`step_lim` 沿用 RoboDojo 的名字；它和 status.json 的 `steps` 都是对 `take_action` 的计数，和拍号是两回事。
- 启动约 1 分钟（Isaac Sim 约 15 秒，建场景、cuRobo 编译内核占其余时间）；之后每拍约 140 ms（含每拍存一次场景）。要规划路径的动作在开始的那一拍多花一次规划，约 0.07 s，找不到路径时约 0.1～0.2 s。

### 6.2 驱动怎么做

- **建环境**：照 RoboDojo `src/eval_client/main.py` 的做法拼配置、调 `create_eval_env`，只服务一个环境（`num_envs=1`）。策略服务器的客户端换成一个什么都不发的替身（RoboDojo 重置时会调它）。
- **摆好布局、登记成功条件**：`start()` 最后按配置的 `layout_id` 调 `env.reset(seed=[layout_id])` 摆出布局（任务没有这个布局就报 `RobotError`），再照 `run_eval()` 开头调 `run_reward()`、`get_score()`（任务的这两个方法登记成功条件和评分规则，只在这里调一次）。不登记的话 RoboDojo 把"没有检查项"算成功，第一拍就结束回合。
- **一拍**：两条臂的目标拼成 `left/right_arm_joint_state`、`left/right_ee_joint_state` 四个键，调一次 `env.take_action`，是仿真里的 0.04 秒（驱动的 `TICK`，`tick_seconds()` 返回的就是它）。没有动作的臂沿用上一次的指令（还没下过指令时用当前实测值）。
- **臂、相机和动作是什么**：只写在驱动的 `ARMS`、`CAMERAS`、`ACTIONS` 里，底层原样写进每个本体的 body.json（2.8），这里不再抄。`cameras()` 按环境实际有的相机从 `CAMERAS` 取说明，缺说明的相机在启动时直接报错。动作有 17 种：`move_joints`、`move_ee`、`go_home`、`set_gripper`、`stay`（可选 `steps`：停几拍，默认 1），和 12 个 `ego_` 动作（`ego_move_forward` / `backward` / `left` / `right` / `up` / `down` 填厘米 `cm`，`ego_turn_left` / `right`、`ego_tilt_up` / `down`、`ego_twist_left` / `right` 填度数 `degrees`，都只收正数）。腕部相机的说明写明它在夹爪上方、顺着手指看：画面的左边是夹爪自己的左边，画面的上方大致是夹爪自己的上方。
- **夹爪的形状**（`gripper(arm)`）：从 RoboDojo 机器人对象的 `urdf_path`（X5A.urdf）读。手掌是末端连杆 link6，在末端后面 `gripper_bias`（0.145 m）处；两根手指是 `gripper_joints_name`（joint7、joint8）这两个平移关节带动的 link7、link8，位姿按关节的 origin 和 axis 算。关节值按 RoboDojo 自己的夹爪控制换算：开度 g 时主关节（`gripper_move.base`）= `gripper_scale` 下限 + g ×（上限 − 下限）（`sign` 为 −1 时反过来），从动关节按 `gripper_move.mimic` 的系数和偏移跟随。X5 的手指网格沿末端的 x 长 8.6 cm，指尖在末端前 1.3 cm；全开时两指内侧相距 8.9 cm。
- **动作走哪条路**：动作开始的那一拍，驱动算出一条从手臂实测关节出发的关节路径。从实测出发而不从上一次的指令出发：臂被东西挡住、停在半路时，上一次的指令不在它站的地方，从指令出发的路径会接着往挡住它的东西上推（实测：交瓶子时左臂停在离目标 36 cm 处，再发同一个目标 0.6 秒就报完成，臂一动不动）。
  - `move_joints` 是到目标关节的直线，不规划；`set_gripper`、`stay` 关节停在上一次的指令上。
  - `move_ee` 把目标从抓取中心退回 `link6`、减去环境原点、换到臂的基座系，让 RoboDojo 规划器的逆运动学（`planner.ik_solver.solve_pose`，`return_seeds=32`）交出全部解，取离实测关节最近的那组（关节 1～5 先换到最近的 2π 等价值），再 `planner.plan_joint` 过去；逆运动学没解时退回 `planner.plan_path(实测关节, 目标, real_robot_pose=臂的基座位姿)`。终点要底座转超过 120° 或任一关节转超过 π 的，动作失败。规划器是 RoboDojo 为 X5 建的那一个，两条臂共用；碰撞世界见下面"规划避开什么"。
  - `go_home` 调 `planner.plan_joint(实测关节, HOME 换到离实测最近的 2π 等价值)`，和 HOME 是同一个姿态（RoboDojo 的回原位判定比的是末端位姿，不看关节值）。`HOME` 是写死在驱动里的开局关节，6 个都是 0（`x5.py:24`；实测各布局开局都是 0，见 6.3）。默认将夹爪指令设为全开（1），只用夹爪自己所需的拍数插值，到位后保持；不等关节走完才张开，以减少回合先结束、手指还没来得及张开的情况。传 `open_gripper: false` 则全程保持上一次夹爪指令。
  - ego 动作的目标是末端的实测位姿右乘夹爪系里的一步：平移沿夹爪的一根轴走 `cm` 厘米，转动绕过抓取点的一根轴转 `degrees` 度，再像 `move_ee` 一样规划。前 = +x，左 = +y，上 = +z（腕部相机那一侧）；`ego_turn_left` 绕 +z，`ego_tilt_up` 绕 −y，`ego_twist_left` 绕 −x，反向的动作反过来。目标从实测位姿算，和 agent 读到的状态、腕部画面一致；路径也从实测关节出发。
  - 规划失败，动作立即以 `Failed:` 结束，臂不动。
  - 规划避开什么（`_load_obstacles`，每次规划前）：桌子，加上这一拍头部相机看到的东西。深度换成臂基座系的点，桌面 1 cm 以上的按 2 cm 一格：一列里的点都低于 12 cm 的，是立在桌上的东西，从桌面填实到最高点；12 cm 以上只放看到的格子。离手臂碰撞球 2 cm 内的点是手臂自己；另一条臂留作障碍。手不在 cuRobo 的模型里，工具连杆上加 128 个球位：手指按夹爪网格在当前读数下的形状，夹爪按指令合上、读数大于合空（0.2）时再加抓取点 8 cm 内的点，跟着手走。起点姿态的手臂和手 1 cm 内的方块去掉（手臂站的地方没有别的东西），目标抓取点 6 cm 内的方块也去掉（手要去碰它）。规划不到时 `Failed:` 说明会撞到桌子或桌上的东西。头部相机只从上面看：被挡住的、看不到的地方当空的。
  - 规划器的桌面比真实的低 2.5 cm（见 6.3），手指现在在模型里，但碰撞只按 2 cm 的球算。以前（只管到手腕时）让手指伸进桌面的目标照样能规划出来，走的时候指尖碰到桌面，臂停在那里，动作照样报 "Ran"。实测：手指朝下、抓取点发到 z = 0.70 m，夹爪停在 0.779 m，姿态偏了 13°。从开局的折叠姿态往下走也一样：cuRobo 认为能走，PhysX 里臂和自己碰上，往下 3 cm 停在差 34 mm 的地方。
  - 不用 `solve_ik` 加直线：它只给一个解，有时离当前关节很远。实测从开局往后 3 cm，8 次里 3 次给出要转 9.6、3.1、9.5 rad 的解，直线走过去会扫过桌子和臂自己；`plan_path` 对同一个目标直接失败。`plan_path` 自己也会绕：X5 的关节 1～5 限位是 ±10 rad（`X5A.urdf`），同一个位姿有好几组差 2π 的解，它不总是停在离起点最近的那组。2026-11-28 离线重放此前全部会话里的 1978 次 `move_ee` 和 ego 动作：7 次路径转超过 π，最多 9.4 rad（一个 15° 的 `ego_turn_right`），臂绕着底座甩一圈多，撞上另一条臂或桌上的东西。2026-11-28 起的做法是 `plan_path` 的路径转超过 π 时改用逆运动学最近解。2026-12-03 发现这还不够：`plan_path` 挑终点看的是它自己的代价，手指侧着指向另一条臂的位姿，它常挑底座转半圈的解（转 2.9 rad，没超过 π，拦不住）；兜底用的 `solve_ik_to_joint` 只给它认为最好的一个解，也可能是翻过去的（v5 那次实际走到的关节和这个解几乎一样）。所以改成上面那样，由驱动在全部逆运动学解里挑最近的。离线回放 2288 个动作（含 12-02 的 326 个）：成功率 92.9% → 93.4%，底座转超过 120° 的 7 次 → 0，两种都成功的 2117 个里 2106 个终点不变。脚本和结果在 `/data/yuqingchi/tmp/emerge-curobo/`（`flip_repro.py`、`replay_nearest.py`）。
- **一个动作走几拍**：驱动在动作开始的那一拍算，节点不填。关节指令沿上面那条路径走（从实测关节出发）；夹爪从上一次的指令直线插值到目标（`go_home` 如上提前到达）；没控制的部分停在上一次的指令上。还没下过指令时，上一次的指令就是实测值。路径的总行程 S 和拍数 N 取

  ```
  S = Σ_k max_i |q(k+1)_i − q(k)_i|
  N = max(1, ceil(S / max_joint_delta_per_tick),
             ceil(|g目标 − g上次| / max_gripper_delta_per_tick))
  ```

  q(k)_i 是路径上第 k 个点第 i 个关节的角度（rad）：每一段取变化最大的那个关节，累加起来就是 S，直线时 S = max_i |q目标_i − q实测_i|。g 是夹爪开度指令（0 闭合到 1 全开），ceil 向上取整；夹爪没控制时差为 0，不影响 N。第 n 拍的关节指令取路径上行程走到 S·n/N 的那一点，所以每拍每个关节的指令变化都不超过 max_joint_delta_per_tick；直线时就是匀速插值。夹爪的起点用上一次的指令而不用实测值，是为了不松手：夹爪夹着东西时实测开度停在物体宽度（比如 0.53），指令却是 0，从实测值出发，第一拍的指令就会跳回 0.48，等于先松手（实测：带 `gripper=0` 抬起 10 cm，方块在第一拍滑了 4.7 mm；从上一次的指令出发不滑）。例：关节最大要转 0.5 rad、夹爪从 1 关到 0，按默认上限 0.0349 rad（2°）和 0.1，关节要 ceil(14.3) = 15 拍、夹爪要 10 拍，取 15 拍；`stay` 走 `steps` 拍（默认 1），零幅度的动作是 1 拍。除 `go_home` 提前张爪外，各部分指令在同一拍到达目标。两个上限在 `config.json` 的 `driver` 里（`max_joint_delta_per_tick` 默认 0.034906585，`max_gripper_delta_per_tick` 默认 0.1），构造驱动时检查，必须是有限的正数。它们限的是指令，不是真实的运动速度：走满 N 拍动作就结束，臂可能还没到（比如被东西挡住）；设夹爪的动作例外，走满 N 拍后停在最后的指令上，等手指停下（一拍里读数变化小于 `FINGERS_STILL` = 0.01）才结束，最多再走 `FINGERS_WAIT` = 25 拍，因为手指跟在指令后面好几拍（从全开合到 0，指令到位时手指才走一半，再 2 拍停下；张开要再约 7 拍）。结果一句话只说跑完了（`"Ran move_ee on left_arm."`），到没到看之后的本体状态和观测。拍数只记在驱动的 DEBUG 日志里。

- **观测**：关节 `rm.get_joint`，夹爪取 `rm.get_end_effector_real_val` 的实测值，按 `gripper_scale` 归一化并截到 0~1。`gripper_scale` 是 -0.01～0.044 m，而手指关节的下限是 0（X5A.urdf），所以两指合拢、中间没东西时读数是 0.185，不是 0：指令 0 越过两指相碰的位置 1 cm，是为了让手指压紧中间的东西。图像和深度取同一次 `env.get_obs()` 的 `vision.<相机>.color` 和 `vision.<相机>.depth`。`take_action` 只推物理、不渲染，`get_obs()` 先把相机渲到当前状态再取数；驱动把这次观测留着，直到世界再动（`execute_action`、`load_scene`）才作废，所以一拍只渲一次：快照的图像和深度、开着录像时这一拍的帧，用的都是这一次。内参取 `camera_manager`，外参取 `camera_manager` 再右乘 `diag(1, −1, −1, 1)`：RoboDojo 的相机按 USD 摆（x 右、y 上、朝 −z 看），换成 OpenCV 光学系才和内参对得上（实测：三个相机把桌面像素反投影，换算后 z = 0.7652～0.7655 m，桌面在 0.765 m；不换算是 1.18 m、1.85 m）。`get_extra` 只给任务指令：`{"instruction"}`；步数在 status.json 里（见下面的"任务回合"）。
- **深度**：`arx_x5` 默认不开深度，相机配置里每个相机的 `distance_to_image_plane` 标注器也是注释掉的。驱动在 `start()` 读进配置后在内存里打开：`observation.vision.depth = true`（`approximate_depth` 关掉），给每个相机加上 `distance_to_image_plane_capture` 标注器。RoboDojo 的文件不改。
- **末端**：末端是夹爪的抓取中心，在 `link6`（RoboDojo 报位姿、规划用的 link）沿它的 x 轴前方 `gripper_bias` 处，这个数取自 RoboDojo 的机器人配置，X5 是 0.145 m。`get_ee_pose` 返回 `link6` 位姿往前挪这一段；规划前把目标退回 `link6`。末端坐标系：x 从手腕穿过两指向外，y 是两指开合的方向，z = x × y，写在 `ARM` 的说明里。实测：两指指尖的中点在 `link6` 系里是 (0.1576, 0, −0.0001) m，各种姿态下都不变，抓取中心比指尖靠后约 1.3 cm。
- **录像**：由底层做（2.10），驱动只管把图交出来。RoboDojo 自己每调一次 `get_obs()` 就往它的回合视频里追加一帧，写在它的 `eval_result/` 下，只在 `run_eval()` 里收尾；驱动不调 `run_eval()`，所以在 `start()` 里把这个追加关掉，不留半截的临时视频。
- **任务回合**（status.json，2.11）：都在拍快照时读，和本体状态、观测同一拍；读的是上一次 `take_action` 末尾 `is_episode_end()` 算好的结果，读本身不改任何东西。
  - `steps` 是 `env.take_action_cnt[0]`；`step_limit` 是此刻生效的 `env.step_lim`，读环境，不读配置文件。
  - `success`：RoboDojo 的 `env.success` 一开始就是 true，进行中一直是 true，只在回合失败或步数用完时变成 false，所以不能直接照抄。回合结束（`env.end_flag[0]`）而 `env.success` 仍为 true，才是成功。
  - `end_reason`：`end_flag` 为 false 是 null；`env.success` 为 true 是 `"success"`；否则步数到了上限（`take_action_cnt ≥ step_lim`）是 `"step_limit"`，其余是 `"failure"`（任务的查询次数超了、检查函数把 `env.success` 置 false、布局不稳等）。`is_episode_end` 先查成功，所以在最后一步刚好成功也是 `"success"`；到了上限还没成功就是 `"step_limit"`，哪怕最后一步环境也判了失败。
  - `score` 是评分管理器的 `env.reward_manager.get_score()[0]`：`is_episode_end` 里的 `get_reward()` 每一步按这一步的结果算好、缓存起来，`get_score()` 直接交出缓存；第一次 `take_action` 之前没有缓存，算出来是 0。不调任务的 `env.get_score()`，它登记评分规则，只在 `start()` 调一次。尺度是 RoboDojo 原始的 0～100：`stack_bowls_random` 两只碗摞好、夹爪张开是 15，成功是 100（没成功时不给最高一档）。54 个任务里 34 个登记了评分，其余 20 个得分一直是 0，成功了也是 0。RoboDojo 自己的 `run_eval` 记成绩时成功算 1.0、否则得分 ÷ 100，status.json 不做这一步换算。
- **回合结束**：RoboDojo 在任务成功、失败或步数用完时结束回合，之后不再执行动作；`finish_on_episode_end` 为 true（默认）时底层随之退出，退出前补发最后一拍（4.6）。恢复场景时按当前的 `step_lim` 重新判断：因为步数用完而结束的，步数还有余量就继续，没有就仍是结束、`env.success` 为 false；因为任务成功而结束的，仍是结束；因为失败而结束的，恢复后回合继续（`_restore` 只保留成功和步数用完这两种结束）。得分恢复不了（见"还恢复不了的"），恢复后从 0 重新算。
- **场景文件**（JSON）：`{"task", "layout_id", "state"}`。`state` 里有：每条臂全部关节的位置和速度；每个物体（刚体、关节体、几何体）的位姿、速度、关节；流体的粒子位置；RoboDojo 的步数和回合标志；每条臂上一次的指令。`start()` 已经按配置摆好布局，`load_scene` 先核对文件里的 `task`、`layout_id` 和配置一致（对不上就报错，不往别的布局上硬写），再把 `state` 写回去。
- **已实测**：把左臂摆到一个姿态后 `kill -9`，再用同一条命令启动，关节差 < 0.001 rad，碗的位姿、夹爪、步数一致，拍号接着数。
- **还恢复不了的**（会写在 `state.not_restored` 里）：任务的奖励记录（RoboDojo 存在任务对象内部）；布料（garment）类物体还没写。

### 6.3 RoboDojo 要注意的事实

| 事实 | 位置 |
|---|---|
| 一次 `take_action` 推进 0.04 秒：内部 10 个物理子步，前 8 步插值，后 2 步保持。每调用一次都计入 `step_lim` | `src/eval_client/eval_env.py:475` |
| 关节动作必须同时给齐四个键：`left/right_arm_joint_state`（各 6 维）和 `left/right_ee_joint_state`（各 1 维） | `eval_env.py:358` |
| 一次动作里两条臂不能混用关节空间和末端空间 | `eval_env.py:351` |
| 末端模式每步只做一次 IK；IK 失败时那条臂不报错，原地不动 | `eval_env.py:415` |
| obs 里的夹爪是上一次的命令值，不是实测值；1 表示全开 | `env/observation_manager/obs_manager.py:190`、`env/reward_manager/func_parser.py:1523` |
| obs 里的末端位姿相对环境原点，相机外参却是世界系，驱动要统一成一个坐标系 | `env/robot_manager/robot_manager.py:131`、`env/camera_manager/camera_manager.py:469` |
| 相机外参是相机 xform 的世界位姿，相机相对 xform 不转，所以是 USD 的相机约定（x 右、y 上、朝 −z 看）；内参是 OpenCV 的像素约定，`cx = 宽/2` | `env/camera_manager/camera_manager.py:454`、`env/camera_manager/camera_manager.py:469`、`env_cfg/camera/template.py` |
| 深度要开两处：`env_cfg/arx_x5.yml` 的 `observation.vision.depth`，和 `env_cfg/camera/camera_config.yml` 里每个相机的 `distance_to_image_plane` 标注器（默认注释掉） | `env/observation_manager/obs_manager.py:141`、`env/camera_manager/capture/tiled_capture_manager.py:86` |
| 末端位姿和规划都是 `link6`（法兰），两指沿 `link6` 的 y 轴开合，抓取中心在它的 x 轴前方 `gripper_bias` = 0.145 m | `Assets/Robots/x5/robot_config.yml`、`Assets/Robots/x5/X5A.urdf`（`joint7`、`joint8`） |
| `take_action` 只推物理、不渲染（`step()` 里是 `sim_step(render=False)`），相机的图停在上一次渲染；`get_obs()` 先用 `render_for_capture()` 把相机渲到当前状态再取数 | `eval_env.py:642`、`env/observation_manager/obs_manager.py:81` |
| `get_obs()` 只渲染、不推进物理，但会往回合视频里追加一帧；视频只在 `run_eval` 里由 `save_video` 收尾，`reset` 和 `close` 会把没收尾的丢掉 | `eval_env.py:269`、`eval_env.py:921`、`eval_env.py:199`、`eval_env.py:224` |
| 任务成功、失败或步数用完时回合结束；每次 `take_action` 之后都会自动检查 | `eval_env.py:465`、`eval_env.py:841` |
| `env.success` 初始是 true（构造和 `reset` 都这样设），进行中一直是 true；`is_episode_end` 先看奖励，达到 1 就把 `end_flag`、`success` 都置 true，否则步数到上限或 `success` 已被置 false 时，`end_flag` 置 true、`success` 置 false | `eval_env.py:114`、`eval_env.py:218`、`eval_env.py:841` |
| 回合结束或步数到上限后，`take_action` 直接跳过，`take_action_cnt` 不再增加 | `eval_env.py:368` |
| 每个任务在构造时自己设 `self.step_lim`（`stack_bowls_random` 800，`stack_blocks` 550） | `task/RoboDojo/tasks/stack_bowls_random.py:9`、`task/RoboDojo/tasks/stack_blocks.py:19` |
| 两个同名的 `get_score`：任务的 `get_score()` 登记评分规则；评分管理器的 `get_score()` 读结果，交出 `get_reward()` 缓存的分数（0～100），没有缓存时现算、不改状态 | `task/RoboDojo/tasks/stack_bowls_random.py:36`、`env/reward_manager/reward_manager.py:650`、`reward_manager.py:527` |
| 两条臂共用一个 CuRobo 规划器，RoboDojo 给的碰撞世界里只有桌子（驱动每次规划前换成桌子加头部相机看到的东西，见 6.2） | `robot_manager.py:51`、`env/planner_manager/curobo_planner.py:425` |
| `plan_path` 的目标是 `link6` 相对环境原点的位姿，`real_robot_pose` 是臂的基座位姿，用来换到规划器的坐标系；`plan_joint` 收起止关节；两者都返回 `{"status": "Success" / "Fail", "position": 路径上每个点的 6 个关节}` | `env/planner_manager/curobo_planner.py:153`、`curobo_planner.py:205` |
| cuRobo 的碰撞模型只有 `base_link`、`link1`～`link6`、`camera_base`、`camera`，没有手指（`link7`、`link8`）；`link6` 的碰撞球沿它的 x 轴只到 0.09 m，指尖在 0.158 m。规划器的桌面顶在 0.74 m（`table_height=0.74`），真实桌面在 0.765 m | `Assets/Robots/x5/curobo.yml`（`collision_link_names`、`collision_spheres`）、`env/robot_manager/robot_manager.py:539` |
| 开局姿态（关节全 0）下往夹爪的下方走，要关节 3 往负方向转；Isaac 里关节 1～5 的限位是 ±10 rad，挡住它的是臂自己（PhysX 打开了自碰撞），cuRobo 的碰撞球没算到。实测往下 3 cm：规划要关节 3 到 −0.110，实际停在 −0.036 | `env/robot_manager/robot_config/x5.py:15`（`enabled_self_collisions=True`） |
| `solve_ik` 只返回一个解（`return_seeds=1`），可能离当前关节很远；`plan_path` 先解 32 个逆运动学解、再优化轨迹，找不到无碰撞的路径时返回 `Fail` | `curobo_planner.py:337`、`curobo_planner.py:153`、`third_party/curobo/curobo/_src/motion/motion_planner.py:233` |
| 臂的初始关节 6 个都是 0；所有任务都用同一份机器人配置（`arx_x5` → `dual_x5`），任务代码不改它。实测 stack_bowls 布局 0～5、stack_blocks 布局 0～3，开局两条臂都是 0（\|q\| < 3e-12） | `env/robot_manager/robot_config/x5.py:24`、`env_cfg/robot/dual_x5.yml` |
| 54 个任务里 47 个把"两臂回到原位"写进成功条件（`all_robot_back_to_origin` / `is_robot_back_to_origin`）：末端位置每个方向和原点差不超过 0.15 m、姿态差不超过 20°，原点是回合开始时末端的实测位姿 | `env/reward_manager/reward_manager.py:829`、`env/reward_manager/func_parser.py:1631` |
| 左臂基座在 (-0.3, -0.45, 0.765)，右臂在 (0.3, -0.45, 0.765)；关节速度上限 5 rad/s | `env_cfg/robot/dual_x5.yml`、`env/robot_manager/robot_config/x5.py:41` |
| 同一任务内换布局用 `env.reset(seed=[i])`；换任务要重启 Isaac 进程 | `src/eval_client/main.py` |
| 布局文件 `Assets/Eval_Layout/<基准>/<配置>/<种子>/<任务>_<编号>.json` 记录物体的初始摆放。`env.reset(seed=[编号])` 按这个文件重建场景，臂回到初始姿态 | `env/seed_manager/seed_manager.py`、`src/eval_client/eval_env.py:208` |
| 场景里的物体分刚体、关节体、布料、流体等几类，各自读状态的方式不同 | `env/scene_manager/objects/`、`env/scene_manager/layout_manager.py:420` |
| 回合进行中调 `env.reset`，会把 RoboDojo 的步数清零，main.py 也会把这一回合的成绩记在新布局名下 | `eval_env.py:208`、`eval_env.py:771` |

## 7. 2.0 要改的

- **共用一个环境**：agent 和底层共用 EmergePolicy2.0 这个 conda 环境。`robot/` 用到的 numpy、Pillow 已加进 `pyproject.toml` 的依赖，并装进了这个环境。
- **Python 3.11（已做）**：Isaac Sim 5.1 只支持 3.11，EmergePolicy2.0 已换成 3.11。2.0 里两处 PEP 695 泛型改成了 `TypeVar`（`emerge/runtime/context.py`、`emerge/storage/artifacts.py`），`requires-python` 改成 `>=3.11`。
- **环境里装了什么**：按 RoboDojo `scripts/install.sh` 的版本装 PyTorch 2.7.0+cu128、Isaac Sim 5.1、Isaac Lab（`third_party/RoboDojo/third_party/IsaacLab`）、cuRobo（不编译，内核运行时编译），以及 RoboDojo 锁定的那些包；再装 emerge 和 robot（editable）。和 RoboDojo 的锁定只有一处不同：emerge 依赖的 anthropic 要 `typing_extensions>=4.14`，而 `isaacsim-kernel` 写死了 4.12.2，这里放开成 4.16（`typing_extensions` 只增不删，Isaac Sim 实测能跑）；rich 按 emerge 的要求是 13.9.4。安装脚本在 `/data/yuqingchi/tmp/emerge-robot/install/`。
- **安装时要注意的网络情况**：这台机器走代理约 1 MB/s；国内镜像直连快，但只对 HTTP/2 快，HTTP/1.1 每个连接被限到约 0.2 MB/s。pip 只会 HTTP/1.1，所以用 uv（HTTP/2）装包；Isaac Sim 的 wheel 在 `pypi.nvidia.cn`（PyPI 上的 isaacsim-* 只是占位包）；资产从 `hf-mirror.com` 多连接并行下载。
- **RoboDojo 自己的准备**：子模块 IsaacLab、curobo、XPolicyLab 按锁定版本拉取；资产在 `third_party/RoboDojo/Assets`（41 GB）；`utils/update_embodiment_config_path.py` 要在 RoboDojo 根目录跑一次，生成带本机绝对路径的 `Assets/Robots/*/curobo.yml`。
- **TUI 搬到顶层 `tui/`**：从 `emerge/tui/` 搬出来，和 `emerge/`、`robot/` 并列，依赖这两个包（反过来没有依赖）。`emerge` 命令指向 `tui.cli:main`：终端里打开 TUI，否则走 emerge 的 headless；`python -m emerge` 只剩 headless。emerge 为此加了 `config.api_key_missing()` 和 `Application.create(new_session=True)`。
- **新增 `robot/`**：在仓库根目录，和 `emerge/` 并列，是一个独立的包，不依赖 `emerge`。`pyproject.toml` 的打包列表里加上了它。graph、runtime 不依赖它；emerge 里用到它的只有共享工具库 `emerge/tools_library/robot.py`（第 5 节），用的是 agent deps 里的 `session_dir`、`run_id`、`node_id`，节点的 `ctx` 里就有这三样：

```
robot/
  __init__.py                 对外导出 base 里的类
  __main__.py                 命令行入口：python -m robot --session ... [--driver ... --config ...] [--robot-config ...]；读并校验 config.json（2.10）
  base/                       所有环境共用的部分；三方互不调用，只通过对话的 robot/ 文件夹交流
    errors.py                 RobotError、ArmHeld、ArmBusy、BodyViolation、ManifestError
    protocol/                 robot/ 文件夹本身：三方共同遵守的约定，不认识任何一方
      paths.py                每个文件放在哪
      manifest.py             manifest：谁拥有哪些臂和相机、能发哪些动作；启动时和驱动核对
      frames.py               本体系和世界系之间的位姿换算，位姿和 4x4 矩阵互换（`pose_matrix`、`matrix_pose`）
      fileio.py               整文件原子落盘；两边都写的文件加锁读-改-写（edit_json）
      actions.py              action.json：Holder、Action、Arm、ActionFile（read/edit）；动作的生命周期 Status、status_of
      snapshots.py            state.json、observation.json、status.json：State、Observation、Snapshot、Episode、EndReason；publish、publish_all 的写入顺序；next_tick
    client/                   节点这一侧
      robot_client.py         RobotClient：节点用的接口，读本体、占臂、发动作、读状态和观测、按图找回拍它的相机（read_camera）、把像素按深度换成点（locate_pixels）；body_names
    simulation/               仿真这一侧
      driver.py               RobotDriver：抽象类，每个环境继承它；SceneChoice、ActionSpec
      capture.py              快照：take 在仿真线程从驱动取数据、拷一份（其中的图由 take_images 取，录像每拍也用它）；cut 在写盘线程按 manifest 切成各本体的一份，numpy 转成 list，图像编成 JPEG，深度存成 .npz
      writer.py               写盘线程：快照和跟在它后面的动作结束状态，按交给它的顺序写
      recorder.py             录像：开着 record 时一拍一帧，每个相机一个 mp4，在自己的线程里交给 ffmpeg 编码，时钟不等它
      loop.py                 run_simulation()：启动（有 robot/scene 就恢复、核对 manifest、写各本体的 body.json）、按节拍推进、开着录像时每拍取一帧、存场景、退出时关闭
    frontend/                 前端（TUI）这一侧
      registry.py             环境注册表：环境名 → 驱动类（`模块:类`，用到时才导入）；也接受直接写 `模块:类`
      launch.py               对话的底层怎么启动（launch.json，record_launch 从头开始，也用来重置），作为子进程运行（SimulationProcess、SimulationStatus）
  robodojo/                   RoboDojo 环境：RoboDojoDriver(RobotDriver)、手写的 manifest.json、config.json
```

- `third_party/RoboDojo` 是 submodule；它的子模块和资产都已拉好，见上。

## 8. 先不做的

- 排队、动作历史。

## 9. 待定

- **一次声明，两边共用**：在 base 里给每个观测接口声明一次它落在哪个文件、哪个位置、按臂还是按相机；底层按声明写，client 按同一份声明读，驱动加一个接口，节点就能直接调同名方法。方向已认可，细节没定。
- **`get_extra` 的去留**：任务指令这类环境特有的接口先不考虑，大概率去掉。
