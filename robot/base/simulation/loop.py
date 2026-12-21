"""`run_simulation`: run a driver behind a conversation's robot folder, on one clock for every body.

The simulation goes round one cycle:

    snapshot -> nodes decide and send actions -> execute them, tick by tick -> all ended -> snapshot -> ...

**Bodies.** The driver's manifest says which body owns which arm and camera and may send which action types;
the simulation checks it against the driver at start and refuses to run when they differ. Every body has a
folder of its own, with its own action.json and snapshots, and its body.json: what the body is, written once
at start from the manifest and the driver's words for each arm, camera and action type, with the shape of each
arm's gripper, whose meshes are copied into the body's folder. There is still one clock: the bodies share one
world, stepped together.

**Starting an execution.** While the world stands still, the simulation waits until every held arm of every
body has an action (a held arm without one belongs to a node still deciding on the snapshot), then starts them
all with the same tick. Arms nobody holds are not waited for.

**During an execution.** Ticks go on until every action of it has ended. How many ticks an action takes is
the driver's to decide. An arm whose action ends first holds still meanwhile, its action still running in
action.json; actions sent now wait for the next execution.

**Ending one.** When its last action ends, the snapshots of that tick are published, and then every ending of
the execution is written at once, so a node that sees its action end reads the world after it.

**status.json.** Published last with every snapshot: its tick, and the task's episode read from the driver with
the snapshot (score, success, whether and why it ended, steps). It is only shown; nothing here decides on it.
When `driver.is_finished()` ends the simulation, the last tick may have no snapshot (an episode can end in the
middle of an execution): it gets one before the simulator closes, so status.json shows how the episode ended. A
simulation stopped by an error or Ctrl+C publishes nothing more.

**History.** action.json keeps each arm's current action only, so a tick reads it in the same time however
long the conversation runs. Every action that ends, however it ends, is added once to its body's
history.jsonl. Its record names the requesting node, and an action that completed an execution also records
the snapshot ticks on either side of it; nodes read the completed records through `RobotClient.read_history`.

**Keeping bodies apart.** Every round the simulation checks each body's action.json again against the
manifest, in case a file was written without a client: an arm the body does not own is dropped, an action type
it may not send fails. Poses in an action are the body's frame; they are turned into the world's before the
driver sees them. A result is written to the body that asked, with other bodies' arm names taken out.

**Scenes.** The driver starts in the scene its config names. After every tick the simulation saves the
scene over `robot/scene`, from which a simulation started again carries on. Starting over is not done here:
a front end stops the simulation, drops the saved scene and starts it again (`frontend.launch`).

**Writing files.** What only the disk needs (encoding images, JSON, saving the scene) is done by one writer
thread (`writer.Writer`), so the clock does not wait for it. The simulation thread takes the snapshot or the
scene while the world stands still, as copies, and hands them over. A snapshot that closes an execution
carries the endings of its actions with it: the writer writes them to action.json only once the snapshot's
files are in place, and the simulation reads action.json again only after that.

**Videos.** While it records (`record`), the images of every tick go to the videos (`recorder.Recorder`), a frame
each, played in real time (`RobotDriver.tick_seconds`), and each camera's latest image is written over a few times a
second, to watch live. They are asked of the driver right after the tick: snapshots come out only when an execution
ends, and would leave the motion out. The recorder encodes them on a thread of its own, apart from the writer,
which the clock waits for.

Within a conversation one run uses the robot at a time. When a run shows up that is not the one served
so far, what the earlier run left (its holders, its unfinished actions) is cleared.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import numpy as np

from robot.base.protocol import snapshots
from robot.base.protocol.actions import Action, ActionFile, Arm, Status, new_id
from robot.base.protocol.fileio import write_json
from robot.base.protocol.frames import pose_to_world
from robot.base.protocol.paths import body_dir, body_path, gripper_dir, history_path, robot_dir, scene_path
from robot.base.simulation.capture import cut, take, take_images
from robot.base.simulation.driver import RobotDriver
from robot.base.simulation.recorder import Recorder
from robot.base.simulation.writer import Writer

logger = logging.getLogger(__name__)


def run_simulation(
    driver: RobotDriver,
    session_dir: Path | str,
    *,
    poll_interval: float = 0.01,
    jpeg_quality: int = 95,
    save_scene: bool = True,
    record: bool = False,
) -> None:
    """Start the simulator, serve the conversation in `session_dir` until it is finished, then close it.

    The driver starts in the scene its config names; when the conversation has a saved scene (`robot/scene`),
    it is brought back over that, so a simulation started again carries on. Returns once
    `driver.is_finished()` is true, the last tick published; a driver error or a KeyboardInterrupt ends it too, and
    propagates. Actions that have not ended by then are failed.

    The knobs are config.json's keys of the same names when `python -m robot` starts it, which checks them there.
    `poll_interval` is the seconds between looks at the files while nothing moves; `jpeg_quality` the quality of
    the images kept under each body's obs/, 1 to 100. `save_scene` saves the scene after every tick; off, a
    simulation started again carries on from the last scene saved, not from where it stopped. `record` keeps a video
    of every camera in robot/recorder/, a frame every tick, played in real time (`RobotDriver.tick_seconds`), and
    each camera's latest image there, written over a few times a second; the driver then renders its cameras after
    every tick, so the simulation runs slower.
    """
    # Absolute from here on: a driver may change the working directory when it starts.
    session_dir = Path(session_dir).resolve()
    folder = robot_dir(session_dir)
    simulation: _Simulation | None = None
    try:
        driver.start()
        _take_back_sigint()
        folder.mkdir(parents=True, exist_ok=True)
        if scene_path(folder).exists():
            driver.load_scene(scene_path(folder))
            logger.info("carrying on from the saved scene %s", scene_path(folder))
        else:
            logger.info("starting from the scene the driver's config names")
        simulation = _Simulation(driver, session_dir, poll_interval, jpeg_quality, save_scene, record)
        simulation.run()
    except BaseException as e:
        if not isinstance(e, KeyboardInterrupt):
            logger.exception("the simulation stopped on an error")
        raise
    finally:
        if simulation is not None:
            simulation.close()
        # Logged before closing: closing may end the whole process (Isaac Sim's does).
        logger.info("closing the simulator")
        driver.close()
        logger.info("simulation closed")


def _take_back_sigint() -> None:
    """Give Ctrl+C back to Python, after a simulator has taken it.

    Isaac Sim installs its own SIGINT handler, which shuts its app down and ends the process from where the
    signal lands: no KeyboardInterrupt is raised, so `run_simulation`'s `finally` never runs and the actions
    that were running are left in the file as if they still were. Restoring the handler Python installed
    makes Ctrl+C a KeyboardInterrupt again, which the `finally` cleans up after.
    """
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.default_int_handler)


def _unfinished(files: dict[str, ActionFile], status: Status | None = None) -> dict[str, Action]:
    """Every body's arms' current actions that have not ended, by arm; given `status`, only those in it."""
    found: dict[str, Action] = {}
    for action_file in files.values():
        found.update(action_file.unfinished(status))
    return found


class _Simulation:
    """The clock of one conversation, and what moves it on."""

    def __init__(
        self,
        driver: RobotDriver,
        session_dir: Path,
        poll_interval: float,
        jpeg_quality: int,
        save_scene: bool,
        record: bool,
    ) -> None:
        self.driver = driver
        self.session_dir = session_dir
        self.folder = robot_dir(session_dir)
        self.poll_interval = poll_interval
        self.jpeg_quality = jpeg_quality
        self.save_scene = save_scene
        self.manifest = driver.manifest()
        arms, cameras, self.action_types = driver.arms(), driver.cameras(), driver.actions()
        self.manifest.check(arms, cameras, self.action_types)
        # The action types each body may send, as its body.json lists them: the manifest's choice, else all of the
        # driver's. No other reaches the driver.
        self.allowed = {body.name: tuple(self.action_types if body.allowed_actions is None else body.allowed_actions)
                        for body in self.manifest.bodies.values()}
        self.folders = {name: body_dir(self.folder, name) for name in self.manifest.bodies}
        self.tick = snapshots.next_tick(self.folder)
        # The tick of the latest snapshot published: one stop gets one snapshot.
        self.published: int | None = None
        # The run being served; None until one shows up.
        self.run_id: str | None = None
        # When each running action started (time.monotonic()), for its duration.
        self.started: dict[str, float] = {}
        # Each arm's unfinished action as last seen, by arm: one that is gone the next time was replaced
        # (by another run's node) and ends in history.jsonl all the same.
        self.seen: dict[str, Action] = {}
        # The actions of the execution under way that the driver has ended, by id: (arm, result). Their arms hold
        # still, and the endings are written after the snapshot that closes the execution; one failed meanwhile
        # (its run ended) is passed over then.
        self.ended: dict[str, tuple[str, str]] = {}
        # The snapshot tick just before the execution under way, for the snapshot pair its endings record.
        self.execution_before_tick: int | None = None
        # Writes snapshots and scenes while the clock goes on.
        self.writer = Writer()
        # Encodes the videos, when recording: a frame a tick, in real time.
        self.recorder = Recorder(self.folder, 1 / driver.tick_seconds(), jpeg_quality) if record else None

        # Say what each body is, close what the last start left open, and publish the first snapshots. A body's
        # body.json holds its own share of the robot only, each part in the driver's words; the meshes of its arms'
        # grippers are copied into its folder, so that folder is all anyone reads of the body.
        for body in self.manifest.bodies.values():
            folder = self.folders[body.name]
            grippers: dict[str, list[dict[str, Any]]] = {}
            for arm in body.arms:
                grippers[arm] = []
                for part in driver.gripper(arm):
                    mesh = gripper_dir(folder, arm) / part.mesh.name
                    mesh.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(part.mesh, mesh)
                    grippers[arm].append({
                        "mesh": mesh.relative_to(session_dir).as_posix(),
                        "pose": list(part.pose),
                        "opening": list(part.opening),
                    })
            write_json(body_path(folder), {
                "base_pose": None if body.base_pose is None else list(body.base_pose),
                "arms": {arm: arms[arm] for arm in body.arms},
                "cameras": {camera: cameras[camera] for camera in body.cameras},
                "actions": {name: self.action_types[name].text for name in self.allowed[body.name]},
                "grippers": grippers,
            })
        with self.edit_all() as files:
            # Each body's arms, in the manifest's order; each arm's current action stays. Holders belonged to
            # the process that served them, and nothing left unfinished will be carried out now.
            for name, action_file in files.items():
                previous = action_file.arms
                action_file.arms = {arm: Arm(action=previous[arm].action if arm in previous else None)
                                    for arm in self.manifest.body(name).arms}
            for arm, action in _unfinished(files).items():
                self._finish(arm, action, "Failed: simulation restarted.")
        self._publish_snapshot()
        self._record()
        logger.info("simulation running for %s at tick %d: bodies %s, arms %s, cameras %s",
                    session_dir, self.tick, list(self.manifest.bodies), self.manifest.arms, self.manifest.cameras)

    @contextmanager
    def edit_all(self) -> Iterator[dict[str, ActionFile]]:
        """Every body's action.json under its lock, by body. A node takes one lock only, so none can wait on another."""
        with ExitStack() as stack:
            yield {name: stack.enter_context(ActionFile.edit(folder)) for name, folder in self.folders.items()}

    def run(self) -> None:
        """Go round until the driver is finished, then publish the tick it finished at, if no snapshot has been."""
        while not self.driver.is_finished():
            # action.json is read again only once the snapshot handed over last, and the endings that follow
            # it, are written. In steps, so Ctrl+C is not held up.
            while not self.writer.quiet.wait(0.1):
                pass
            if not self._step():
                time.sleep(self.poll_interval)
        # The episode may have ended in the middle of an execution: show how, before the simulator closes.
        if self.published != self.tick:
            self._publish_snapshot()

    def close(self) -> None:
        """Stop serving the robot folder: write what the writer was given, fail the actions that have not ended (so a
        node waiting on one sees it end), and finish the videos. The simulator is the caller's to close, after this."""
        self.writer.close()
        with self.edit_all() as files:
            for arm, action in _unfinished(files).items():
                self._finish(arm, action, "Failed: simulation stopped.")
        if self.recorder is not None:
            self.recorder.close()

    def _step(self) -> bool:
        """Advance one tick of the execution under way, or of a new one. Returns whether a tick happened.

        While nothing can run, makes sure the stop has its snapshot.
        """
        with self.edit_all() as files:
            self._notice_replaced(files)
            self._follow_run(files)
            self._enforce(files)
            running = _unfinished(files, Status.RUNNING)
            actions = {arm: action for arm, action in running.items() if action.id not in self.ended}
            if not running:
                # No execution under way: start the pending ones, once every held arm has one. A held arm
                # without an action belongs to a node still deciding on the snapshot.
                pending = _unfinished(files, Status.PENDING)
                deciding = any(arm.holder is not None and name not in pending
                               for action_file in files.values() for name, arm in action_file.arms.items())
                actions = {} if deciding else pending
            if actions and all(action.status == Status.PENDING for action in actions.values()):
                # An earlier execution can be interrupted after some ticks but before its closing snapshot:
                # a new run takes over or one of its actions is replaced. The next execution starts from this
                # state, so publish that snapshot first; its before_tick must name a snapshot that exists.
                if self.published != self.tick:
                    self._publish_snapshot()
                self.ended.clear()
                self.execution_before_tick = self.tick
            for action in actions.values():
                if action.status == Status.PENDING:
                    action.start()
                    self.started[action.id] = time.monotonic()
            execution = {}
            for arm, action in actions.items():
                # Poses come in the body's frame; the driver works in the world's. Anything that is not a pose
                # stays as sent: the driver refuses it in its own words.
                parameters = dict(action.parameters)
                base = self.manifest.body_of_arm(arm).base_pose
                for key in self.action_types[action.action_type].poses:
                    try:
                        pose = np.asarray(parameters.get(key), dtype=float)
                    except (TypeError, ValueError):
                        continue
                    if pose.shape == (7,) and np.isfinite(pose).all() and np.linalg.norm(pose[3:]) > 1e-6:
                        parameters[key] = pose_to_world(base, pose)
                execution[arm] = {"id": action.id, "action_type": action.action_type, "parameters": parameters}
        if not execution:
            if self.published != self.tick:
                self._publish_snapshot()
            return False

        try:
            results = self.driver.execute_action(execution) or {}
        except Exception as e:
            logger.exception("execute_action failed at tick %d", self.tick)
            results = {arm: f"Error: {type(e).__name__}: {e}" for arm in execution}
        self.tick += 1
        tick = self.tick
        self._record()
        self.ended.update(
            {execution[arm]["id"]: (arm, result) for arm, result in results.items()}
        )
        if set(execution) <= set(results):
            # The last of this execution ended: the snapshots go out before the endings become visible, so a
            # node that sees its action end reads the world as it is now. The writer does both, in that order.
            ended, self.ended = self.ended, {}
            before_tick, self.execution_before_tick = self.execution_before_tick, None
            execution_id = new_id()

            def end() -> None:
                # Each result goes to the body that asked, without the names of the other bodies' arms.
                with self.edit_all() as files:
                    completed = []
                    for action_id, (arm, result) in ended.items():
                        body = self.manifest.body_of_arm(arm).name
                        action = files[body].arm(arm).action
                        if action is None or not action.unfinished or action.id != action_id:
                            continue
                        for other in self.manifest.arms:
                            if other not in self.manifest.body(body).arms:
                                result = result.replace(other, "another arm")
                        completed.append((arm, action, result))
                    counts = Counter(self.manifest.body_of_arm(arm).name for arm, _, _ in completed)
                    for arm, action, result in completed:
                        self._finish(
                            arm,
                            action,
                            result,
                            before_tick=before_tick,
                            after_tick=tick,
                            execution_id=execution_id,
                            # Each body has its own history file; its readers can only count its own lines.
                            execution_size=counts[self.manifest.body_of_arm(arm).name],
                        )
                        logger.info("tick %d: %s action %s %s: %s", tick, arm, action.id, action.status, result)

            self._publish_snapshot(then=end)
        self._save_scene()
        return True

    def _follow_run(self, files: dict[str, ActionFile]) -> None:
        """Serve the run that shows up in the action.json files; when it is a new one, clear what the earlier run left."""
        runs = {arm.holder.run for action_file in files.values() for arm in action_file.arms.values()
                if arm.holder is not None}
        runs |= {action.run for action in _unfinished(files).values()}
        newcomers = runs - {self.run_id}
        if not newcomers:
            return
        new_run = min(newcomers)
        if self.run_id is not None:
            logger.info("run %s takes over from run %s", new_run, self.run_id)
        for action_file in files.values():
            for arm in action_file.arms.values():
                if arm.holder is not None and arm.holder.run != new_run:
                    arm.holder = None
        for arm, action in _unfinished(files).items():
            if action.run != new_run:
                self._finish(arm, action, "Failed: run ended.")
        self.run_id = new_run

    def _notice_replaced(self, files: dict[str, ActionFile]) -> None:
        """End, in history.jsonl, the unfinished actions that are gone from action.json since the last look.

        A node may put its action in the place of an unfinished one another run left; the one it replaced
        is never carried out, and without this it would leave no trace. Then remember what is unfinished now.
        """
        current = {arm: entry.action for action_file in files.values() for arm, entry in action_file.arms.items()}
        for arm, action in list(self.seen.items()):
            now = current.get(arm)
            if now is None or now.id != action.id:
                self._finish(arm, action, "Failed: replaced by another action.")
        self.seen = {arm: action for arm, action in current.items() if action is not None and action.unfinished}

    # -- keeping bodies apart ---------------------------------------------------------

    def _enforce(self, files: dict[str, ActionFile]) -> None:
        """Check each body's action.json against the manifest again, for a file written without a client."""
        for name, action_file in files.items():
            body = self.manifest.body(name)
            for arm in [arm for arm in action_file.arms if arm not in body.arms]:
                logger.warning("%s lists arm %r, which body %r does not own: dropped", name, arm, name)
                del action_file.arms[arm]
            for arm, action in action_file.unfinished(Status.PENDING).items():
                if action.action_type not in self.allowed[name]:
                    logger.warning("body %r sent %r, which it may not: failed", name, action.action_type)
                    self._finish(arm, action, f"Failed: body {name!r} may not send {action.action_type!r}.")

    # -- what every tick and every ending goes through ----------------------------------

    def _publish_snapshot(self, then: Callable[[], None] | None = None) -> None:
        """Take this tick's snapshot now and hand it to the writer; `then` runs once its files are in place."""
        moment = take(self.driver, self.manifest, self.tick)
        self.published = self.tick
        self.writer.snapshot(lambda: snapshots.publish_all(self.folder, cut(
            moment, self.manifest, folder=self.folder, session_dir=self.session_dir,
            jpeg_quality=self.jpeg_quality), moment.episode), then)

    def _record(self) -> None:
        """Add this tick's images to the videos, when recording: asked of the driver now, as the world stands
        after the tick, since most ticks have no snapshot."""
        if self.recorder is not None:
            self.recorder.add(take_images(self.driver, self.manifest))

    def _save_scene(self) -> None:
        """Save the scene over robot/scene, written aside first so the file is always a whole scene."""
        if not self.save_scene:
            return
        target = scene_path(self.folder)
        temporary = target.with_name(f".{target.name}.saving")
        try:
            self.driver.save_scene(temporary)
            os.replace(temporary, target)
        except Exception:
            logger.exception("saving the scene at tick %d failed; robot/scene keeps the previous one", self.tick)
            temporary.unlink(missing_ok=True)

    def _finish(
        self,
        arm: str,
        action: Action,
        result: str,
        *,
        before_tick: int | None = None,
        after_tick: int | None = None,
        execution_id: str | None = None,
        execution_size: int | None = None,
    ) -> None:
        """End `arm`'s `action` with `result`, and add it to its body's history.jsonl: every action that ends
        goes through here, once."""
        started = self.started.pop(action.id, None)
        action.end(result, None if started is None else round((time.monotonic() - started) * 1000))
        action.before_tick = before_tick
        action.after_tick = after_tick
        self.seen.pop(arm, None)
        # Only this process adds to history.jsonl, and only adds lines: no lock.
        history = history_path(self.folders[self.manifest.body_of_arm(arm).name])
        record = {"arm": arm, **action.to_json()}
        if execution_id is not None:
            record.update(execution_id=execution_id, execution_size=execution_size)
        with history.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
