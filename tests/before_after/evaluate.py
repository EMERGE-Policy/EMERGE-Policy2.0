"""Replay a physics run without MuJoCo. Write timing, noise sensitivity and grasp proxies to JSON.

Run python -m tests.before_after.evaluate PHYSICS_DIRECTORY OUTPUT_DIRECTORY. The main timing includes
snapshot reads, mesh masking, image comparisons, drawing and PNG/JSON output. It excludes polling and IPC.
"""

from __future__ import annotations

import argparse
import json
import platform
import time
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np

from emerge.nodes.before_after.node import compare, pending
from emerge.nodes.before_after.vision import View, track, view
from robot import RobotClient


def _noisy(frame: View, sigma: float, rng: np.random.Generator, eye: np.ndarray) -> View:
    """Perturb optical depth along each fixed camera ray. Preserve the mask and measured RGB."""
    assert frame.xyz is not None
    dz = rng.normal(0, sigma / 1000, frame.xyz.shape[:2])
    delta = frame.xyz - eye
    scale = np.divide(dz, abs(delta[..., 2]), out=np.zeros_like(dz), where=frame.valid)
    return replace(frame, xyz=frame.xyz + delta * scale[..., None])


def evaluate(root: Path, out: Path) -> None:
    """Use block coordinates for evaluation only. Abstentions remain in the denominator of coverage."""
    cv2.ocl.setUseOpenCL(False)
    cv2.setNumThreads(1)
    out.mkdir(parents=True)
    rows = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    timings, cases, noise = [], [], []
    for row in rows:
        client = RobotClient(root / row["case"], "left")
        _, steps = pending(client, -1, "run")
        close, lift = steps
        for step in steps:
            start = time.perf_counter()
            result = compare(client, step, out / row["case"] / str(step.after), empty_limit=0.02)
            timings.append((time.perf_counter() - start) * 1000)
            if step == close:
                contact = result.motion.close == "contact_possible"
            else:
                assert result.surface.state == row["surface"]
                cases.append({"case": row["case"], "truth": row["truth_lift_cm"] > 3,
                              "contact": contact, "contact_and_motion": contact and result.surface.state == "co_moving"})
        if not row["case"].startswith("aligned"):
            continue
        frames, centres = [], []
        for tick in [lift.before, lift.after]:
            cam = client.read_observation(tick)["cameras"]["cam_head"]
            arms = client.read_state(tick)["arms"]
            frames.append(view(cam, arms, client.read_body()["grippers"], lift.arm))
            centres.append(np.array(arms[lift.arm]["ee_pose"][:3]))
        eye = np.array(cam["extrinsics"])[:3, 3]
        for sigma in (0, 1, 3, 5, 10):
            for repeat in range(10):
                rng = np.random.default_rng([int(row["mass_g"]), repeat, 1234])
                a, b = [_noisy(frame, sigma, rng, eye) for frame in frames]
                s, _ = track(a, b, *centres)
                error = None
                if s.delta_cm is not None:
                    error = float(np.linalg.norm(np.subtract(s.delta_cm, row["truth_delta_cm"])))
                noise.append({"case": row["case"], "sigma_mm": sigma, "repeat": repeat, "state": s.state,
                              "error_cm": error, "matches": s.matches, "inliers": s.inliers})

    latency = {"n": len(timings), "median_ms": float(np.median(timings)), "p95_ms": float(np.percentile(timings, 95))}
    stats = []
    for sigma in (0, 1, 3, 5, 10):
        subset = [s for s in noise if s["sigma_mm"] == sigma]
        errors = [10 * s["error_cm"] for s in subset if s["error_cm"] is not None]
        stats.append({"sigma_mm": sigma, "n": len(subset), "accepted": len(errors),
                      "co_moving": sum(s["state"] == "co_moving" for s in subset),
                      "median_error_mm": float(np.median(errors)) if errors else None})
    result = {"python": platform.python_version(), "numpy": np.__version__, "opencv": cv2.__version__,
              "opencl": cv2.ocl.useOpenCL(), "latency": latency, "noise": stats, "times_ms": timings,
              "trials": cases, "noise_trials": noise}
    (out / "evaluation.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(latency)
    for line in stats:
        print(line)
    for key in ("contact", "contact_and_motion"):
        print(key, {tag: sum(row[key] == prediction and row["truth"] == truth for row in cases)
                    for tag, prediction, truth in (("tp", True, True), ("fp", True, False),
                                                   ("tn", False, False), ("fn", False, True))})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("physics", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    evaluate(args.physics.resolve(), args.output.resolve())
