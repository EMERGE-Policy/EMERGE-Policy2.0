"""The review of one action, made from the snapshots the tabletop simulation publishes, as the node makes it.

Each test drives the arm through the robot layer's own loop (`run_simulation`), then reviews its last action from
the snapshot before it and the one it ended with, and checks what the review says against what the simulation did.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest
from conftest import ARM, BODY, Simulation
from PIL import Image
from robot import RobotClient
from robot.base.protocol.actions import Action
from robot.base.protocol.frames import matrix_pose
from tabletop import DOWN, MET

from emerge.agent.state import TurnContext
from emerge.nodes.action_review.review import review
from emerge.nodes.gripper import Gripper
from emerge.tools_library.images import Annotation, Panel, compose, image_process


def down_at(x: float, y: float, z: float) -> list[float]:
    """The end effector's pose pointing straight down at [x, y, z]."""
    pose = np.eye(4)
    pose[:3, :3] = DOWN
    pose[:3, 3] = [x, y, z]
    return matrix_pose(pose)


def reviewed(simulation: Simulation, action: dict) -> tuple[str, Image.Image | None]:
    before, after = simulation.ticks()
    return review(simulation.session_dir, BODY, {ARM: action}, before, after)


def numbers(pattern: str, text: str) -> list[float]:
    found = re.search(pattern, text)
    assert found is not None, f"{pattern!r} not in:\n{text}"
    return [float(group) for group in found.groups()]


def test_action_names_its_sender(simulation: Simulation) -> None:
    action = simulation.act("stay", node="operator")
    assert action["node"] == "operator"
    assert action["run"] == "run-1"


def test_an_action_recorded_without_its_sender_still_reads() -> None:
    # action.json files written before actions named their sender: the simulation reads them at start.
    action = Action.from_json({"id": "a1", "run": "run-0", "action_type": "stay", "status": "completed"})
    assert action.node is None
    assert "node" not in action.to_json()


def test_move_is_told_in_the_grippers_own_directions(simulation: Simulation) -> None:
    # Straight down 22 cm, pointing down: all of it forward, where the fingers point.
    action = simulation.act("move_ee", pose=down_at(0.45, 0.0, 0.03))
    text, image = reviewed(simulation, action)
    moved = numbers(r"moved ([\d.]+) cm: ([-\d.]+) forward, ([-\d.]+) left, ([-\d.]+) up", text)
    assert moved == [22.0, 22.0, 0.0, 0.0]
    assert numbers(r"stopped ([\d.]+) cm and (\d+)° from the pose it was sent to", text) == [0.0, 0.0]
    # Nothing but the gripper moved, and the wrist camera, which moved with it, is not compared.
    assert "nowhere larger than a speck" in text
    assert "cam_wrist" not in text
    assert image is not None


def test_sideways_move_is_left_and_up(simulation: Simulation) -> None:
    # From [0.45, 0, 0.25] pointing down, +y of the body is the gripper's left and +x its up (its z).
    action = simulation.act("move_ee", pose=down_at(0.50, 0.05, 0.25))
    text, _ = reviewed(simulation, action)
    assert numbers(r"([-\d.]+) forward, ([-\d.]+) left, ([-\d.]+) up", text) == [0.0, 5.0, 5.0]


def test_closing_on_the_block_stops_on_something(simulation: Simulation) -> None:
    simulation.act("move_ee", pose=down_at(0.45, 0.0, 0.03))
    action = simulation.act("set_gripper", gripper=0.0)
    text, _ = reviewed(simulation, action)
    assert "(it was sent to 0.00)" in text
    assert "stopped short of where they were sent, on something about 4.0 cm across" in text


def test_closing_on_nothing_meets(simulation: Simulation) -> None:
    action = simulation.act("set_gripper", gripper=0.0)
    text, _ = reviewed(simulation, action)
    assert numbers(r"read ([\d.]+) before and ([\d.]+) after", text) == [1.0, round(MET, 2)]
    assert "they closed until they met, on nothing between them" in text


def test_lifting_shows_where_the_block_left_and_came(simulation: Simulation) -> None:
    simulation.act("move_ee", pose=down_at(0.45, 0.0, 0.03))
    simulation.act("set_gripper", gripper=0.0)
    action = simulation.act("move_ee", pose=down_at(0.45, 0.0, 0.15))
    text, image = reviewed(simulation, action)
    head = next(line for line in text.splitlines() if line.startswith("cam_head"))
    left = numbers(r"something left about \d+ cm² around \[([-\d.]+), ([-\d.]+), ([-\d.]+)\]", head)
    came = numbers(r"something came over about \d+ cm² around \[([-\d.]+), ([-\d.]+), ([-\d.]+)\]", head)
    # The block's old place on the table, and the block up in the gripper, 12 cm higher.
    assert left[2] < 0.06 and came[2] > 0.12
    assert numbers(r"its middle ([\d.]+) cm from the end effector after", head)[0] < 4
    assert 10 < numbers(r"the one that came ([-\d.]+) cm higher", head)[0] < 15
    assert image is not None and image.width > image.height


def test_pushing_the_block_shows_it_moved(simulation: Simulation) -> None:
    simulation.act("set_gripper", gripper=0.0)
    simulation.act("move_ee", pose=down_at(0.33, 0.0, 0.25))
    simulation.act("move_ee", pose=down_at(0.33, 0.0, 0.03))
    action = simulation.act("move_ee", pose=down_at(0.45, 0.0, 0.03))
    assert simulation.driver.block[0] > 0.47
    text, _ = reviewed(simulation, action)
    head = next(line for line in text.splitlines() if line.startswith("cam_head"))
    assert "something left" in head and "something came" in head
    # The middle of what came lies past the middle of what left, along the push (+x).
    left = numbers(r"left about \d+ cm² around \[([-\d.]+),", head)[0]
    came = numbers(r"came over about \d+ cm² around \[([-\d.]+),", head)[0]
    assert came > left


def test_finger_gap_follows_the_reading(simulation: Simulation) -> None:
    parts = RobotClient(simulation.session_dir, BODY).read_body()["grippers"][ARM]
    assert Gripper(parts, MET).width == pytest.approx(0.0, abs=1e-6)
    assert Gripper(parts, 1.0).width == pytest.approx(0.088, abs=1e-6)


def test_image_process_saves_what_compose_makes(simulation: Simulation) -> None:
    class Deps:
        session_dir = simulation.session_dir
        run_id = "run-1"
        node_id = "tester"

    image = RobotClient(simulation.session_dir, BODY).read_observation()["cameras"]["cam_head"]["image"]
    panels = [Panel(image=image, crop=[40, 40, 200, 160], scale=2.0, label="head",
                    annotations=[Annotation(kind="arrow", points=[[50, 50], [150, 120]], text="way")])]
    made = image_process.fn(TurnContext.create(simulation.session_dir, deps=Deps(), run_id="run-1"), panels)
    saved = Image.open(simulation.session_dir / made.images[0])
    composed, report = compose(simulation.session_dir, panels)
    assert np.array_equal(np.asarray(saved), np.asarray(composed))
    # Filed under the tick of its source, as before.
    assert Path(made.images[0]).parent.name == Path(image).parent.name
    assert report[0]["size"] == [320, 240]
