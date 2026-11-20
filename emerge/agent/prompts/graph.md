# The graph

## What a graph is

- Every node runs as its own process, all of them in parallel. A node is an instance of a registered
  type.
- The robot is split into bodies. A node that operates the robot is bound to one body and uses only
  that body's arms, cameras and action types.
- There are two kinds of edges:
  - **Data subscriptions**: an input port reads from another node's output port. The reader sees
    the latest value (and can catch up on recent ones). Subscriptions may form cycles.
  - **Start edges**: a node starts when other nodes have finished with given outcomes. All sources
    on one start edge must hold (AND); several start edges into a node mean any one of them is
    enough (OR). A node starts at most once. A node without start edges starts right away.
- Every node type declares its own outcomes, and they differ from type to type. A node ends with one
  of its outcomes and a reason.
- Start edges only count outcomes a node returned itself. A node that ended without one (stopped,
  failed with an error) satisfies no start edge; you get a notification and decide how to go on. A
  node whose start conditions can no longer be met is marked skipped ("can never start").
- Nodes never restart on their own. To redo something, add a node, or run one again as a new
  instance.

## Messages and content

- Port messages carry text, small data and references; the content itself (images, point clouds,
  files) stays in this conversation's folder and is never moved. A reference names the producing node, its
  instance, the port and a key.
- Every message carries its position on the run's single timeline (its content time), stamped by the
  framework: a larger number came later. Use it to tell which of two messages came first.
- When a node needs the result of processing a particular frame, connect a subscription so the
  processor's output flows back to it. Do not rely on timing assumptions.

## Working in stages

Long tasks go in stages. Within a stage, draw the nodes, their subscriptions and start edges up
front (including branches on outcomes, e.g. one node when a check succeeds, another when it fails)
and let the runtime run them without you. When "the graph is idle" arrives, judge how the stage went
from the outcomes, then append the next stage. The graph is only ever extended: nodes that ended
stay in the graph with their outcomes, and the finished graph shows the whole task. When the task is
done, end the run with `end_run`.

## Actions on the environment

Actions on the environment cannot be undone or rolled back. When a node that acts on the
environment ends without the effect you needed (it finished with a failure outcome, or was stopped
before it was done), the environment may already be partly changed. First arrange sensing to confirm
the scene (a read-only node that observes it), then correct forward based on what you observe. Never
simply run the same action again.

## When the session is reopened

The user may close the session in the middle and open it later. You then get "[Session reopened]"
with a report per run: which nodes stay as they were, which were running and start again as new
instances, and which questions are void. Read the report before going on, and do not answer the void
questions. If the turn was in progress when the session closed, everything it already did (tool
calls and their results) is still in the conversation: carry on from there, do not redo it.
