"""The node types emerge comes with: registered in every conversation, before the modules `config.nodes` lists.

    robot_agent     an agent carrying out one task on the robot
    grasp_preview   grasps of an object a robot_agent asks about, worked out and drawn on its camera image
    action_review   what each action of a robot_agent did, from the snapshots before and after it, sent back unasked
    verify          whether something holds in the scene as it is now, judged by looking

The agents inside them have the same deps, `NodeAgentDeps` (deps.py). grasp_preview and action_review have no
agent: grasp_preview asks the model services (model_services/), action_review only measures and draws. Both work
with an arm's gripper as body.json describes it (gripper.py).
"""

from emerge.graph.node import Node
from emerge.nodes.action_review import ActionReviewNode
from emerge.nodes.grasp_preview import GraspPreviewNode
from emerge.nodes.robot_agent import RobotAgentNode
from emerge.nodes.verify import VerifyNode

# Every node type emerge comes with, in the order the catalog lists them.
NODE_TYPES: tuple[type[Node], ...] = (RobotAgentNode, GraspPreviewNode, ActionReviewNode, VerifyNode)

__all__ = ["NODE_TYPES", "ActionReviewNode", "GraspPreviewNode", "RobotAgentNode", "VerifyNode"]
