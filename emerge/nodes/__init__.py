"""The node types emerge comes with: registered in every conversation, before the modules `config.nodes` lists.

    robot_agent          an agent carrying out one task on the robot
    grasp_preview        grasps of an object a robot_agent asks about, worked out and drawn on its camera image
    action_comparison    measured motion and changes near the grasp point between two snapshots
    verify               whether something holds in the scene as it is now, judged by looking

The agents inside them have the same deps, `NodeAgentDeps` (deps.py). grasp_preview has no agent: it asks the model
services (model_services/). action_comparison reads the two snapshots without a model.
"""

from emerge.graph.node import Node
from emerge.nodes.action_comparison import ActionComparisonNode
from emerge.nodes.grasp_preview import GraspPreviewNode
from emerge.nodes.robot_agent import RobotAgentNode
from emerge.nodes.verify import VerifyNode

# Every node type emerge comes with, in the order the catalog lists them.
NODE_TYPES: tuple[type[Node], ...] = (RobotAgentNode, GraspPreviewNode, ActionComparisonNode, VerifyNode)

__all__ = ["NODE_TYPES", "ActionComparisonNode", "GraspPreviewNode", "RobotAgentNode", "VerifyNode"]
