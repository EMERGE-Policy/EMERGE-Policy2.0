"""The `coding` node type: writes, checks, dry-runs and iterates on robot action programs for operating nodes.

Place a `coding` node beside a `robot_agent` node and connect the two. Both start in parallel without
waiting on each other. When the operating node wants a contact-bounded action segment (e.g. approach,
grasp and lift) executed as code, it sends a `CodingNode.Request` over the connection. The coding node
inspects the live scene and `robot_agent` skills, writes a versioned Python program under
`programs/<name>/v<N>.py`, runs static checks and a snapshot dry run with a 3D trajectory / gripper preview,
and delivers the verified version back as a message carrying the preview image ref.

If real execution later fails or needs tuning, the operating node sends a follow-up request with the
failure report; the coding node retains its conversation across requests, inspects what happened, writes
a new version (`v2`, `v3`, ...), dry-runs it, and delivers the updated program. The node never moves the
robot and ends with `done` once every node connected to it has ended.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.coding.agent import CodingAgent


class CodingNode(Node):
    name = "coding"
    description = (
        "Writes, checks, dry-runs and iterates on versioned Python robot action programs for connected "
        "robot_agent nodes. Place one beside a robot_agent and connect the two: the robot_agent sends a "
        "request describing one contact-bounded segment (goal, completion check, optional failure report to "
        "revise a previous version); coding reads the current snapshot and skills, saves programs/<name>/v<N>.py, "
        "dry-runs it without moving the robot, renders a trajectory and gripper preview image, and delivers the "
        "verified program back for the robot_agent to invoke with run_program. Moves nothing itself and ends "
        "with done once every node connected to it has ended."
    )
    acts_on_environment = False
    # done: every node connected to it has ended, and it handled every request they sent.
    outcomes = ("done",)

    class Request(BaseModel):
        """Request a new robot action program, or a fixed version of an existing one, for one contact-bounded
        action segment (such as approach + grasp + lift, place + release, or press). The coding node inspects
        the current scene, writes a versioned program under programs/<name>/v<N>.py, runs static checks and a
        snapshot dry run (never moving the real robot), and sends back the verified program name, version,
        parameters and a visual preview of the planned trajectory and gripper pose. Inspect the preview before
        calling run_program. If a real run fails, send another request with `program`, `previous_version` and
        `failure_report` so coding can revise and deliver a new version."""

        model_config = ConfigDict(extra="forbid")

        body: str = Field(description="The body the program will operate on, as list_bodies names it.")
        arm: str = Field(description="The arm the program will drive, one of the body's arms.")
        goal: str = Field(
            min_length=1,
            description=(
                "One contact-bounded action segment to automate, e.g. 'approach the white bottle from above, "
                "close the gripper on its middle, verify grasp and lift 12 cm'."
            ),
        )
        done_when: str = Field(
            min_length=1,
            description=(
                "Measurable condition for success, e.g. 'gripper reading > 0.25 after closing and end effector "
                "lifted 12 cm above grasp pose'."
            ),
        )
        image: str | None = Field(
            default=None,
            description="Optional camera image path showing the target clearly, as read_observation gave it.",
        )
        target_hint: str | None = Field(
            default=None,
            description="Where the target is in the image or scene (e.g. approximate pixel [u, v], color, or position).",
        )
        program: str | None = Field(
            default=None,
            description="Existing program name to revise or adapt when iterating on a previous version.",
        )
        previous_version: int | None = Field(
            default=None,
            ge=1,
            description="Version number that failed or needs revision, when requesting a fix.",
        )
        failure_report: str | None = Field(
            default=None,
            description="What happened when the previous version ran (error, metrics, observed state), for fixes.",
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        agent = CodingAgent(ctx)
        handled = 0
        delivered = 0
        async for message in ctx.iter_messages():
            request = self.Request.model_validate(message.data)
            if await agent.handle_request(message, request):
                delivered += 1
            handled += 1
        return Outcome(
            "done",
            f"handled {handled} request(s), delivered {delivered} program(s); every node connected to it has ended",
        )
