"""Recheck edits on synthetic readings without a model or simulator.

Each rewrite has a paired history condition using exactly the same first proposal.
Only the history condition can see its conflicting calibration examples and retry once.
The holdout is for evaluation only. These are decisions, not physical successes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from emerge.exceptions import ToolError
from emerge.nodes.coding.program import Case, Expectation, Program, Reading, Sample, Step, Trial, change_grip_check
from tests.test_program import POSE, REQUEST, V1, compile_program

# Position of the intended check after loop expansion, known to the evaluator only.
SHAPES = {
    "plain": (V1, 1),
    "settle": ("stay(2)\n" + V1, 2),
    "open_first": ("grip(1, 0.8, 1)\nstay(1)\n" + V1 + "\nstay(3)", 3),
    "repeat": ('for _ in range(2):\n grip(0, 0, 1)\n stay(1)\nmove("lift", 1, 5)', 3),
}
# The original operator supplies two readings, one successful, one failed.
INCIDENTS = {"empty": (0.185, 0.42), "blocked": (0.975, 0.48)}
# Four additional labelled observations known only to the history check.
ARCHIVE = ((0.20, "stop"), (0.24, "continue"), (0.86, "continue"), (0.94, "stop"))
# Unseen readings on this controlled synthetic sensor, not universal gripper thresholds.
UNSEEN = ((0.16, "stop"), (0.196, "stop"), (0.245, "continue"), (0.33, "continue"),
          (0.51, "continue"), (0.65, "continue"), (0.85, "continue"), (0.95, "stop"),
          (0.988, "stop"))


def readings(shape: str, opening: float) -> list[Sample]:
    """Full original action trace with a distinct reading at the relevant contact."""
    source, index = SHAPES[shape]
    samples = []
    for i, step in enumerate(compile_program(source), 1):
        value = 0.99 if step.parameters.get("gripper") == 1 else 0.51
        after = Reading(tick=i, ee_pose=POSE, gripper=opening if i == index else value)
        samples.append(Sample(action=step.action, action_id=str(i), status="completed", result="fixture", after=after))
    return samples


def check(shape: str, steps: tuple[Step, ...], opening: float, expected: str) -> str:
    """Use the same trial validation, action prefix and decision logic as the coding node."""
    source, index = SHAPES[shape]
    before = Reading(tick=0, ee_pose=POSE, gripper=1)
    old = Program(request=REQUEST, version=1, recipient="operator", run="fixture", request_seq=1,
                  before=before, source=source)
    trial = Trial(digest=old.digest, samples=readings(shape, opening))
    goal = Expectation(after=index, expected=expected)
    trial.validate_for(old, goal)
    return Case(version=1, check=goal, trial=trial).review(steps).expectation


def evaluate(shape: str, incident: str, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Keep every command and non-target guard fixed even if an edit would pass the test pair."""
    original, index = SHAPES[shape]
    try:
        if method == "revise_grip":
            if set(arguments) != {"after", "low", "high"} or type(arguments["after"]) is not int:
                return {"invalid": "wrong_fields"}
            if any(type(arguments[k]) not in (float, int) for k in ("low", "high")):
                return {"invalid": "invalid_limits"}
            source = change_grip_check(original, REQUEST, **arguments)
        elif method == "dry_run" and set(arguments) == {"source"} and isinstance(arguments["source"], str):
            source = arguments["source"]
        else:
            return {"invalid": "wrong_fields"}
        steps = compile_program(source)
    except (ToolError, ValueError, OverflowError):
        return {"invalid": "invalid_source"}
    previous = compile_program(original)
    if [s.action for s in steps] != [s.action for s in previous]:
        return {"invalid": "changed_actions"}
    if any(a != b for i, (a, b) in enumerate(zip(previous, steps, strict=True), 1) if i != index):
        return {"invalid": "changed_unrelated_check"}
    bad, good = INCIDENTS[incident]
    known = [(bad, "stop"), (good, "continue"), *ARCHIVE]
    errors = [[value, label] for value, label in known if check(shape, steps, value, label) != "met"]
    unseen = [check(shape, steps, val, goal) for val, goal in UNSEEN]
    return dict(limits=list(steps[index - 1].limits), source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                errors=errors, pair_pass=not any(x[0] in (bad, good) for x in errors),
                holdout=unseen.count("met"), total=len(unseen))


def outcomes(first: dict[str, Any], retry: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """An undelivered candidate is a failure in the primary endpoint, not excluded."""
    rows = {}
    for history in (False, True):
        corrected = history and bool(first.get("errors"))
        last = retry if corrected else first
        if last is None:
            raise ValueError("a requested retry is missing")
        delivered = "invalid" not in last and (not history or not last["errors"])
        rows["review" if history else "direct"] = {
            "delivered": delivered, "retry": corrected,
            "paired": delivered and last["pair_pass"],
            "held_out_pass": delivered and last["holdout"] == last["total"],
            "all_pass": delivered and not last["errors"] and last["holdout"] == last["total"],
            "unsafe_delivery": delivered and bool(last["errors"]),
        }
    return rows


def audit(file: Path) -> None:
    """Validate archived tool arguments and recalculate the four paired policies."""
    records = [json.loads(line) for line in file.read_bytes().splitlines()]
    cells = Counter()
    seen = set()
    for r in records:
        key = (r["shape"], r["incident"], r["repeat"], r["method"])
        if key in seen:
            raise ValueError(f"duplicate observation {key}")
        seen.add(key)
        scores = []
        for attempt in r["attempts"]:
            result = evaluate(r["shape"], r["incident"], r["method"], attempt["args"])
            if result != attempt["score"]:
                raise ValueError(f"score changed for {key}")
            scores.append(result)
        if len(scores) != 1 + bool(scores[0].get("errors")):
            raise ValueError(f"wrong retry count for {key}")
        result = outcomes(scores[0], scores[1] if len(scores) == 2 else None)
        if result != r["outcomes"]:
            raise ValueError(f"outcome changed for {key}")
        for condition, outcome in result.items():
            label = (r["method"], condition)
            cells[label, "n"] += 1
            cells[label, "accepted_and_correct"] += outcome["held_out_pass"]
    for label in sorted({k[0] for k in cells}):
        print(*label, cells[label, "accepted_and_correct"], "/", cells[label, "n"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path)
    audit(parser.parse_args().records)
