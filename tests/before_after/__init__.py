"""Windows-only test bridge for Unix locks and readers that temporarily hold a snapshot open.

Only the test process uses this bridge. Production and Linux use the original file operations.
"""

from __future__ import annotations

import os
import sys
import types

if sys.platform == "win32":
    import msvcrt
    from pathlib import Path
    import time

    def _lock(fd: int, operation: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, operation, 1)

    def _mode(fd: int, mode: int) -> None:
        """The test directory already controls access on Windows."""

    def _replace(temporary: str, destination: Path) -> None:
        """Retry the same atomic rename for at most 20 short waits. Never rewrite in place."""
        for attempt in range(21):
            try:
                os.replace(temporary, destination)
                return
            except PermissionError as error:
                if error.winerror not in (5, 32, 33) or attempt == 20:
                    raise
                time.sleep(0.01)

    shim = types.ModuleType("fcntl")
    vars(shim).update(flock=_lock, LOCK_EX=msvcrt.LK_LOCK)
    sys.modules["fcntl"] = shim

    from robot.base.protocol import fileio

    # Scope the two Windows adaptations to the protocol writer, leaving the real os module intact.
    fileio.os = types.SimpleNamespace(**(vars(os) | {"fchmod": _mode, "replace": _replace}))
