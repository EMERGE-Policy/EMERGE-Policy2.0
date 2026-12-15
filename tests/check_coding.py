"""Run actual EMERGE workers against a loopback-only scripted model and a test driver.

From the repository root: python -m tests.check_coding NEW_OUTPUT_DIRECTORY.
No API key, paid model, Isaac Sim, training data or hardware is used."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from robot import RobotClient
from robot.base.protocol.manifest import Manifest
from robot.base.simulation.driver import ActionSpec, RobotDriver
from robot.base.simulation.loop import run_simulation

from emerge.application import Application
from emerge.config import init_workspace
from emerge.graph.builder import GraphBuilder
from emerge.nodes.coding.program import Program, Trial
from tests.test_program import REQUEST, V1


class TestDriver(RobotDriver):
    """Supply controlled endpoint readings. A test pattern is not a rendering."""

    def __init__(self, opening: float) -> None:
        self.stop = threading.Event()
        self.steps = 0
        self.opening = opening
        self.gripper_reading = 1.0
        self.pose = [0.2, 0.0, 0.2, 1.0, 0.0, 0.0, 0.0]
        self.actions_seen: list[str] = []

    def arms(self) -> dict[str, str]:
        return {"left_arm": "test arm"}

    def cameras(self) -> dict[str, str]:
        return {"cam_head": "test pattern"}

    def actions(self) -> dict[str, ActionSpec]:
        return {"set_gripper": ActionSpec("test gripper"), "move_ee": ActionSpec("test pose", poses=("pose",)),
                "stay": ActionSpec("test pause")}

    def manifest(self) -> Manifest:
        return Manifest.from_json({"bodies": {"left": {"arms": ["left_arm"], "cameras": ["cam_head"]}}})

    def tick_seconds(self) -> float:
        return 0.04

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return self.pose.copy()

    def get_gripper(self, arm: str) -> float:
        return self.gripper_reading

    def get_images(self) -> dict[str, np.ndarray]:
        bars = np.arange(192, dtype=np.uint8)[None, :, None]
        return {"cam_head": np.broadcast_to(bars, (120, 192, 3)).copy()}

    def get_depths(self) -> dict[str, np.ndarray]:
        return {"cam_head": np.ones((120, 192), dtype=np.float32)}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.array([[60, 0, 96], [0, 60, 60], [0, 0, 1]], dtype=float)

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return np.eye(4)

    def get_score(self) -> float:
        return 0.0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return self.steps

    def get_step_limit(self) -> int:
        return 50

    def get_end_reason(self) -> None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        self.steps += 1
        action = actions["left_arm"]
        self.actions_seen.append(action["action_type"])
        if action["action_type"] == "set_gripper":
            self.gripper_reading = self.opening
        if action["action_type"] == "move_ee":
            self.pose = action["parameters"]["pose"]
        return {"left_arm": "completed on the test driver"}

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def is_finished(self) -> bool:
        return self.stop.is_set()

    def save_scene(self, path: Path) -> None:
        raise AssertionError("saving scenes is disabled in this test")

    def load_scene(self, path: Path) -> None:
        raise AssertionError("this test needs a new directory")


class Responder(Protocol):
    """The scripted exchange over the SDK's local HTTP endpoint."""

    error: str

    def reply(self, tools: set[str], messages: str) -> tuple[str, dict[str, Any]]: ...


