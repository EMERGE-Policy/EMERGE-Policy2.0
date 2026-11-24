"""The `robot_agent` node type, and the agent inside it.

    node.py          the node type: what the main agent places, and how the node ends
    agent.py         the agent inside it, at work until it finishes its task
    tools/           its own tools, and what they act on
    prompts/         its system text
    skills/          its skills, loaded with use_skill (agent/skills.py)
"""

from emerge.nodes.robot_agent.node import RobotAgentNode

__all__ = ["RobotAgentNode"]
