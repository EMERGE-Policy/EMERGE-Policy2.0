"""The `action_review` node type: what each action of an operating node did, reviewed from the snapshots before and
after it and sent back to that node, unasked.

    node.py      the node type: what the main agent places, how it finds the actions to review, and where it sends
                 each review
    review.py    one review: what the actions of one execution did with one body, in words and drawn

The gripper it measures and leaves out of the scene is the shared one of nodes/gripper.py.
"""

from emerge.nodes.action_review.node import ActionReviewNode

__all__ = ["ActionReviewNode"]
