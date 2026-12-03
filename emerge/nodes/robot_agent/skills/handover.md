---
name: handover
description: What there is to know for passing an object between two bodies. There are two ways to do it: in the air, the two grippers facing each other, and by way of the table. Load it when your task is to hold out an object for another body, to take one from another body, or to put one down for another body to pick up.
---

# Handover

## Two ways

- **In the air, the grippers facing each other**: the two grippers come at the object from opposite directions,
  fingertips towards fingertips, the object between them, each holding the end on its own side. Both wrists and
  both wrist cameras stay outside the object, clear of each other; coming in along one line, a gripper meets its
  place by moving straight ahead.
  - A flat object: the two grippers close in parallel directions, both across its thickness, one on the edge on its
    own side, the other on the opposite edge.
  - A block: the two grippers close in directions at right angles, one on a pair of opposite faces, the other on the
    other pair: each pair of fingers on faces of its own, they cannot run into each other.
- **By way of the table**: the one holding the object puts it down where the other arm reaches, lets go and backs
  off; to the other arm it is one more object on the table, grasped as any other.
- In the air the object never touches down, which saves a put-down and a pick-up, but both arms must be at one spot
  at once and work together. By way of the table the arms never meet: the surest way, at the cost of a put-down and
  a pick-up.

## In the air

- **Where.** What both arms reach is limited: a spot over the middle of the table, not high above it, is the easiest
  to reach; the higher the spot, and the more level a gripper has to come in, the fewer paths there are. The spot,
  and the direction each gripper comes in from, both lie within that.
- **How the object is held** decides from where, and in which direction, the other gripper can reach it. A thin
  object held flat has all its edges out, open from above and from the side; held upright, it leaves the other
  gripper only its narrow sides and its lower edge, to be come at upright or level. Turned or moved by the arm
  holding it, it offers the other gripper other places to reach.
- **Grips.** The fingers and the wrist camera take room, and the two grips leave room for both. The nearer a grip is
  to the object's centre of mass, the less the object turns about it.
- **Coming in.** move_ee's path goes around the table only: it does not know where the other arm is, nor what that
  arm holds; moving from afar to the object in one go, the arm and the wrist sweep through a wide stretch and can hit
  the object or the other arm. An ego action goes from the gripper's pose now, a few centimetres or degrees along the
  gripper's own directions, and sweeps through no more than that. The wrist camera sees between the claws: whether
  the object is coming in between them, or has been knocked askew, shows in its image at a glance.
- **What the other has to wait for** is a few things: the object is there (and how it is held), it is held, it is let
  go and clear, something went wrong. The rest (what you are doing, that you are still where you were, numbers you
  measured) the other sees in its own cameras, or has no use for.
- **Every message costs the other a model call to read**, and having read it, it often answers: one exchange, two
  calls. A message reaches the other at its next model call, not while it waits for an action to end.
- **Each body has its own frame:** one body's coordinates, carried over, are only a hint to the other, which
  measures better with its own cameras. What both can see (higher or lower, nearer or farther, towards which arm,
  which edge) both understand.
- **Waiting for the other's word,** wait_for_message waits without spending calls, and lets the arms you hold go on
  standing as they are while the other's actions run.
- **While the one holding it out waits**, the object can be knocked by the hand coming in. Its gripper's reading
  changing, or the object's pose changing in its wrist image, shows that the object moved.
- **Holding.** A closed gripper's reading is how wide the part between its fingers is: a reading near fully open
  means only the fingertips touch it, and it slides out once the other gripper lets go. With both grippers on the
  object, the images do not show how firmly each one holds it; a reading near the object's thickness, the object not
  moving in the wrist image, show that it is held, as does the object staying where it was once the other lets go.
- **Letting go.** Once one gripper lets go, the object hangs from the other's grip alone: the farther that grip is
  from its centre of mass, the more the object turns about it and the more easily it slides out. A gripper just
  opened still has its fingers on both sides of the object: backing out against where the fingers point, they touch
  nothing; moving off sideways, they drag the object askew.

## By way of the table

- **Where.** Where it is put down, the other arm must reach it; put down where the other arm is at work, the two arms
  want the same room.
- **How.** How it lies decides whether it can be picked up again. A thin object lying flat on the table has no edge
  the fingers can get to both sides of; standing, leaning, or with an edge out over the table's edge, it has one.

## After a node ends

- An arm keeps its last command: a closed gripper keeps holding the object, the arm where it stopped, until a later
  node opens it.
