"""Paired RoboDojo checks for one pickup segment, with the real simulator and deterministic tool choices.

Run from the repository root on a configured GPU host. Use a fresh output folder for every launch.
The known layout provides targets. Only the external evaluator reads saved object states.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time
from pathlib import Path
from typing import Any

from robot import Launch, RobotClient, SimulationProcess, record_launch
from robot.base.protocol.frames import pose_to_body
from robot.robodojo.driver import MANIFEST_PATH, ROBODOJO_ROOT

from emerge.application import Application
from emerge.graph.builder import GraphBuilder
from emerge.nodes.coding.program import Program, Request, Trial, change_grip_check, compile_steps, replay
from tests.check_coding import scripted_server

_TARGETS = [("right", "block_0"), ("right", "block_2"), ("left", "block_2")]
_BROAD = """grip(1, 0.9, 1)
move("pre", 1.5, 8)
move("close", 0.8, 6)
grip(0, 0, 1)
move("lift", 1.5, 8)
stay(3)"""
_CLOSE = 4
_MIN_LIFT = 0.04


def fixture(layout: int, mode: str) -> tuple[Request, list[float]]:
    """Reproduce a known target in the arm's frame. The high control closes 6.5 cm above the nominal point."""
    body, label = _TARGETS[layout]
    path = ROBODOJO_ROOT / f"Assets/Eval_Layout/RoboDojo/arx_x5/0/stack_blocks_{layout}.json"
    blocks = json.loads(path.read_bytes())["Rigid"]["block"]
    center = next(b["default_pos"] for b in blocks if b["label"] == label)
    base = json.loads(MANIFEST_PATH.read_bytes())["bodies"][body]["base_pose"]
    x, y, z = pose_to_body(base, [*center, 1, 0, 0, 0])[:3]
    z += 0.003 + (0.065 if mode == "above" else 0)
    q = math.sqrt(0.5)
    poses = {key: (x, y, z + dz, q, 0., q, 0.) for key, dz in [("pre", .08), ("close", 0.), ("lift", .07)]}
    return Request(name="pickup", body=body, arm=body + "_arm", goal="Test one contact segment", poses=poses), center


class Pickup:
    """Replay a fixed operator/author dialogue. Do not feed ground truth back to either node."""

    def __init__(self, request: Request, mode: str, guard: str) -> None:
        self.request = request
        self.expected = "stop" if mode == "above" else "continue"
        self.guard = guard
        self.source = _BROAD if guard == "broad" else change_grip_check(_BROAD, request, _CLOSE, 0.21, 0.90)
        self.stage = 0
        self.authored = 0
        self.calls: list[str] = []
        self.error = ""
        self.session: Path
        self.initial: dict[str, Any] = {}

    def reply(self, tools: set[str], messages: str) -> tuple[str, dict[str, Any]]:
        if len(self.calls) > 30:
            raise RuntimeError("no delivery")
        if "dry_run" in tools:
            assert not {"hold", "send_action", "run_program"}.intersection(tools)
            answers = [
                ("dry_run", {"source": self.source}),
                ("deliver_program", {"summary": "Plan only. Inspect live readings."}),
                ("revise_grip", {"after": _CLOSE, "low": .21, "high": .90}),
                ("deliver_program", {"summary": "The check changed. A new attempt still needs a new observation."}),
                ("", {}),
            ]
            name, args = answers[self.authored]
            self.authored += 1
        else:
            name, args = self.operate(messages)
        self.calls.append(name)
        return name, args

    def operate(self, messages: str) -> tuple[str, dict[str, Any]]:
        """One settling action gives the evaluator the initial scene. Both guards start on fresh layouts."""
        request = self.request
        step = self.stage
        self.stage += 1
        if step == 0:
            return "hold", {"body": request.body, "arm": request.arm}
        if step == 1:
            return "send_action", {"body": request.body,
                                   "actions": {request.arm: {"action_type": "stay", "parameters": {"steps": 2}}}}
        if step == 2:
            self.initial = scene(self.session)
            # Preserve the original object poses before the next action replaces robot/scene.
            (self.session / "initial_scene.json").write_bytes((self.session / "robot/scene").read_bytes())
            return "send_to_node", {"node": "author", "request": request.model_dump(mode="json")}
        program = {"author": "author", "name": request.name, "version": 1}
        if step in (3, 5):
            version = 1 if step == 3 else 2
            received = re.search(rf"Program pickup v{version}, tick (\d+), digest ([0-9a-f]{{12}})", messages)
            if not received and "No delivery" not in messages:
                self.stage -= 1
                return "wait_for_message", {"seconds": 15}
            if step == 3:
                if not received:
                    raise RuntimeError("initial delivery rejected")
                return "run_program", {**program, "digest": received[2]}
        if step == 4:
            path, = self.session.glob("runs/*/nodes/operator/*/trials/*/trial.json")
            trial = Trial.model_validate_json(path.read_bytes())
            if self.guard == "broad" and len(trial.samples) >= _CLOSE and trial.samples[_CLOSE-1].status == "completed":
                return "request_revision", {**program, "after": _CLOSE, "expected": self.expected,
                                            "feedback": "Review the closing check only. Do not repeat the motion."}
        if step in (4, 5):
            self.stage = 6
            return "finish", {"outcome": "success", "reason": "Protocol recorded. Pickup scored separately."}
        return "", {}


