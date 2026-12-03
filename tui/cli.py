"""The `emerge` command: the TUI on a terminal; anywhere else (a pipe, a script) emerge's headless mode. `emerge web`
serves the browser front end instead (web/cli.py)."""

from __future__ import annotations

import asyncio
import sys

from emerge.application import StartupError
from emerge.cli import arguments, headless, version_text
from emerge.exceptions import ConfigError
from tui.app import run_tui
from web.cli import main as serve


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["web"]:
        return serve(argv[1:])
    parser = arguments("emerge")
    parser.epilog = "emerge web serves the browser front end instead; emerge web --help says how."
    args = parser.parse_args(argv)
    if args.version:
        print(version_text())
        return 0
    try:
        if sys.stdin.isatty():
            return asyncio.run(run_tui(args.workspace, args.session))
        return asyncio.run(headless(args.workspace, args.session))
    except (StartupError, ConfigError) as e:
        print(f"emerge: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
