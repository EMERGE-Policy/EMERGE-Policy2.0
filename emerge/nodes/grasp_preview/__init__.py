"""The `grasp_preview` node type: grasps of an object an operating node names, worked out and drawn where it sees them.

    node.py      the node type: what the main agent places, the requests it takes, and how one is answered
    gripper.py   an arm's gripper as body.json describes it: checked against a depth image, drawn into a camera image
"""

from emerge.nodes.grasp_preview.node import GraspPreviewNode

__all__ = ["GraspPreviewNode"]
