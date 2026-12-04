---
name: point-and-grasp
description: What there is to know for grasping an object you can see in a camera image (picking it up, holding it, taking it by a rim, handle, edge or its middle). Load it before a grasp.
---

# Point and grasp

- **The end effector and a located point.** The end effector is the grasp point between the fingers.
  locate_pixels gives points in the same frame as the end-effector poses: with the end effector sent to a located
  point, the point is between its fingers. It also gives where the point lies from each gripper as it is now: how
  many centimetres forward, left and up.
- **The gripper's own directions.** The end effector's axes: x out through the fingers (forward), y the direction
  they close along (left), z = x × y, the wrist camera's side (up). In the wrist camera's image, forward is into the
  picture, left is the picture's left, up is roughly the picture's top. With the fingers pointing down, forward is
  down.
- **Two kinds of moves.**
  - move_ee goes to a pose in the body's frame, from wherever the gripper is, in one go. Its path goes around the
    table, not around what stands on it; the farther the move, the more room it sweeps through. A pose coming in
    from another direction is built from where its axes should point with compute's matrix_pose, for instance
    coming from above with the fingers closing along a level direction d:

    ```
    expression: "x = np.array([0, 0, -1.0])\ny = np.array([d[0], d[1], 0.0])\ny = y / np.linalg.norm(y)\nm = np.eye(4)\nm[:3, 0] = x\nm[:3, 1] = y\nm[:3, 2] = np.cross(x, y)\nm[:3, 3] = p\nmatrix_pose(m)"
    inputs: {"p": <grasp point>, "d": <direction the fingers close along>}
    ```

  - An ego action goes from the gripper's measured pose, a few centimetres or degrees along the gripper's own
    directions, with no pose to work out; its directions are those of the wrist camera's image, and it sweeps
    through no more room than it moves.
  - The last centimetres of a grasp (lining up, going in, lifting, backing out) are short moves along the gripper's
    own directions; the forward, left and up centimetres locate_pixels gives are how far the ego actions go.
- **Whether it holds.** The arm's description (list_bodies) says how far apart its fingers open, what its gripper
  reads closed on nothing, and how a reading gives the width between the fingers. A closed gripper reading above
  what it reads on nothing has something between its fingers, as wide as the reading says.
- **Checking a lift.** Use compare_action with original before/after images from the same camera and the arm name.
  Check whether the target moved with the fingers. For a possible slip, include intermediate views through release
  and set check_release to true. If contact is hidden, inspect another view or report an uncertain grasp.
- **Which camera shows it well.** The wrist camera sees what is between and in front of the fingers, larger than the
  head camera does: thin parts are only a few pixels wide in the head camera.
- **How far to trust a located point.** A located point lies where the depth says. Where the nearest and farthest
  depth around a pixel differ by more than about 2 cm, the pixel is on an edge, and its point may be on what lies
  behind or in front.
- **Out of reach.** A pose that finds no path is out of the arm's reach or would hit the table; poses tilted towards
  the arm's base, or spots nearer to it, are more often within reach.
- The global memory has pictures of the ego actions taken in the simulation: how far each one moves the gripper,
  seen from beside and in its wrist camera.
