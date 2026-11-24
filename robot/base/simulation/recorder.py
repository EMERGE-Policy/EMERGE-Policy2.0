"""`Recorder`: the simulation's videos, one per camera, a frame every tick; for people watching, not for nodes.

While it records (`run_simulation`'s `record`), the simulation hands over the images of the tick it starts at and of
every tick after it, played in real time: one over the driver's `tick_seconds` frames a second. It asks the driver
for them right after the tick (`capture.take_images`), and does not take them from the snapshots: those come out
only once an execution has ended, and a simulator need not render while it steps, so neither shows the motion in
between. While the world stands still waiting for nodes, no tick happens and the videos have nothing of the wait.

The frames come as copies and are encoded on a thread of their own, one ffmpeg process per camera
(imageio-ffmpeg), so the clock never waits for the encoding. Each video is written as it goes, at
`paths.video_path`: one per camera and simulation, from its start to its close. A reset starts the simulation
again, so the videos after it are new files. Closing finishes them. ffmpeg runs in a process and a process group
of its own: a Ctrl+C at the terminal does not cut it off, and a simulation killed outright still leaves whole
files, since ffmpeg then reads to the end of its input and finishes them itself. Nothing here calls the simulator.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Generator
from datetime import datetime
from pathlib import Path

import imageio_ffmpeg
import numpy as np

from robot.base.protocol.paths import video_path

logger = logging.getLogger(__name__)


class Recorder:
    """The videos of one simulation of the robot folder `folder`, played at `fps` frames per second."""

    def __init__(self, folder: Path, fps: float) -> None:
        self.folder = folder
        self.fps = fps
        # When this simulation started recording: its videos are named after it.
        self.started = datetime.now()
        self._frames: queue.Queue[dict[str, np.ndarray] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="robot-recorder", daemon=True)
        self._thread.start()

    def add(self, images: dict[str, np.ndarray]) -> None:
        """Add a frame to every camera's video: `images` by camera, as `capture.take_images` copies them."""
        self._frames.put(images)

    def close(self) -> None:
        """Encode the frames left, then finish the videos. Safe twice."""
        if self._thread.is_alive():
            self._frames.put(None)
            self._thread.join()

    def _run(self) -> None:
        videos: dict[str, Generator[None, np.ndarray | None, None]] = {}
        try:
            while (images := self._frames.get()) is not None:
                for camera, image in images.items():
                    if camera not in videos:
                        path = video_path(self.folder, self.started, camera)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        height, width = image.shape[:2]
                        videos[camera] = imageio_ffmpeg.write_frames(str(path), (width, height), fps=self.fps)
                        # The first send starts ffmpeg.
                        videos[camera].send(None)
                        logger.info("recording %s to %s", camera, path)
                    videos[camera].send(image)
        except Exception:  # a video that cannot be written is no reason to stop the simulation
            logger.exception("recording failed; the simulation goes on without videos")
            # Frames keep coming until close: take them, so they do not pile up.
            while self._frames.get() is not None:
                pass
        finally:
            for video in videos.values():
                video.close()
