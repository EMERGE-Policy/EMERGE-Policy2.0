"""Compare the same candidate sources with zero, one or two scripted decision checks.

Use the two recorded v1 trials from check_coding. A second synthetic grid probes sensitivity
to exact-value fitting. No result here describes physical grasp quality.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from emerge.exceptions import ToolError
from emerge.nodes.coding.program import Case, Expectation, Program, Trial, replay
from tests.test_program import V1, V2, compile_program, trial

# The two observed values were 0.185 and 0.42. This grid tests the declared behaviour on other inputs.
_GRID = {"stop": [0.16, 0.18, 0.19, 0.20], "continue": [0.24, 0.33, 0.51, 0.65]}
_CANDIDATES = {
    "wide": V1,
    "always_stop": V1.replace("0, 1)", "0.99, 1)"),
    "fitted": V1.replace("0, 1)", "0.419, 0.421)"),
    "guarded": V2,
    "changed_first_action": V2.replace("grip(0,", "grip(0.1,"),
    "wait_instead_of_lift": V2.replace('move("lift", 1, 5)', "stay(1)"),
    "no_next_action": "grip(0, 0.21, 0.9)",
    "invalid": "stay(100)",
}


def read_case(folder: Path, expected: str) -> Case:
    """Use the first delivered program and its robot-side trial, never the subsequent repair attempt."""
    programs = [Program.model_validate_json(p.read_bytes()) for p in folder.rglob("program.json")]
    first, = [p for p in programs if p.version == 1]
    assert first.source == V1
    path, = folder.glob(f"**/trials/{first.key}/trial.json")
    recorded = Trial.model_validate_json(path.read_bytes())
    assert recorded.digest == first.digest
    assert replay(compile_program(V1), recorded.samples).decision == "finished"
    return Case(version=1, check=Expectation(after=1, expected=expected), trial=recorded)


def compare(root: Path, output: Path) -> None:
    """Change only the evidence supplied to the same compiler, scoring an unknown as unknown."""
    cases = [read_case(root / "empty", "stop"), read_case(root / "nominal", "continue")]
    assert [case.trial.samples[0].after.gripper for case in cases] == [0.185, 0.42]
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    for name, source in _CANDIDATES.items():
        row = {"candidate": name, "syntax": "accepted", "empty": "", "nominal": "", "paired": "",
               "grid_met": 0, "grid_missed": 0, "grid_unknown": 0}
        try:
            steps = compile_program(source)
        except ToolError:
            row.update(syntax="rejected", empty="n/a", nominal="n/a", paired="rejected")
            rows.append(row)
            continue
        checks = [case.review(steps).expectation for case in cases]
        row["empty"], row["nominal"] = checks
        row["paired"] = "blocked" if "missed" in checks else "inconclusive" if "inconclusive" in checks else "met"
        for expected, readings in _GRID.items():
            for reading in readings:
                decision = replay(steps, trial(reading))
                result = decision.evaluate(Expectation(after=1, expected=expected))
                key = "grid_unknown" if result == "inconclusive" else f"grid_{result}"
                row[key] += 1
        rows.append(row)
    assert [row["paired"] for row in rows] == [
        "blocked", "blocked", "met", "met", "inconclusive", "inconclusive", "blocked", "rejected"
    ]
    assert [row["grid_met"] for row in rows] == [4, 4, 4, 8, 0, 4, 4, 0]
    report = {"evidence": "scripted test driver only", "grid": _GRID, "programs": _CANDIDATES, "results": rows}
    (output / "comparison.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    with (output / "comparison.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(*row.values(), sep="\t")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    compare(args.trials, args.output)
