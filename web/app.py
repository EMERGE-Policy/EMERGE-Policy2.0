"""The web server: the page, a WebSocket that keeps each tab current (web/feed.py), and the calls that act.

    GET    /api/robots                                      environments and their scenes, to start a conversation
    POST   /api/conversations                               a new conversation: {"launch": {"driver", "config"} | null}
    POST   /api/conversations/{id}/open                     open a stored one: {"start_robot": bool}
    POST   /api/conversations/{id}/close                    close it as the TUI quits
    DELETE /api/conversations/{id}                          remove one that is open nowhere, with its folder
    POST   /api/conversations/{id}/messages                 a user message: {"text"}
    POST   /api/conversations/{id}/control                  {"action": interrupt|pause|resume|stop, "node_id"}
    POST   /api/conversations/{id}/permissions              {"mode": ask|full}
    POST   /api/conversations/{id}/approvals/{call_id}      {"decision": once|always|deny}
    POST   /api/conversations/{id}/rename                   {"title"}
    POST   /api/conversations/{id}/robot                    {"action": start|reset}
    GET    /api/conversations/{id}/runs/{run}/nodes/{node}  a node's detail: params, instances, artifacts folder
    GET    /api/sessions/{folder}/files?dir=                a folder of a conversation's, open or not
    GET    /api/sessions/{folder}/file?path=                a file of it (images, videos, logs), `download` to save
    GET    /api/sessions/{folder}/text?path=                the end of a text file of it, like a node's node.log
    GET    /api/sessions/{folder}/history                   one not open, as its traces and files tell it: its main
                                                            agent's transcript, its graph and its robot
    GET    /api/sessions/{folder}/history/node?run_id=&node_id=   a node's transcript of one not open
    GET    /api/sessions/{id}/worker-log                    the end of its worker's output
    WS     /api/ws                                          {"focus": session_id, "node": [session_id, run_id, node_id]}

A conversation's files are asked for by its folder under sessions/, which is its id unless the folder was renamed
by hand. Only that folder is served, never its database (`.emerge/`). Requests that act must come from
the page itself: a page of another site cannot drive the conversations.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from emerge.exceptions import EmergeError
from emerge.storage.artifacts import session_dir
from robot import Launch, environment_names, load_driver_class
from web.feed import Feed, TranscriptFeed, graph_section
from web.hub import Hub
from web.robot_view import robot_view

# The most of a text file `text` sends: its end, where a log's latest lines are.
_TEXT_LIMIT = 400_000
# The conversation folder's own state, never served.
_PRIVATE = ".emerge"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LaunchBody(_Body):
    driver: str
    config: dict[str, Any]


class NewBody(_Body):
    launch: LaunchBody | None = None


class OpenBody(_Body):
    start_robot: bool = True


class MessageBody(_Body):
    text: str


class ControlBody(_Body):
    action: Literal["interrupt", "pause", "resume", "stop"]
    node_id: str | None = None


class PermissionsBody(_Body):
    mode: Literal["ask", "full"]


class ApprovalBody(_Body):
    decision: Literal["once", "always", "deny"]


class RenameBody(_Body):
    title: str


class RobotBody(_Body):
    action: Literal["start", "reset"]


def create_app(hub: Hub, frontend: Path) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        await hub.start()
        try:
            yield
        finally:
            await hub.aclose()

    app = FastAPI(title="EMERGE", lifespan=lifespan)

    @app.middleware("http")
    async def same_origin(request: Request, call_next: Any) -> Any:
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and urlparse(origin).netloc != request.url.netloc:
            return JSONResponse({"detail": "requests that act must come from this page"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(EmergeError)
    async def refused(_request: Request, error: EmergeError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    # -- starting conversations ---------------------------------------------------------------------------

    robots: list[dict[str, Any]] = []

    @app.get("/api/robots")
    async def list_robots() -> list[dict[str, Any]]:
        """Every environment with its scenes, as the TUI's /new asks for them (tui/onboarding.py)."""
        if not robots:
            robots.extend(await asyncio.to_thread(_robots))
        return robots

    @app.post("/api/conversations")
    async def new(body: NewBody) -> dict[str, Any]:
        launch = None if body.launch is None else Launch(body.launch.driver, dict(body.launch.config))
        conversation = await hub.new(launch)
        return {"session_id": conversation.session_id}

    @app.post("/api/conversations/{session_id}/open")
    async def open_conversation(session_id: str, body: OpenBody) -> dict[str, Any]:
        await hub.open(session_id, start_robot=body.start_robot)
        return {"session_id": session_id}

    @app.post("/api/conversations/{session_id}/close")
    async def close(session_id: str) -> None:
        await hub.close(session_id)

    @app.delete("/api/conversations/{session_id}")
    async def delete(session_id: str) -> None:
        await hub.delete(session_id)

    # -- talking to a conversation --------------------------------------------------------------------------

    @app.post("/api/conversations/{session_id}/messages")
    async def message(session_id: str, body: MessageBody) -> None:
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "the message is empty")
        conversation = hub.conversation(session_id)
        # Shown at once, queued until it reaches the main agent, as the TUI shows it.
        conversation.view.user_typed(text)
        conversation.changed()
        await conversation.request("submit", text=text)

    @app.post("/api/conversations/{session_id}/control")
    async def control(session_id: str, body: ControlBody) -> dict[str, Any]:
        conversation = hub.conversation(session_id)
        result = await conversation.request("control", action=body.action, node_id=body.node_id)
        if not result["done"]:
            conversation.view.note(f"{body.action}: {result['text']}")
            conversation.changed()
        return result

    @app.post("/api/conversations/{session_id}/permissions")
    async def permissions(session_id: str, body: PermissionsBody) -> None:
        conversation = hub.conversation(session_id)
        await conversation.request("permissions", mode=body.mode)
        if body.mode == "full":
            conversation.view.note("permissions: full access. Every call runs without asking", "warn")
        else:
            conversation.view.note("permissions: ask. Calls that act on the real world wait for your approval", "session")
        conversation.changed()

    @app.post("/api/conversations/{session_id}/approvals/{call_id}")
    async def approve(session_id: str, call_id: str, body: ApprovalBody) -> None:
        conversation = hub.conversation(session_id)
        tool = conversation.approvals.get(call_id, {}).get("tool", "the call")
        await conversation.request("approve", call_id=call_id, decision=body.decision)
        note = {
            "once": f"allowed {tool} this time",
            "always": f"allowed {tool} for the rest of this conversation",
            "deny": f"denied {tool}",
        }[body.decision]
        conversation.view.note(note, "warn" if body.decision == "deny" else "session")
        conversation.changed()

    @app.post("/api/conversations/{session_id}/rename")
    async def rename(session_id: str, body: RenameBody) -> None:
        title = body.title.strip()
        if not title:
            raise HTTPException(422, "the title is empty")
        await hub.conversation(session_id).request("rename", title=title)
        await hub.refresh_sessions()

    @app.post("/api/conversations/{session_id}/robot")
    async def robot(session_id: str, body: RobotBody) -> None:
        conversation = hub.conversation(session_id)
        if body.action == "reset":
            conversation.view.note(
                "resetting the robot: its simulation starts over from the scene this conversation began in", "robot"
            )
            conversation.changed()
        await conversation.request("reset_robot" if body.action == "reset" else "start_robot")

    @app.get("/api/conversations/{session_id}/runs/{run_id}/nodes/{node_id}")
    async def node_detail(session_id: str, run_id: str, node_id: str) -> Any:
        return await hub.conversation(session_id).request("node_detail", run_id=run_id, node_id=node_id)

    # -- the conversation's folder ------------------------------------------------------------------------

    def folder_of(name: str) -> Path:
        try:
            folder = session_dir(hub.workspace, name).resolve()
        except ValueError:
            raise HTTPException(404, f"no conversation folder {name!r}") from None
        if not folder.is_dir():
            raise HTTPException(404, f"no conversation folder {name!r}")
        return folder

    def inside(name: str, path: str) -> Path:
        """`path` (relative to the conversation's folder, or absolute) as a file of it; 404 for anything else."""
        folder = folder_of(name)
        target = Path(path)
        target = (target if target.is_absolute() else folder / target).resolve()
        if not target.is_relative_to(folder) or target.is_relative_to(folder / _PRIVATE):
            raise HTTPException(404, f"{path!r} is not a file of the conversation")
        return target

    @app.get("/api/sessions/{name}/files")
    async def files(name: str, dir: str = "") -> dict[str, Any]:
        directory = inside(name, dir) if dir else folder_of(name)
        if not directory.is_dir():
            raise HTTPException(404, f"no folder {dir!r}")
        folder = folder_of(name)
        entries = []
        for path in sorted(directory.iterdir(), key=lambda path: (not path.is_dir(), path.name)):
            if path.name == _PRIVATE:
                continue
            stat = path.stat()
            entries.append(
                {
                    "name": path.name,
                    "path": path.relative_to(folder).as_posix(),
                    "dir": path.is_dir(),
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                }
            )
        return {"dir": directory.relative_to(folder).as_posix() if directory != folder else "", "entries": entries}

    @app.get("/api/sessions/{name}/file")
    async def file(name: str, path: str, download: bool = False) -> FileResponse:
        target = inside(name, path)
        if not target.is_file():
            raise HTTPException(404, f"no file {path!r}")
        return FileResponse(
            target,
            filename=target.name if download else None,
            content_disposition_type="attachment" if download else "inline",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/sessions/{name}/text")
    async def text(name: str, path: str) -> dict[str, Any]:
        target = inside(name, path)
        if not target.is_file():
            raise HTTPException(404, f"no file {path!r}")
        return _tail(target)

    @app.get("/api/sessions/{name}/history")
    async def history(name: str) -> dict[str, Any]:
        """A conversation that is not open, to look at without opening it (`Hub.history`)."""
        made = await asyncio.to_thread(hub.history, name)
        transcript = TranscriptFeed().changes(made.view.main, made.keys) or {"order": [], "entries": {}}
        return {
            "session_id": made.session_id,
            "transcript": transcript,
            "graph": graph_section(made),
            "catalog": made.catalog,
            "robot": await asyncio.to_thread(robot_view, made.folder),
        }

    @app.get("/api/sessions/{name}/history/node")
    async def history_node(name: str, run_id: str, node_id: str) -> dict[str, Any]:
        made = await asyncio.to_thread(hub.history, name)
        transcript = made.view.node_transcript(run_id, node_id)
        return TranscriptFeed().changes(transcript, made.keys) or {"order": [], "entries": {}}

    @app.get("/api/sessions/{session_id}/worker-log")
    async def worker_log(session_id: str) -> dict[str, Any]:
        log = hub.web_dir / f"{session_id}.log"
        if not log.is_file():
            raise HTTPException(404, "this conversation has not been opened in the browser")
        return _tail(log)

    # -- the tabs ------------------------------------------------------------------------------------------

    @app.websocket("/api/ws")
    async def tab(socket: WebSocket) -> None:
        origin = socket.headers.get("origin")
        if origin and urlparse(origin).netloc != socket.url.netloc:
            await socket.close(code=1008)
            return
        await socket.accept()
        feed = Feed(hub, socket)
        hub.listeners.add(feed)
        sending = asyncio.create_task(feed.run())
        try:
            while True:
                asked = json.loads(await socket.receive_text())
                node = asked.get("node")
                feed.watch(asked.get("focus"), (node[0], node[1], node[2]) if node else None)
        except WebSocketDisconnect:
            pass
        finally:
            hub.listeners.discard(feed)
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)

    if frontend.is_dir():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="page")
    return app


def _robots() -> list[dict[str, Any]]:
    """Every environment, with a line about it and its scenes, grouped as the driver groups them."""
    listed = []
    for name in environment_names():
        cls = load_driver_class(name)
        summary = (cls.__doc__ or cls.__name__).strip().splitlines()[0]
        scenes = [{"group": scene.group, "name": scene.name, "config": dict(scene.config)} for scene in cls.scenes()]
        listed.append({"driver": name, "summary": summary, "scenes": scenes})
    return listed


def _tail(path: Path) -> dict[str, Any]:
    """The end of a text file: {"text", "size", "cut"}, `cut` when the start was left out."""
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - _TEXT_LIMIT))
        data = stream.read()
    return {"text": data.decode("utf-8", errors="replace"), "size": size, "cut": size > _TEXT_LIMIT}
