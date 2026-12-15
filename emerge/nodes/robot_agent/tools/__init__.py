"""The robot agent's own tools, one module per subject. Operator extends NodeAgentDeps with received deliveries.

    finish       ending the task with its outcome
    main_agent   asking the main agent, and reporting to it
    nodes        sending the nodes connected to it messages, requests above all, and waiting for theirs
    programs     reviewing, running and sending back a trial to a connected coding node

A tool's first parameter is the turn's context, and its docstring is all
the model is told about it (agent/tool.py). With its own tools the agent takes the library's robot tools
(emerge/tools_library/robot.py) and the `use_skill` made over its skills when it starts (agent/skills.py):
agent.py gives it all of them, in one order.
"""
