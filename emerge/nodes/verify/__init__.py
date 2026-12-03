"""The `verify` node type: whether something holds in the scene as it is now, judged by looking.

    node.py          the node type, the model call that judges, and its verdict tool
    prompts/         its system text
"""

from emerge.nodes.verify.node import VerifyNode

__all__ = ["VerifyNode"]
