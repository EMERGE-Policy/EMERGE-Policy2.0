"""`python -m model_services`: every model service of config.json, from a terminal, until Ctrl+C.

What the TUI does for itself when it opens, for when the services are wanted without it: a script, an evaluation,
a look at their output. It starts each service (one already running is used as it is), says as each comes up or
goes down, and on Ctrl+C stops the ones it started. Their output goes to this terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys

from model_services.launch import ModelServices, ServiceStatus


async def main() -> None:
    services = ModelServices()
    await services.start()
    shown: dict[str, ServiceStatus] = {}
    try:
        while True:
            statuses = await services.statuses()
            for name, status in statuses.items():
                if status != shown.get(name):
                    detail = f": {status.detail}" if status.detail else ""
                    print(f"model_services: {name} {status.phase}{detail}", file=sys.stderr, flush=True)
            shown = dict(statuses)
            await asyncio.sleep(1.0)
    finally:
        await asyncio.to_thread(services.stop)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
