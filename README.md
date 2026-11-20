# EMERGE-Policy 2.0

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

- `ask`（默认）：主 Agent 给机器人发动作、提交会作用于环境的节点之前，先弹框问你，可选允许这一次、这个对话里都允许或拒绝。
- `full`：都直接执行，不问。

模式跟着对话保存；新对话的默认模式在工作区 `config.json` 的 `agent.permission_mode` 里设置。

