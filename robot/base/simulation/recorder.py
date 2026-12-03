"""`Recorder`: the simulation's videos, one per camera, a frame every tick, and each camera's latest image; for people
watching, not for nodes.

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

A video can be watched only once it is finished, so the same thread also writes each camera's latest frame over
`paths.latest_image_path`, to watch the robot while it runs: LATEST_EVERY seconds apart at most while ticks come, and
the last tick's once they stop, so a world standing still shows as it stands. Each is written aside first and then
moved into place, so whoever opens it gets a whole image.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections.abc import Generator
from datetime import datetime
from pathlib import Path

import imageio_ffmpeg
import numpy as np
from PIL import Image

from robot.base.protocol.paths import latest_image_path, video_path

logger = logging.getLogger(__name__)

# The shortest time between two writes of the latest images, in seconds: a few a second are enough to watch.
LATEST_EVERY = 0.25


class Recorder:
    """The videos of one simulation of the robot folder `folder`, played at `fps` frames per second, and the latest
    images, JPEG at `jpeg_quality`."""

    def __init__(self, folder: Path, fps: float, jpeg_quality: int) -> None:
        self.folder = folder
        self.fps = fps
        self.jpeg_quality = jpeg_quality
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
        # When the latest images were last written, and the frame since then not written yet.
        latest_at, unwritten = 0.0, None
        try:
            while True:
                try:
                    images = self._frames.get(timeout=LATEST_EVERY)
                except queue.Empty:
                    # The ticks have stopped: the latest images show the last one.
                    if unwritten is not None:
                        self._write_latest(unwritten)
                        unwritten = None
                    continue
                if images is None:
                    break
                if time.monotonic() - latest_at >= LATEST_EVERY:
                    latest_at, unwritten = time.monotonic(), None
                    self._write_latest(images)
                else:
                    unwritten = images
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
        except Exception:  # a video or image that cannot be written is no reason to stop the simulation
            logger.exception("recording failed; the simulation goes on without videos")
            # Frames keep coming until close: take them, so they do not pile up.
            while self._frames.get() is not None:
                pass
        finally:
            for video in videos.values():
                video.close()

    def _write_latest(self, images: dict[str, np.ndarray]) -> None:
        for camera, image in images.items():
            path = latest_image_path(self.folder, camera)
            path.parent.mkdir(parents=True, exist_ok=True)
            aside = path.with_suffix(".writing")
            Image.fromarray(image).save(aside, format="JPEG", quality=self.jpeg_quality)
            os.replace(aside, path)
