# The graph

## What a graph holds

- **Bodies.** The robot is split into bodies, each with its own arms, cameras and action types (`list_bodies`),
  its poses in its own frame. Bodies do not see each other: a node on one body sees only its cameras and moves
  only its arms, and information flows only along the edges you draw.
- **Nodes.** The units that do the work, each a process of its own, all running in parallel. A node is an
  instance of a registered type; a type may be an agent, a small model or a function, for operating a body,
  processing observations, checking results and the like. Every type declares its own parameters, input and
  output ports and outcomes, and they differ from type to type: look a type up (`list_node_types`,
  `describe_node_type`) before placing it. When no type fits, you can write a new one.
- **Start edges.** A node starts once other nodes have ended with given outcomes. Start edges express order,
  waiting between bodies (wait for the other body to open the box before putting something in it), and
  branches on outcomes (one way on success, another on failure). The conditions of one start edge must all
  hold; of a node's several start edges, any one is enough; a node without start edges starts as soon as it is
  committed. Only outcomes a node returned itself count: a node that was stopped or failed with an error
  satisfies no start edge, and you are told so and decide what follows. A node whose start conditions can no
  longer be met is marked skipped.
- **Data edges.** An input port of one node reads an output port of another, when their type tags match. They
  decide what each node can see: context flows only along data edges. Messages carry text, small data and
  references to files; each carries its position on the run's timeline, a larger number later.

## Drawing a stage

1. **Know the scene first**: the bodies, where each one is, what their cameras show, where the objects of the
   goal are. Plan on the scene you have confirmed, not on assumptions.
2. **Split the goal into subtasks**, each done by one node with one body in one go, small enough that one
   outcome tells whether it was done.
3. **Assign the bodies** by what each one can reach, what it already holds and what it is busy with. An action
   two bodies must make in close step (lifting one object together) goes to one node working both bodies, not
   to two nodes each doing its own part.
4. **Draw the start edges.** Subtasks that do not depend on each other get none and run in parallel; one that
   depends on another waits, by a start edge, for the outcome it really needs. Draw the branches you can
   foresee too (success leads to the next step, failure to a recovery or a handover), so the stage runs through
   without you.
5. **Write each agent node's task in full.** It knows only what you write: the body it uses, what to do, when it
   is done, what the scene looks like when it starts, what it must not touch.
6. **Check what matters.** A node's success is its own judgment. When later steps depend on a result, place a
   node after it whose job is to look and judge, and go on from that check's outcome.
7. **Keep a stage short**: draw up to where you need to see results to decide the next step, commit, and let it
   run.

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
  do not start. Add a node on a body that can take over, and write into its task what is known: how far the
  work got, where things are now, why it failed.
- **Change a running graph.** You can add nodes to it, stop a node that is going wrong, and remove nodes that
  have not started. Changing the params of a node that has started runs it again as a new instance from
  scratch: it does not carry on the old instance's work.
- **Talk with nodes.** A running node may ask you questions or report to you; you can send it messages to set it
  right or tell it what has changed.
- **End the run** when the task is done; when giving it up, end it as stopped.
