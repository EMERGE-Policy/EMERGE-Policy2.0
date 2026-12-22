# Action comparisons

## In a graph

[Example graph](before-after.graph.json) connects a `before_after` observer to one `robot_agent`.
Start both on the same body and use a fixed camera. The observer records the current tick during setup
and checks for new snapshots every 100 ms while running. It accepts no commands and needs no model.
It exits with `done` when all connected nodes have ended. A sender that has already ended will not see a report.

For each execution, the simulator writes the sender and command for each participating arm in that body's
`obs/<tick>/actions.json` before publishing the state. The previous published tick can be many steps back.
The client can catch up across several executions even after the next command replaces `action.json`.
An arm's holder is optional and does not identify the sender. Older snapshots without these records are skipped.
This adds an optional sender field to actions and a read method to RobotClient. Driver methods are unchanged.

Only a running, connected robot_agent matching the run and sender receives the comparison. Each message
includes the two ticks, action ID, arm, summary and a reference to
`comparisons/<after>-<action_id>/comparison.png` under the observer instance. A missing image yields a
diagnostic without an image reference. A report describes what was observed even if the action failed.

By default, the measured end-effector position before the action is projected into the fixed camera.
The patch spans roughly 10 cm at that depth, clipped to the image. It can include the robot itself.
If the grasp point is out of view, only whole-image change is measured. To use a known region instead,
set `params.box` to [left, top, right, bottom] in pixels. No region is an object identity.

## Testing

```sh
python -m pytest -q tests/test_before_after.py tests/test_before_after_node.py
```

The integration test validates the example graph, drives the simulation loop with a scripted robot,
and uses RuntimeNodeContext with a simulated bus reply. It checks nonconsecutive ticks, paused catch-up,
sender filtering, image references, missing images and shutdown. On Windows the child process substitutes
POSIX locking and file permissions only for this serialized test. Rerun on Linux for native file operations.
No simulator installation, model credentials or GPU are needed for these tests.

## Comparing two snapshots offline

Run these commands from the repository root with the base package and pytest installed.
The script writes a synthetic example to the path you supply.

```sh
python -m pytest -q tests/test_before_after.py
python tests/test_before_after.py ../before-after-demo.png
```

The test imports the leaf package directly so it can run on Windows without loading the Linux robot file locks.
On Linux, use the following with a RobotClient for one body and recorded ticks from the same episode.

```python
from emerge.nodes.before_after import Snapshot, compare, render

before = Snapshot.read(client.read_state(t0), client.read_observation(t0), arm, camera)
after = Snapshot.read(client.read_state(t1), client.read_observation(t1), arm, camera)
change = compare(before, after, (left, top, right, bottom))
print(change.summary)
render(change).save("comparison.png")
```

Use complete ticks with the same arm and camera. Select a textured patch in the first image.
Right and bottom are exclusive. For a completed move_ee action, pass target_pose and, if commanded,
target_gripper as keyword arguments. Pose uses metres and wxyz. Opening is normalized from 0 to 1.
A gap after closing may also reflect contact with the table. The comparison leaves grasp assessment to the caller.

The original box reports the fraction of pixels changing by more than 25 levels in any RGB channel
and by more than 1 cm among valid depth pairs. These thresholds are initial heuristics.
A translation estimate requires a channel standard deviation of at least 8, normalized correlation
of at least 0.8 and a margin of 0.05 over matches outside half the box width or height.
The arrow represents image translation in pixels, with positive y pointing down. Occlusion, rotation,
lighting changes and moving fingers can confound the estimate. A changed camera matrix or image size
disables visual comparison. The synthetic example exercises the measurements independently and does
not simulate rigid-body physics or verify a grasp.

Offline comparison does not start the graph.