class Chat(BaseHTTPRequestHandler):
    """Stream a fixed script to the two actual SDKs. No request leaves this machine."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        script = self.server.script
        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tools = {t["function"]["name"] for t in request["tools"]}
            messages = json.dumps(request["messages"], ensure_ascii=False)
            name, args = script.reply(tools, messages)
            delta: dict[str, Any] = {"role": "assistant"}
            if name:
                assert name in tools, (name, tools)
                delta["tool_calls"] = [{"id": f"call_{len(script.calls)}", "index": 0, "type": "function",
                                        "function": {"name": name, "arguments": json.dumps(args)}}]
            else:
                delta["content"] = "Scripted test complete."
            chunk = {"object": "chat.completion.chunk", "id": "test", "model": "script", "created": 0,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if name else "stop"}]}
            body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as error:  # surface server failures to the test runner without recording requests
            script.error = repr(error)
            self.send_error(400)


class Script:
    """Choose the next test call by the tool list and the deliveries actually visible to the model."""

    def __init__(self, opening: float) -> None:
        self.opening = opening
        self.calls = []
        self.authored = 0
        self.acted = 0
        self.error = ""
        self.seen = []

    def reply(self, tools: set[str], messages: str) -> tuple[str, dict[str, Any]]:
        args = {"author": "author", "name": "pickup"}
        if "dry_run" in tools:
            assert not {"hold", "send_action", "release", "run_program"}.intersection(tools)
            wrong = V1 if self.opening < 0.21 else 'grip(0,0.8,1)\nmove("lift",1,5)'
            issue = [("dry_run", {"source": "stay(100)"}), ("deliver_program", {"summary": "invalid"}),
                     ("dry_run", {"source": V1}), ("deliver_program", {"summary": "broad guard, no prediction"}),
                     ("dry_run", {"source": wrong}), ("deliver_program", {"summary": "missed check"}),
                     ("revise_grip", {"after": 1, "low": 0.21, "high": 0.9}),
                     ("deliver_program", {"summary": "inspect the new observation"})]
            name, params = issue[self.authored]
            self.authored += 1
            role = "author"
        else:
            role = "operator"
            versions = re.findall(r"Program pickup v(\d+), tick (\d+), digest ([0-9a-f]{12})", messages)
            if self.acted == 0:
                name, params = "hold", {"body": "left", "arm": "left_arm"}
            elif self.acted == 1:
                name, params = "send_to_node", {"node": "author", "request": REQUEST.model_dump(mode="json")}
            elif self.acted in (2, 4):
                target = 1 if self.acted == 2 else 2
                matched = [digest for version, tick, digest in versions if int(version) == target]
                if not matched:
                    assert "no observed trial to review" not in messages and len(self.calls) < 24, "missing delivery"
                    self.calls.append([role, "wait_for_message"])
                    return "wait_for_message", {"seconds": 15}
                self.seen.append(target)
                name, params = "run_program", {**args, "version": target, "digest": matched[-1]}
            elif self.acted == 3:
                name, params = "request_revision", {**args, "version": 1, "after": 1,
                    "expected": "stop" if self.opening < 0.21 else "continue", "feedback": "Check after closing"}
            elif self.acted in (5, 6, 7):
                target = 1 if self.acted == 6 else 2
                digest = next(d for v, tick, d in versions if int(v) == target)
                name, params = "run_program", {**args, "version": target,
                                               "digest": digest if self.acted != 7 else "wrong"}
            elif self.acted == 8:
                name, params = "finish", {"outcome": "success", "reason": "protocol test only"}
            else:
                name, params = "", {}
            self.acted += 1
        self.calls.append([role, name])
        return name, params


def scripted_server(folder: Path, script: Responder) -> ThreadingHTTPServer:
    """Create an isolated workspace and point only its SDK at the loopback fixture."""
    if not init_workspace(folder):
        raise FileExistsError(folder)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Chat)
    server.script = script
    path = folder / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["providers"]["openai"].update(api_key="script-only", base_url=f"http://127.0.0.1:{server.server_port}/v1")
    config["model"].update(name="local-script", api_mode="chat_completions")
    config["model"]["options"].update(reasoning_effort="", max_output_tokens=2048)
    config["agent"]["max_retries"] = 0
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


async def exercise(folder: Path, opening: float) -> dict[str, Any]:
    script = Script(opening)
    server = scripted_server(folder, script)
    driver = TestDriver(opening)
    app = None
    simulation = None
    try:
        app = await Application.create(workspace=folder, new_session=True, check_model=False)
        session = app.session_dir
        assert session is not None and app.runtime is not None
        simulation = asyncio.create_task(asyncio.to_thread(run_simulation, driver, session, save_scene=False))
        while not (session / "robot/left/state.json").exists():
            if simulation.done():
                simulation.result()
                raise RuntimeError("test driver stopped before initial state")
            await asyncio.sleep(0.05)
        graph = (GraphBuilder(app.registry).add_node("operator", "robot_agent",
                 params={"body": "left", "task": "scripted protocol test only"})
                 .add_node("author", "coding").connect_nodes("operator", "author").build())
        run = await app.runtime.start_run(graph)
        counter = 0
        while True:
            status = await app.runtime.status(run.run_id)
            states = {s.node_id: s.state for s in status.nodes}
            if script.error or any(s in ("failed", "stopped") for s in states.values()):
                raise RuntimeError((script.error, [s.model_dump() for s in status.nodes]))
            if all(s == "finished" for s in states.values()):
                break
            if counter % 40 == 0:
                print("workers", states, "tool calls", len(script.calls), flush=True)
            if counter > 500:
                raise TimeoutError(states)
            counter += 1
            await asyncio.sleep(0.25)
        await app.runtime.end_run(run.run_id)
        actions = driver.actions_seen
        history = [json.loads(x) for x in (session / "robot/left/history.jsonl").read_text().splitlines()]
        report = {"provider": "loopback scripted chat completions", "physics": "TestDriver", "reading": opening,
                  "session": session.name, "run": run.run_id, "calls": script.calls, "versions": script.seen,
                  "nodes": [s.model_dump() for s in status.nodes], "actions": actions,
                  "unique_actions": len({row["id"] for row in history})}
        assert not RobotClient(session, "left", run=run.run_id, node="operator").held_without_action()
        assert actions == ["set_gripper", "move_ee", "set_gripper"] + (["move_ee"] if opening > 0.21 else [])
        assert script.seen == [1, 2] and len(actions) == len(history) == report["unique_actions"]
        assert {s.outcome for s in status.nodes} == {"done", "success"}
    finally:
        try:
            if app:
                await app.aclose()
        finally:
            driver.stop.set()
            if simulation:
                await simulation
            server.shutdown()
            server.server_close()

    trace = session / "runs" / run.run_id / "trace.jsonl"
    events = [json.loads(row) for row in trace.read_text(encoding="utf-8").splitlines()]
    tools = [event["payload"] for event in events if event["type"] == "tool.finished"]
    errors = [call["content"] for call in tools if call["is_error"]]
    assert any("dry-run a valid draft first" in message for message in errors)
    assert any("stale version" in message for message in errors)
    assert any("snapshot changed" in message or "already attempted" in message for message in errors)
    assert any("digest does not match" in message for message in errors)
    dry = [json.loads(c["content"]) for c in tools if c["tool"] in ("dry_run", "revise_grip") and not c["is_error"]]
    assert len(dry) == 3 and all(row["sent"] == 0 for row in dry)
    assert "blocked" in dry[1] and "blocked" not in dry[2]
    assert dry[2]["source"].startswith("grip(0.0, 0.21, 0.9)")
    versions = sorted((Program.model_validate_json(p.read_bytes()) for p in session.rglob("program.json")),
                      key=lambda program: program.version)
    assert [p.version for p in versions] == [1, 2]
    assert versions[1].reviews[0].expectation == "met"
    ids = []
    for program in versions:
        path, = session.glob(f"**/trials/{program.key}/trial.json")
        trial = Trial.model_validate_json(path.read_bytes())
        assert program.digest == trial.digest
        ids += [sample.action_id for sample in trial.samples]
    assert ids == [entry["id"] for entry in history]
    report["versions_checked"] = [p.version for p in versions]
    report["expected_refusals"] = len(errors)
    report["review"] = versions[1].reviews[0].model_dump()
    print("PASS", folder.name, report["unique_actions"], "unique actions, review", report["review"])
    return report


async def main(root: Path) -> None:
    # The file loop must not try to install a signal handler on its worker thread.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    root.mkdir(parents=True, exist_ok=False)
    reports = []
    for name, opening in (("empty", 0.185), ("nominal", 0.42)):
        reports.append(await exercise(root / name, opening))
        (root / "result.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    asyncio.run(main(parser.parse_args().output.resolve()))
