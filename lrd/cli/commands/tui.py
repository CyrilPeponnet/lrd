"""`lrd tui` — the interactive surface.

Its own module rather than a line in `core.py`, because it is the one command
whose dependency is optional: textual is not installed by default, and an
instance without it should lose this command and nothing else.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from lrd.cli._complete import task_ids
from lrd.cli.registry import arg, command
from lrd.cli.ui import console, err


@command(
    "tui",
    help="Live board and transcript browser (requires: pip install lrd[tui])",
    args=[
        arg(
            "task_id",
            nargs="?",
            help="Open straight into this task's transcript",
            completer=task_ids,
        ),
        arg(
            "--interval",
            type=float,
            default=2.0,
            help="Seconds between board refreshes (default: 2)",
        ),
    ],
    examples=["lrd tui", "lrd tui task-20260920-021316-74cc9fe7"],
)
def cmd_tui(args: argparse.Namespace) -> int:
    """Open the board, and read a transcript without drowning in it.

    Everything else in this CLI prints and exits, because executors run
    `lrd ...` inside tasks. This is the other surface, for the two things a
    dump does badly: state that is still moving, and a transcript that runs to
    1,840 lines on a real task.

    Args:
        args: Parsed arguments (task_id, --interval).

    Returns:
        Exit code.
    """
    try:
        from lrd.tui.app import run
    except ImportError:
        err("The TUI needs textual, which is not installed.")
        console.print("[dim]pip install 'lrd[tui]'   (or: make sync)[/dim]")
        return 1

    data_path = Path(args.data_path)
    if not data_path.is_dir():
        err(f"No instance at {data_path}")
        return 1

    run(data_path, interval=max(0.5, float(args.interval)), task_id=args.task_id or "")
    return 0
