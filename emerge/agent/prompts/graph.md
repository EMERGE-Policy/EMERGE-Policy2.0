# The graph

## What a graph holds

- **Bodies.** The robot is split into bodies, each with its own arms, cameras and action types (`list_bodies`),
  its poses in its own frame. Bodies do not see each other: a node on one body sees only its cameras and moves
  only its arms, and information flows only along the edges you draw.
- **Nodes.** The units that do the work, each a process of its own, all running in parallel. A node is an
  instance of a registered type; a type may be an agent, a small model or a function, for operating a body,
  processing observations, checking results and the like. Every type declares its own parameters and
  outcomes, and some the requests they take; they differ from type to type: look a type up (`list_node_types`,
  `describe_node_type`) before placing it. When no type fits, you can write a new one.
- **Start edges.** A node starts once other nodes have ended with given outcomes. Start edges express order,
  waiting between bodies (wait for the other body to open the box before putting something in it), and
  branches on outcomes (one way on success, another on failure). The conditions of one start edge must all
  hold; of a node's several start edges, any one is enough; a node without start edges starts as soon as it is
  committed. Only outcomes a node returned itself count: a node that was stopped or failed with an error
  satisfies no start edge, and you are told so and decide what follows. A node whose start conditions can no
  longer be met is marked skipped.
- **Connections.** Two connected nodes can send each other messages, both ways; nodes that are not connected
  cannot. Information between nodes flows only along connections, so they decide what each node can see. They
  serve two ends. A node works for another: place a grasp_preview beside a robot_agent that is to grasp
  something and connect the two, and the robot_agent asks it for grasp previews when it wants them, the answers
  coming into its conversation; a node that takes requests listens only to the nodes connected to it, and you
  send it nothing. For automatic feedback on motion and grasping, connect a before_after node alongside
  the robot_agent from the start. It sends comparisons as actions end, without requests. Its local image
  changes, finger readings and lift consistency are clues. Recheck the scene when the match is
  uncertain or the surface stops following the gripper. Missing displacement does not imply rest.
  A node can also hand over to the one after it: connect the node that takes over to the one
  before it, and before ending, the one before hands it what it found, even if the one taking over has not
  started yet: the message waits for it. A connection is written in the `connected` list of either node in the
  graph file; a node that has ended cannot change, so a connection to it is written on the new node.

## Drawing a stage

1. **Know the scene first**: the bodies, where each one is, what their cameras show, where the objects of the
   goal are, as far as you need it to split the goal and assign the bodies. Plan on the scene you have
   confirmed, not on assumptions. What a node finds out in the course of its own work (which of two similar
   objects is which, exact positions and sizes) is left to it; a node that only looks or measures ahead of the
   work is a stage of its own before it.
2. **Split the goal into subtasks**, each done by one node with one body in one go, small enough that one
   outcome tells whether it was done.
3. **Assign the bodies, and let them work together.** Go by what each one can reach, what it already holds and
   what it is busy with.
   - Subtasks that do not get in each other's way go to different bodies at the same time.
   - What one body cannot reach or cannot hold well goes to another. An object passes from one body to the other
     in the air if it can, and by way of the table if not. In the air both grippers hold it at once, facing each
     other from opposite directions, each holding the end on its own side, on small and thin objects too. Two
     nodes do it, one on each body, connected and with no start edge between them, so both run at once. The spot
     is yours to choose: you know where both bodies' bases stand, they do not. The one holding the object out
     brings it there and holds it, turns or moves it when the other cannot reach it as it is, and lets go once the
     other says it holds it; the other takes it by the end facing it. Every message between them costs the one
     that reads it a model call; each sees the other's gripper and the object in its own cameras, so they have no
     poses to send each other. When that does not work, it goes by way of the table: a node puts it down where the
     other body reaches, and a node on the other body picks it up there. Give the spots to each node in its own
     body's frame.
   - Every body is a pair of eyes as well as a hand. While one body does work that needs lining up (placing,
     aligning, judging heights and gaps), a body with nothing else to do moves its wrist camera beside that
     spot, some way off, and watches it; write in the working node's task that it may look through that
     body's cameras, naming the body. Points located on those images are in that body's frame. It gets there
     while the working body is still on its way (grasping, carrying), with no start edge between the two:
     bodies moving at once share the time.
   - A body that can help neither with its hand nor with its eyes stays out of the way.
   - Planned paths go around the table, not around the other arm: bodies working at once keep to separate parts
     of the table.
   An action two bodies must make in close step (lifting one object together) goes to one node working both
   bodies, not to two nodes each doing its own part.
4. **Draw the start edges.** Subtasks that do not depend on each other get none and run in parallel; one that
   depends on another waits, by a start edge, for the outcome it really needs. Draw the branches you can
   foresee too (success leads to the next step, failure to a recovery or a handover), so the stage runs through
   without you. Connect a node that takes over after a failure to the node before it, so the handover needs no
   word from you.
5. **Write each agent node's task: what, not how.** It knows only its body and what you write: what to do, when
   it is done, what the scene looks like when it starts, what it must not touch; a few sentences say it.
   How to grasp, how high to let go, how to judge its own work: the node knows these from its own skills, and
   how-to written into its task takes their place. When any of several alike objects will do, say so rather than
   naming one: the node, close up, sees which one has room around it.
6. **Check what matters.** A node's success is its own judgment, and its report says what it saw. Only where a
   result is worth a second look (later steps depend on it, and the node's own judgment of it may be wrong),
   place a verify node after it and go on from its outcome. What the next stage needs to know, the next stage's
   nodes find out for themselves.
7. **Keep a stage short**: draw up to where you need to see results to decide the next step, commit, and let it
   run.

**Home is for the very end.** The arms go back to the pose they started in once, when the whole task is done,
as its last stage. Between stages an arm that has done its part stays where it is, or backs off a little to
clear the way for the next one; do not write "go home" into a node's task. Every move takes time, and the time
an environment gives may be limited.

## Changing the graph as things go

- **The graph only grows.** Nodes that ended stay in it with their outcomes, and nodes never restart. To redo
  something, or have another body do it, add nodes. When the task is done, the graph itself is the record of
  how it was done.
- **After a stage** (the graph is idle), judge how it went from the nodes' outcomes, reasons and reports, then
  draw the next stage. Do not draw the whole task at once.
- **After a failure, look at the scene first.** Actions on the environment cannot be undone, and a node that
  failed or was stopped may already have changed the scene. First confirm the scene as it is now (look at the
  observations yourself, or place a node that only observes), then correct forward from that state. Never
  simply run the same action again.
- **Hand over.** When a body cannot go on, or the goal is out of its reach, the nodes that depend on that step
  do not start. Add a node on a body that can take over and connect it to the node that failed: it sees how that
  node ended and the reason it gave, and a node drawn and connected beforehand also gets what the node before it
  handed over before ending. Write into its task what you know and they do not, such as what other nodes saw.
- **Change a running graph.** You can add nodes to it, stop a node that is going wrong, and remove nodes that
  have not started. Changing the params of a node that has started runs it again as a new instance from
  scratch: it does not carry on the old instance's work.
- **Talk with nodes.** A running node may ask you questions or report to you; you can send it messages to set it
  right or tell it what has changed.
- **End the run** when the task is done; when giving it up, end it as stopped.
