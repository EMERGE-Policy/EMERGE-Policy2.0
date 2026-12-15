"""Explain a grip revision using only the recorded, comparable action prefix."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from emerge.nodes.coding.program import Case, Step, replay


def grip_evidence(steps: tuple[Step, ...], cases: Iterable[Case]) -> list[dict[str, Any]]:
    """List constraints, not a new guard. A changed command invalidates subsequent observations."""
    groups: dict[int, dict[str, set[float]]] = {}
    for case in cases:
        at = case.check.after
        samples = case.trial.samples
        if at > min(len(steps), len(samples)) or steps[at - 1].kind != "set_gripper":
            continue
        if samples[at - 1].status != "completed" or replay(steps, samples[:at]).matched != at:
            continue
        labels = groups.setdefault(at, {"stop": set(), "continue": set()})
        labels[case.check.expected].add(samples[at - 1].after.gripper)
    result = []
    for at, labels in sorted(groups.items()):
        keep, reject = sorted(labels["continue"]), sorted(labels["stop"])
        row: dict[str, Any] = {
            "after": at, "command": steps[at - 1].parameters["gripper"],
            "must_include": keep, "must_exclude": reject,
        }
        # With only rejected readings there is no evidence of where a normal grasp lies.
        if keep:
            bottom, top = keep[0], keep[-1]
            if bottom < 0 or top > 1 or any(bottom <= value <= top for value in reject):
                row["conflict"] = "No single closed interval in [0,1] fits these observations."
            else:
                row["low"] = {"at_most": bottom}
                row["high"] = {"at_least": top}
                below = [x for x in reject if x < bottom]
                above = [x for x in reject if x > top]
                if below:
                    row["low"]["strictly_above"] = max(below)
                if above:
                    row["high"]["strictly_below"] = min(above)
        result.append(row)
    return result
