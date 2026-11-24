"""The node types emerge comes with: registered in every conversation, before the modules `config.nodes` lists.

    robot_agent   an agent carrying out one task on the robot
"""

from emerge.graph.node import Node
from emerge.nodes.robot_agent import RobotAgentNode

# Every node type emerge comes with, in the order the catalog lists them.
NODE_TYPES: tuple[type[Node], ...] = (RobotAgentNode,)

__all__ = ["NODE_TYPES", "RobotAgentNode"]
