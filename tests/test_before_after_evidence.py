"""Counterexamples at the boundary of action reports and camera measurements."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from test_before_after import _IDENTITY, _K, _compare, _extrinsics, _Tick

from emerge.nodes.before_after.compare import _draw, _View, assess_grasp


@pytest.mark.parametrize(("kind", "parameters", "reading"), [
    ("set_gripper", {"gripper": 0}, 1.), ("set_gripper", {"gripper": 1}, .55),
    ("ego_move_up", {"cm": "10"}, .55), ("move_ee", {"pose": None}, .55),
])
def test_rejected_commands_leave_no_target(
    tmp_path: Path, kind: str, parameters: dict[str, object], reading: float,
) -> None:
    tick = _Tick(gripper=reading)
    failed = _compare(tmp_path, tick, tick, kind, params=parameters, status="failed").arms[0]
    assert failed.grasp_indication == "unknown" and failed.target_reached is False
    assert failed.target_pose is None and failed.ee_displacement_cm == 0
    valid = _compare(tmp_path, tick, replace(tick, gripper=1.), "set_gripper", params={"gripper": 1.})
    assert valid.arms[0].grasp_indication == "opened"


def test_empty_floor_and_contact_are_different(tmp_path: Path) -> None:
    empty = _compare(tmp_path, _Tick(), _Tick(gripper=.19), "set_gripper", params={"gripper": 0}).arms[0]
    assert empty.target_reached is True and empty.grasp_indication == "empty"
    contact = _compare(tmp_path, _Tick(), _Tick(gripper=.55), "set_gripper", params={"gripper": 0}).arms[0]
    assert contact.target_reached is None and contact.grasp_indication == "contact"


def test_home_equivalent_angles_and_opening(tmp_path: Path) -> None:
    before = _Tick(joints=(2 * np.pi - 0.1, 0.))
    end = _Tick(joints=(2 * np.pi, 0.))
    assert _compare(tmp_path, before, end, "go_home").arms[0].target_reached is True
    assert _compare(tmp_path, before, replace(end, gripper=.55), "go_home").arms[0].target_reached is False


def test_semi_open_without_a_following_surface(tmp_path: Path) -> None:
    a = _Tick(gripper=.55, cubes=((0., 0., .02),))
    b = replace(a, pose=(.1, 0., .1, *_IDENTITY))
    comp = _compare(tmp_path, a, b, "move_ee", params={"pose": b.pose})
    assert comp.arms[0].grasp_indication == "unknown" and comp.arms[0].target_reached is True
    assert assess_grasp(comp.arms[0], comp.object_change, "contact").grasp_indication == "unknown"


def test_slip_jam_loss_of_history_and_open(tmp_path: Path) -> None:
    a = _Tick(gripper=.55, cubes=((0., 0., .12),), pose=(0., 0., .12, *_IDENTITY))
    b = _Tick(gripper=.19, cubes=((.06, 0., .02),), pose=(.08, 0., .12, *_IDENTITY))
    comp = _compare(tmp_path, a, b, "move_ee", params={"pose": b.pose})
    arm, change = comp.arms[0], comp.object_change
    assert arm.grasp_indication == "unknown"
    assert assess_grasp(arm, change, "holding").grasp_indication == "possible_drop"
    jammed = replace(arm, gripper_after=.55, gripper_delta=0.)
    assert assess_grasp(jammed, change, "holding").grasp_indication == "possible_drop"
    released = _compare(tmp_path, a, replace(b, gripper=1.), "set_gripper", params={"gripper": 1.}).arms[0]
    assert assess_grasp(released, change, "holding").grasp_indication == "opened"


def test_rotation_compensates_for_lever_arm(tmp_path: Path) -> None:
    a = _Tick(gripper=.55)
    q = np.sqrt(.5)
    b = replace(a, pose=(0., 0., .1, q, 0., 0., q))
    comp = _compare(tmp_path, a, b)
    change = replace(comp.object_change, displacement_cm=np.sqrt(50), delta_body_cm=(-5., 5., 0.),
                     origin_body_cm=(5., 0., 10.))
    result = assess_grasp(comp.arms[0], change, "holding", poses=(a.pose, b.pose))
    assert result.grasp_indication == "holding" and result.follow_error_cm == pytest.approx(0.)
    distant = replace(change, origin_body_cm=(50., 0., 10.))
    assert assess_grasp(comp.arms[0], distant, "holding", poses=(a.pose, b.pose)).grasp_indication == "unknown"


def test_two_labels_at_bottom(tmp_path: Path) -> None:
    comp = _compare(tmp_path, _Tick(), _Tick())
    view = _View(np.zeros((160, 240, 3), np.uint8), None, _K, _extrinsics((0., 0., 1.)))
    arms = (comp.arms[0], replace(comp.arms[0], arm="right_arm"))
    states = {arm.arm: {"ee_pose": [0., -.28, .1, *_IDENTITY]} for arm in arms}
    mask = np.zeros((160, 240), bool)
    image = _draw(view, view, (0, 1), arms, (states, states), comp.object_change, mask, mask, None, ["two arms"])
    assert image.width >= 480 and image.height > 160
