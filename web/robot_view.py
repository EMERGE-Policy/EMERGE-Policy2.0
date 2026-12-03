"""A conversation's robot as its files show it, for the browser's robot panel.

A front end of the robot layer, like the TUI: it only reads the robot folder (robot/base/protocol), never writes
it, and decides nothing on what it reads. Paths in the view are relative to the conversation's folder, the way
the browser asks for files.

    launch      the recorded launch: which environment and scene
    episode     status.json: the latest tick and the task's episode at it (score, success, steps, end)
    bodies      every body: its arms and cameras in the driver's words, its latest state, who holds each arm and
                its current action, and its latest observation's images
    cameras     every camera once, with the freshest image of it: the recorder's latest frame while the
                simulation records (a few a second), else the latest snapshot's
    videos      the recorder's videos
    history     the latest actions of every body, newest last
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from robot import body_names
from robot.base.protocol.fileio import read_json
from robot.base.protocol.paths import (
    action_path,
    body_dir,
    body_path,
    history_path,
    latest_image_path,
    launch_path,
    observation_path,
    recorder_dir,
    robot_dir,
    state_path,
    status_path,
)

# How many of each body's latest actions the view lists.
_HISTORY = 40
# How much of the end of a body's history.jsonl is read for them.
_HISTORY_BYTES = 64 * 1024


def robot_view(session_dir: Path) -> dict[str, Any] | None:
    """The robot of the conversation in `session_dir`; None for a conversation without one."""
    folder = robot_dir(session_dir)
    launch = read_json(launch_path(folder))
    if launch is None:
        return None
    bodies: dict[str, Any] = {}
    cameras: dict[str, dict[str, Any]] = {}
    history: list[dict[str, Any]] = []
    for body in body_names(session_dir):
        own = body_dir(folder, body)
        description = read_json(body_path(own)) or {}
        observation = read_json(observation_path(own))
        images = {name: camera["image"] for name, camera in (observation or {}).get("cameras", {}).items()}
        bodies[body] = {
            "arms": description.get("arms", {}),
            "cameras": description.get("cameras", {}),
            "state": read_json(state_path(own)),
            "actions": read_json(action_path(own)) or {},
            "observation": {"tick": observation["tick"], "images": images} if observation else None,
        }
        for name, image in images.items():
            if name not in cameras:
                cameras[name] = {"image": image, "tick": observation["tick"], "live": False}
        history += [{"body": body, **entry} for entry in _last_actions(history_path(own))]
    for name, camera in cameras.items():
        latest = latest_image_path(folder, name)
        if latest.is_file():
            camera.update(image=latest.relative_to(session_dir).as_posix(), live=True, version=latest.stat().st_mtime_ns)
    history.sort(key=lambda entry: entry.get("started_at") or "")
    videos = sorted(recorder_dir(folder).glob("*.mp4")) if recorder_dir(folder).is_dir() else []
    return {
        "launch": launch,
        "episode": read_json(status_path(folder)),
        "bodies": bodies,
        "cameras": cameras,
        "videos": [{"path": video.relative_to(session_dir).as_posix(), "size": video.stat().st_size} for video in videos],
        "history": history[-_HISTORY:],
    }


def _last_actions(path: Path) -> list[dict[str, Any]]:
    """The last actions of a history.jsonl, oldest first."""
    if not path.is_file():
        return []
    with path.open("rb") as file:
        size = file.seek(0, 2)
        file.seek(max(0, size - _HISTORY_BYTES))
        # What follows the last newline is a line still being written; a read from the middle cuts the first.
        lines = file.read().decode("utf-8", errors="replace").split("\n")[1 if size > _HISTORY_BYTES else 0 : -1]
    return [json.loads(text) for text in lines if text][-_HISTORY:]
