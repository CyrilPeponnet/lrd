"""Moving an instance: `push` (and, to come, `clone`).

An instance is one repository with `main`, `memory` and `state` branches
(`core/instance_repo.py`). The daemon pushes it on a debounce when
`daemon.instance_remote` is set; `lrd push` does the same once, now.
See docs/DESIGN.md, "Portability".
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from lrd.cli.registry import arg, command
from lrd.cli.ui import err, ok


def _daemon_settings(args: argparse.Namespace) -> dict[str, Any]:
    from lrd.core.config import load_config

    try:
        loaded = load_config(getattr(args, "config", "config.yaml")) or {}
    except Exception:
        return {}
    return dict(loaded.get("daemon") or {})


@command(
    "push",
    help="Push this instance (harness, memory, state, transcripts) to its remote",
    args=[
        arg("--remote", help="Push here instead of daemon.instance_remote"),
        arg(
            "--no-transcripts",
            action="store_true",
            help="Leave the transcript snapshot out of this push",
        ),
    ],
)
def cmd_push(args: argparse.Namespace) -> int:
    from lrd.core import instance_remote, instance_repo, staterepo
    from lrd.runtime.audit import transcript_working_set

    data_path = Path(getattr(args, "data_path", None) or "data")
    settings = _daemon_settings(args)
    url = args.remote or str(settings.get("instance_remote") or "")
    if not url:
        err("No remote: set daemon.instance_remote in config.yaml, or pass --remote.")
        return 1
    fleet = str(((settings.get("connectors") or {}).get("fleet") or {}).get("remote") or "")
    if fleet and fleet.rstrip("/") == url.rstrip("/"):
        err("That is the fleet remote, which peers read. The instance remote must be private.")
        return 1
    home = instance_repo.root(data_path)
    if home is None:
        err(f"{data_path} is not inside an instance repository.")
        return 1
    if not (
        instance_repo.is_worktree(data_path / "memory")
        and instance_repo.is_worktree(data_path / ".bbs")
    ):
        err(
            "This instance's memory and state are not branches of its repository yet. "
            "Start the daemon once to migrate them, then push."
        )
        return 1

    snap = staterepo.snapshot(data_path, "state: snapshot before push")
    if not snap.success:
        err(f"Could not snapshot state: {snap.error}")
        return 1
    keep = 0 if args.no_transcripts else int(settings.get("push_transcripts", 200))
    if keep > 0:
        instance_remote.snapshot_transcripts(home, transcript_working_set(data_path, keep))
    result = instance_remote.push(home, url, transcripts=keep > 0)
    if not result.success:
        err(f"Push failed: {result.error}")
        return 1
    ok(f"Pushed to {url}: {result.value}")
    return 0
