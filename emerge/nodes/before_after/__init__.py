"""Arm and camera comparisons. The graph registers BeforeAfterNode from the node module."""

from __future__ import annotations

from .comparison import Comparison, Snapshot, compare
from .visualization import render

__all__ = ["Comparison", "Snapshot", "compare", "render"]
