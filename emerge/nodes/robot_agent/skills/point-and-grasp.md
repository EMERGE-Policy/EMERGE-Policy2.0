---
name: point-and-grasp
description: Grasp an object you can see in a camera image (pick it up, hold it, take it by a rim, handle or edge). Pick the pixel to grasp, turn it into a point with locate_pixels, and bring the gripper there from above. Load it before any grasp.
---

# Point and grasp

The end effector of an arm is its grasp point, between the fingers: send it to a point and that point ends up
between the fingers. locate_pixels gives points in the same frame as the end-effector poses, so a pixel you pick
on the object is where to send the end effector.

## 1. Look and pick the pixel

- read_observation for the body. Find the object. When the arm's wrist camera sees it, pick there: it sees the
  object larger, so a pixel off by a little is off by less. Thin or small parts (a rim, a handle, a pen) are only
  a few pixels wide in the head camera.
- Pick the spot the fingers should close on, on the object itself, away from its outline and from any gripper or
  arm in front of it.
- A bowl, cup or box with a thin wall: grasp the wall at its rim, on the side nearest the arm. In an image the rim
  is a thin line, so pick a short line of pixels crossing it (inside the bowl, the rim, the outer wall below it).

## 2. Turn it into a point and check it

- locate_pixels on the image you picked on.
- Look at the marked image: is every square where you meant? If not, pick again.
- depth_around: farthest minus nearest above about 0.02 m means the pixel is on an edge, and its point may be on
  the table behind or on something in front. Move the pixel inward and locate again.
- For a rim, of the pixels across it take the highest point (largest z): that is the top of the rim. The points
  inside are on the bottom of the bowl, the ones below it on the outer wall.

## 3. Choose the gripper's pose

Build it with compute's matrix_pose from where the end effector's axes should point, as the arm's description
in list_bodies gives them (x out through the fingers, y the direction they close along, z = x × y):

- x straight down, [0, 0, -1] in the body's frame (its z points up), to come from above.
- y across what the fingers pinch. For a rim: horizontal, from the rim towards the centre of the bowl, so one
  finger goes inside and one outside the wall.
- position: the grasp point.

```
expression: "x = np.array([0, 0, -1.0])\ny = np.array([c[0] - p[0], c[1] - p[1], 0.0])\ny = y / np.linalg.norm(y)\nm = np.eye(4)\nm[:3, 0] = x\nm[:3, 1] = y\nm[:3, 2] = np.cross(x, y)\nm[:3, 3] = p\nmatrix_pose(m)"
inputs: {"p": <grasp point>, "c": <a point at the centre of the bowl, e.g. located on its bottom>}
```

- Preview the pose before moving: call `preview_grasp` on the camera image with that `pose` and `gripper` 1.0.
- Check the preview image: G should sit on the spot you picked (`on_surface` or `clear`), the jaws (L/R) should
  straddle the object or rim without turning orange (`occluded`), and X/Y/Z should point along the approach
  and closing directions you intended. If they do not, adjust the pose and preview again before moving.

## 4. Approach, descend, close, lift

Hold the arm first. After every step, look again before the next.

1. Above: move_ee to the grasp point raised 0.10 m, gripper 1 (open). In the wrist camera the spot should now be
   between the fingers.
2. Down: move_ee to the grasp point, lowered so the fingers take enough of it: for a rim, its top minus 0.015 m.
   Keep gripper 1. Check that the wall is between the fingers, one on each side.
3. Close: set_gripper 0. A gripper that stops above about 0.1 has something between its fingers;
   one that closes to about 0 caught nothing: open, look, and go again.
4. Lift: move_ee 0.10 m up, with gripper 0 in the same action so it stays closed. Check in the cameras that the
   object rose with the gripper.

## When it does not go

- move_ee fails with no inverse kinematics solution: the arm cannot take that pose there. Tilt x from straight
  down towards the arm's base by 20 to 30 degrees, or grasp a spot nearer the arm, and try again.
- The fingers land on top of the wall or the object slips out: open, lift a little, locate the rim again from the
  wrist camera as it sees it now, and go down again.
