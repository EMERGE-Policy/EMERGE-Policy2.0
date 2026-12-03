## What the ego actions actually do

These pictures were taken in RoboDojo with the right arm's gripper, fingers pointing level and forward, doing the ego actions one at a time: moves of 3 cm, turns of 30°. The top half of each picture is the gripper seen from beside: the solid gripper is before the action, the see-through cyan one after it. The bottom half is the gripper's own wrist camera: the black claws are the claws before the action, the cyan ones where the claws are after it. Red, green and magenta are the gripper's own forward, left and up; the white dot is the point between the fingers, the point that stays put in a turn.

### The gripper's own forward, left and up

The wrist camera sits above the gripper and looks forward along the fingers; the point between the fingers is about 8 cm in front of it. In the wrist camera's picture, forward is into the picture, left is the picture's left, up is the picture's top. The two claws are at the bottom of the picture, one on the left and one on the right, and open and close along the picture's left and right.

![The gripper before the action, and its own forward, left and up](ego_now.png)

### ego_move_forward 3 cm

The gripper went 3 cm forward, along where its fingers point. In the wrist picture the claws go further into the picture and look smaller; the point between the fingers moved about 76 px up the picture (the picture is 640×480).

![ego_move_forward 3 cm](ego_move_forward.png)

### ego_move_left 3 cm

The gripper moved to its own left, its orientation unchanged. The claws are close to the wrist camera, so the move shows a lot in its picture: the point between the fingers moved about 154 px left, about a quarter of the picture's width; the left claw went out of the picture.

![ego_move_left 3 cm](ego_move_left.png)

### ego_move_up 3 cm

The gripper moved 3 cm to its own up, the side the wrist camera is on, its orientation unchanged; in the wrist picture the point between the fingers moved about 148 px up. In the set taken with the fingers pointing down, the same `ego_move_up` moved the gripper level, outwards in the world, because the gripper's up was then a level direction. In the wrist pictures of the two sets, the claws moved exactly alike.

![ego_move_up 3 cm](ego_move_up.png)

### ego_turn_left 30°

The gripper turned about the point between the fingers: the fingertips hardly moved, and the wrist swung the other way. Where the fingers point (solid line) turned 30° to the left of where they pointed before (dashed line).

![ego_turn_left 30°](ego_turn_left.png)

### ego_tilt_down 30°

Again turning about the point between the fingers, where the fingers point turned 30° to the gripper's own down, and the wrist swung up. `ego_tilt_up` turns to its up; from this pose it is out of reach, and it was not taken.

![ego_tilt_down 30°](ego_tilt_down.png)

### ego_twist_left 30°

The gripper turned 30° about where its fingers point: anticlockwise, seen from behind along the fingers. The direction the two claws open and close along turned 30° with it; in the wrist picture the claws turned to their new places.

![ego_twist_left 30°](ego_twist_left.png)