def scene(session: Path) -> dict[str, Any]:
    """Read the driver's saved scene after its writer has caught up with the published snapshot."""
    folder = session / "robot"
    status = json.loads((folder / "status.json").read_bytes())
    path = folder / "scene"
    for _ in range(100):
        if path.is_file():
            value = json.loads(path.read_bytes())
            if value["state"]["steps"] == status["steps"]:
                return {"status": status, "state": value["state"]}
        time.sleep(.05)
    raise RuntimeError("saved scene and last snapshot differ")


def evaluate(script: Pickup, center: list[float], run_id: str) -> dict[str, Any]:
    """Use a stable object id and an independent height measurement, even if the arm stopped early."""
    session = script.session
    initial = script.initial
    final = scene(session)
    assert json.loads((session / "initial_scene.json").read_bytes())["state"] == initial["state"]
    candidates = {key: math.dist(obj["pose"][:3], center) for key, obj in initial["state"]["objects"].items()
                  if "pose" in obj}
    target = min(candidates, key=candidates.get)
    if candidates[target] > .015:
        raise RuntimeError(f"object does not match the known layout: {candidates}")
    start = initial["state"]["objects"][target]["pose"]
    end = final["state"]["objects"][target]["pose"]
    rise = end[2] - start[2]
    programs = sorted((Program.model_validate_json(p.read_bytes()) for p in session.rglob("program.json")),
                      key=lambda program: program.version)
    program = programs[0]
    assert program.source == script.source and program.before.tick == initial["status"]["tick"]
    path, = session.glob(f"**/trials/{program.key}/trial.json")
    trial = Trial.model_validate_json(path.read_bytes())
    body = program.request.body
    history = [json.loads(row) for row in (session / f"robot/{body}/history.jsonl").read_text().splitlines()]
    ids = [s.action_id for s in trial.samples]
    assert trial.digest == program.digest
    assert len(set(ids)) == len(ids) and ids == [row["id"] for row in history[1:]]
    assert history[0]["action_type"] == "stay" and history[0]["parameters"] == {"steps": 2}
    kinds = set(RobotClient(session, body).read_body()["actions"])
    decision = replay(compile_steps(program.source, program.request, kinds), trial.samples)
    assert decision.matched == len(ids) and trial.samples[-1].after.tick == final["status"]["tick"]
    assert all(a["status"] == b.status for a, b in zip(history[1:], trial.samples))
    trace = session / "runs" / run_id / "trace.jsonl"
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    tools = [event["payload"] for event in events if event["type"] == "tool.finished"]
    dry = [json.loads(call["content"]) for call in tools
           if call["tool"] in ("dry_run", "revise_grip") and not call["is_error"]]
    assert dry and all(call["sent"] == 0 for call in dry)
    found = len(trial.samples) >= _CLOSE and trial.samples[_CLOSE-1].status == "completed"
    grip = trial.samples[_CLOSE-1].after.gripper if found else None
    return {"simulation": "RoboDojo", "sdk": "loopback scripted choices", "run_id": run_id, "session": session.name,
            "guard": script.guard, "body": body, "initial": initial["status"], "final": final["status"],
            "object": target, "layout_center_m": center, "initial_pose": start, "final_pose": end,
            "rise_m": rise, "threshold_m": _MIN_LIFT, "lifted": rise >= _MIN_LIFT,
            "decision": decision.model_dump(), "close_reading": grip, "lift_requested": len(ids) > _CLOSE,
            "actions": len(ids), "history_matches": True, "before_tick": program.before.tick,
            "ticks": [s.after.tick for s in trial.samples], "tools": script.calls, "dry_runs": len(dry),
            "tool_errors": [call["tool"] for call in tools if call["is_error"]],
            "checks": dry[-1]["previous_trials"], "deliveries": [p.digest for p in programs]}


