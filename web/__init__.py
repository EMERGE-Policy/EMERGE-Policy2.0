"""The browser front end of EMERGE-Policy 2.0: every conversation of a workspace, up to ten open at once.

    cli          the `emerge web` command: serve a workspace on a port
    app          the HTTP calls, the WebSocket that keeps each tab current, and the page
    feed         what one tab is sent: every open conversation, live side by side, as changes
    hub          the open conversations, each in a worker process, and what each one has reported
    worker       one conversation's process: its application and its simulation, run as the TUI runs them
    protocol     the lines between the hub and a worker
    robot_view   a conversation's robot as its files show it
    frontend/    the page (React, TypeScript), laid out and styled as the 1.0 web workspace; `npm run build` makes
                 frontend/dist, which the server serves

It is a front end beside the TUI, built from the same parts and changing none: the application
(emerge/application.py), the runtime's streams and transcripts (emerge/runtime/), the TUI's reduction of events
into what a screen shows (tui/state.py), the robot's files (robot/base/protocol/) and the model services'
launcher (model_services/). Both can serve one workspace at once, each its own conversations.
"""
