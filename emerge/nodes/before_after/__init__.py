"""The `before_after` node type: asynchronous before-after action comparison for a body's snapshots.

Watches one body's snapshot directory and sends annotated comparison images and objective kinematic, gripper,
and scene-change metrics to connected operating nodes after each action.
"""

from emerge.nodes.before_after.compare import ArmDiff, Comparison, SceneDiff, compare_ticks
from emerge.nodes.before_after.node import BeforeAfterNode

__all__ = ["ArmDiff", "BeforeAfterNode", "Comparison", "SceneDiff", "compare_ticks"]
