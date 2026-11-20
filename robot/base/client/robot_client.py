"""`RobotClient`: one body of the robot, as whoever uses it sees it, through the conversation's robot folder.

A client is made for one body and reads and writes that body's folder only: what the body is, its state and
observations (poses in its own frame), and its arms' actions. What it hands back is what was asked for, never
where it lies: an observation's images come as absolute paths of image files, which are never rewritten.
`body_names` says which bodies there are.

Reading needs nothing but the conversation and the body. Holding, releasing and sending act on the robot, so
they need to know who acts: `run` and `node`, written into the body's action.json as the holder of an arm and
the sender of an action. Every method is one read of the body's folder, or one change to its action.json under
its lock, and returns at once: nothing here waits for the simulation.

    robot = RobotClient(session_dir, "left")                                  # to read
    robot = RobotClient(ctx.session_dir, "left", run=ctx.run_id, node=ctx.node_id)     # to act as well

An environment's client subclasses it and adds helpers for its own actions (`RoboDojoClient.move_joints`).

The rules it keeps whenever it changes action.json:

    who     holding, releasing and sending need a run and a node                 RobotError
    own     an arm or an action type that is not the body's is refused           BodyViolation
    held    an arm another node of this run holds is not this node's to use      ArmHeld
    busy    an arm with an unfinished action of this run takes no new one        ArmBusy
    whole   a send to several arms adds all of its actions or none: a refusal
            raises inside `ActionFile.edit`, which then writes nothing

Within a conversation one run uses the robot at a time. What a run that has ended left behind (its holders,
its unfinished actions) does not stand in the way of the next one.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from robot.base.errors import ArmBusy, ArmHeld, BodyViolation, RobotError
from robot.base.protocol.actions import Action, ActionFile, Arm, Holder, new_id
from robot.base.protocol.fileio import read_json
from robot.base.protocol.paths import body_dir, body_path, observation_path, robot_dir, state_path

def body_names(session_dir: Path | str) -> list[str]:
    """The bodies of the conversation's robot, by name: those its simulation has described. Empty before it has."""
    folder = robot_dir(session_dir)
    if not folder.is_dir():
        return []
    return sorted(body.name for body in folder.iterdir() if body_path(body).is_file())


class RobotClient:
    """`body` of the robot of the conversation in `session_dir`, used by node `node` of run `run` when it acts."""

    def __init__(self, session_dir: Path | str, body: str, run: str | None = None, node: str | None = None) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.body = body
        self.run = run
        self.node = node
        self.folder = body_dir(robot_dir(self.session_dir), body)
        record = read_json(body_path(self.folder))
        if record is None:
            raise RobotError(f"no body {body!r}; the robot's bodies are {body_names(self.session_dir)}")
        # The arms and action types this client may use, as the simulation wrote them at start.
        self._arms: dict[str, str] = record["arms"]
        self._actions: dict[str, str] = record["actions"]

    # -- reading -----------------------------------------------------------------------

    def read_body(self) -> dict[str, Any]:
        """What the body is (body.json): {"base_pose", "arms", "cameras", "actions"}, every arm, camera and action
        type with the driver's words for it; nothing of the other bodies."""
        return read_json(body_path(self.folder))

    def read_state(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest state, or the one of `tick`: {"tick", "arms": {arm: {"joint_positions", "ee_pose",
        "gripper"}}}, poses in the body's frame. None when there is no such state.

        state.json is written last of its tick, so once it shows a tick, `read_observation(state["tick"])`
        is the observation taken with it.
        """
        return read_json(state_path(self.folder, tick))

    def read_observation(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest observation, or the one of `tick`: {"tick", "cameras": {camera: {"image", "intrinsics",
        "extrinsics"}}, "extra"}, every camera this body sees, its extrinsics camera-to-body and its image the
        absolute path of a JPEG file. None when there is no such observation."""
        observation = read_json(observation_path(self.folder, tick))
        if observation is not None:
            for camera in observation["cameras"].values():
                camera["image"] = str(self.session_dir / camera["image"])
        return observation

    def read_action(self, arm: str) -> dict[str, Any] | None:
        """The arm's current action, or the last one it did, with its status and result; None when it has had none.

        Only the current one: the actions before it are in the body's history.jsonl, for debugging, not for nodes.
        """
        self._own_arm(arm)
        action = ActionFile.read(self.folder).arm(arm).action
        return action.to_json() if action is not None else None

    # -- acting -------------------------------------------------------------------------

    def hold(self, arm: str) -> None:
        """Hold `arm`: until it is released, the simulation waits for this node whenever the arm has no action.

        Holding an arm this node already holds does nothing. Raises BodyViolation for an arm that is not the
        body's, and ArmHeld when another node of this run holds it; a holder from another run counts as nobody.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = Holder(self.run, self.node)

    def release(self, arm: str) -> None:
        """Let `arm` go once this node will send it nothing more; the simulation stops waiting for it.

        Releasing an arm nobody holds does nothing. Raises BodyViolation for an arm that is not the body's,
        and ArmHeld when another node of this run holds it.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = None

    def send_action(self, actions: Mapping[str, Mapping[str, Any]], step: int) -> dict[str, str]:
        """Send actions, {arm: {"action_type": ..., "parameters": {...}}}, decided on the snapshot of tick `step`;
        "parameters" may be left out.

        Actions sent together start with the same tick. Returns {arm: action id}. Nothing at all is sent
        when one of the arms or action types is not the body's (BodyViolation), when one of the arms is held
        by another node of this run (ArmHeld) or still has an action of this run that has not ended (ArmBusy).
        An unfinished action another run left is replaced.
        """
        self._acting()
        for arm, action in actions.items():
            self._own_arm(arm)
            self._own_action(action["action_type"])
        ids: dict[str, str] = {}
        with ActionFile.edit(self.folder) as action_file:
            for arm, action in actions.items():
                entry = action_file.arm(arm)
                self._refuse_if_held(arm, entry)
                self._refuse_if_busy(arm, entry)
                ids[arm] = new_id()
                entry.action = Action(
                    id=ids[arm], run=self.run, action_type=action["action_type"],
                    parameters=dict(action.get("parameters", {})), step=step,
                )
        return ids

    # -- the rules ---------------------------------------------------------------------

    def _acting(self) -> None:
        if self.run is None or self.node is None:
            raise RobotError(f"acting on body {self.body!r} needs to know who acts: make its client with a run and a node")

    def _own_arm(self, arm: str) -> None:
        if arm not in self._arms:
            raise BodyViolation(f"{arm!r} is not an arm of body {self.body!r}; its arms are {list(self._arms)}")

    def _own_action(self, action_type: str) -> None:
        if action_type not in self._actions:
            raise BodyViolation(f"body {self.body!r} may not send {action_type!r}; its action types are {list(self._actions)}")

    def _refuse_if_held(self, name: str, arm: Arm) -> None:
        holder = arm.holder
        if holder is not None and holder.run == self.run and holder.node != self.node:
            raise ArmHeld(f"{name} is held by {holder.node!r}")

    def _refuse_if_busy(self, name: str, arm: Arm) -> None:
        action = arm.action
        if action is not None and action.unfinished and action.run == self.run:
            raise ArmBusy(f"{name} still has action {action.id} ({action.status})")
