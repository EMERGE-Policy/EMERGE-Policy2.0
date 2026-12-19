"""The `before_after` node type: what changed between two snapshots of one body.

    node.py      the watcher, its requests and the comparisons sent to connected nodes
    compare.py   arm motion, gripper readings and scene changes drawn on the two camera images
"""

from __future__ import annotations

from emerge.nodes.before_after.node import BeforeAfterNode

__all__ = ["BeforeAfterNode"]
