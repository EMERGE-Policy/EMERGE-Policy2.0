# EMERGE-Policy 2.0

# 一定一定要给你的AI装上项目的skill 再写代码
## 开发用的 skill

`.SKILL/emerge-dev/` 是给写代码的 AI 看的项目说明：项目要做成什么、代码怎么分层、写代码的规矩和验证方法。在仓库根目录装进 Claude Code：

```bash
mkdir -p .claude/skills
ln -sfn ../../.SKILL/emerge-dev .claude/skills/emerge-dev
```

装好后，在这个仓库里开新对话，输入 `/emerge-dev` 加载。装的是软链接，`.SKILL/` 里的内容改了不用重装。
## 安装

### 1. 建环境、拉代码

```bash
conda create -n EmergePolicy2.0 python=3.11 -y
conda activate EmergePolicy2.0
git submodule update --init third_party/RoboDojo
cd third_party/RoboDojo
git submodule update --init third_party/IsaacLab third_party/curobo XPolicyLab
cd ../..
```

### 2. PyTorch 和 Isaac Sim

```bash
pip install torch==2.7.0 torchvision==0.22.0 torchaudio==2.7.0 --index-url https://download.pytorch.org/whl/cu128
pip install "isaacsim[all,extscache]==5.1.0" --extra-index-url https://pypi.nvidia.com
```

### 3. emerge、robot、Isaac Lab、cuRobo 和 RoboDojo 的锁定版本

```bash
pip install "setuptools<82.0.0" setuptools_scm
pip install --no-build-isolation -e ".[robodojo]"
pip install starlette==0.45.3
```

### 4. 资产

```bash
cd third_party/RoboDojo
bash scripts/init_assets.sh
python utils/update_embodiment_config_path.py
cd ../..
```

## 使用

```bash
emerge
```

权限模式：在 TUI 里按 Shift+Tab，或输入 `/permissions`，在两种模式之间切换。

- `ask`（默认）：主 Agent 给机器人发动作、提交会作用于环境的节点之前，先弹框问你，可选允许这一次、这个对话里这个工具都允许或拒绝。没有 TUI 时（stdin 不是终端，`emerge` 进入 headless 模式）没人可问，这类调用一律拒绝。
- `full`：都直接执行，不问。

模式跟着对话保存；新对话的默认模式在工作区 `config.json` 的 `agent.permission_mode` 里设置。

看节点在做什么：在 TUI 里输入 `/view <节点>`，`/view main_agent` 回到主对话。节点视图和主对话一样详细：思考、回复、工具调用和结果；节点收到的消息（任务、主 Agent 发来的消息和回答、数据边送来的消息）和发出的消息（提问、汇报、发到输出端口的消息）用醒目的颜色标出；不是 agent 的节点，显示它自己的 logging、print 和报错。同样的内容也写在对话文件夹里，一个节点实例一份：`runs/<run>/nodes/<节点>/<实例>/node.log`，节点运行时可以用 `tail -f` 跟着看。
