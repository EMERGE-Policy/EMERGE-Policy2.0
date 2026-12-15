"""The robot agent's own tools, one module per subject. They act on `NodeAgentDeps` (emerge/nodes/deps.py).

    finish          ending the task with its outcome
    grasp_preview   drawing a target pose on a snapshot's image against its depth
    main_agent      asking the main agent, and reporting to it
    nodes           sending the nodes connected to it messages, requests above all, and waiting for theirs

A tool's first parameter is the turn's context, `ctx: TurnContext[NodeAgentDeps]`, and its docstring is all
the model is told about it (agent/tool.py). With its own tools the agent takes the library's robot tools
(emerge/tools_library/robot.py) and the `use_skill` made over its skills when it starts (agent/skills.py):
agent.py gives it all of them, in one order.
"""