async def launch(folder: Path, layout: int, mode: str, guard: str, joint_limit: float | None) -> None:
    request, center = fixture(layout, mode)
    script = Pickup(request, mode, guard)
    server = scripted_server(folder, script)
    app = None
    simulation = None
    started = time.monotonic()
    try:
        app = await Application.create(workspace=folder, new_session=True, check_model=False)
        assert app.session_dir and app.runtime
        script.session = app.session_dir
        config = {"task": "stack_blocks", "layout_id": layout, "layout_seed": 0, "env_cfg": "arx_x5"}
        if joint_limit is not None:
            config["max_joint_delta_per_tick"] = joint_limit
        setup = Launch("robodojo", config)
        record_launch(script.session, setup)
        print("launch", config, mode, guard, script.session, flush=True)
        simulation = SimulationProcess(script.session, setup)
        async with asyncio.timeout(1200):
            while simulation.status.phase != "running":
                if simulation.status.phase == "exited":
                    raise RuntimeError(f"simulation stopped on startup: {simulation.status.exit_code}")
                await asyncio.sleep(1)
        warmup = time.monotonic() - started
        print("ready", round(warmup, 2), flush=True)
        graph = (GraphBuilder(app.registry).add_node("operator", "robot_agent",
                 params={"body": request.body, "task": "Record one pickup decision for evaluation."})
                 .add_node("author", "coding").connect_nodes("operator", "author").build())
        run = await app.runtime.start_run(graph)
        async with asyncio.timeout(900):
            while True:
                state = await app.runtime.status(run.run_id)
                if script.error or any(s.state in ("failed", "stopped") for s in state.nodes):
                    raise RuntimeError((script.error, [s.model_dump() for s in state.nodes]))
                if all(s.state == "finished" for s in state.nodes):
                    break
                if simulation.status.phase == "exited":
                    raise RuntimeError("simulation stopped during the segment")
                await asyncio.sleep(.25)
        await app.runtime.end_run(run.run_id)
        result = evaluate(script, center, run.run_id)
        result.update(config=config, mode=mode, ready_s=round(warmup, 2), elapsed_s=round(time.monotonic()-started, 2))
        (folder / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print("measured", json.dumps(result), flush=True)
    finally:
        try:
            if app:
                await app.aclose()
        finally:
            if simulation:
                simulation.stop()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--layout", choices=range(3), type=int, required=True)
    parser.add_argument("--mode", choices=["center", "above"], required=True)
    parser.add_argument("--guard", choices=["broad", "guarded"], required=True)
    parser.add_argument("--joint-limit", type=float, help="optional per-launch driver limit in radians per tick")
    args = parser.parse_args()
    asyncio.run(launch(args.output.resolve(), args.layout, args.mode, args.guard, args.joint_limit))
