"""The `emerge web` command (tui/cli.py hands it here; `python -m web` takes the same): the browser front end of a
workspace, served on a port.

    emerge web [--workspace workspace] [--host 127.0.0.1] [--port 8090] [--no-model-services]

Open the address it prints; on a remote machine, forward the port over SSH. The page is web/frontend/dist, built
from web/frontend with `npm --prefix web/frontend install && npm --prefix web/frontend run build`. Ctrl+C closes
every open conversation the way the TUI quits (open runs carry on when it is opened again), then stops the model
services this server started.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

from web.app import create_app
from web.hub import Hub

# The built page.
FRONTEND = Path(__file__).resolve().parent / "frontend" / "dist"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="emerge web", description="EMERGE-Policy 2.0 in the browser.")
    parser.add_argument(
        "--workspace", "-w", type=Path, default=Path("workspace"), help="workspace directory (default: ./workspace)"
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to serve on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8090, help="port to serve on (default: 8090)")
    parser.add_argument("--no-model-services", action="store_true", help="do not start the model services")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not (FRONTEND / "index.html").is_file():
        build = f"npm --prefix {FRONTEND.parent} install && npm --prefix {FRONTEND.parent} run build"
        print(f"emerge web: the page is not built; build it with: {build}", file=sys.stderr)
        return 1
    hub = Hub(args.workspace.expanduser().resolve(), model_services=not args.no_model_services)
    print(f"emerge web: serving {hub.workspace} at http://{args.host}:{args.port}/", file=sys.stderr, flush=True)
    app = create_app(hub, FRONTEND)
    uvicorn.run(app, host=args.host, port=args.port, ws_per_message_deflate=False, log_level="warning")
    return 0
