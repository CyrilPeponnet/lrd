"""Moving an instance: `push` from the old host, `clone` on the new one.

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
from lrd.cli.ui import err, ok, warn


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
    from lrd.identity.keyring import in_vault

    if not in_vault(data_path):
        warn(
            "The identity key is not in the vault, so a clone cannot restore it. "
            "Run `lrd vault keep-identity` (or `lrd vault init` if there is no vault)."
        )
    return 0


def _optional_mnemonic() -> str | None:
    """The vault mnemonic from LRD_MNEMONIC or a prompt; None to skip."""
    import getpass
    import os
    import sys

    if mnemonic := os.environ.get("LRD_MNEMONIC", ""):
        return mnemonic
    if not sys.stdin.isatty():
        return None
    try:
        return getpass.getpass("Vault mnemonic (Enter to skip the identity key): ").strip() or None
    except (EOFError, KeyboardInterrupt):
        return None


@command(
    "clone",
    help="Bring an instance up on this host from its remote",
    args=[
        arg("url", help="The instance remote (daemon.instance_remote on the old host)"),
        arg("path", nargs="?", help="Where to put it (default: the remote's name)"),
    ],
)
def cmd_clone(args: argparse.Namespace) -> int:
    from lrd.capabilities.portability import clone_instance
    from lrd.core.vault import validate_mnemonic

    target = Path(args.path or Path(args.url.rstrip("/")).name.removesuffix(".git"))
    mnemonic = _optional_mnemonic()
    if mnemonic and not validate_mnemonic(mnemonic):
        err("Invalid mnemonic.")
        return 1
    result = clone_instance(args.url, target, mnemonic)
    if not result.success or result.value is None:
        err(f"Clone failed: {result.error}")
        return 1
    report = result.value
    ok(f"Cloned {report.name} into {report.path}")
    print(f"  branches     {', '.join(report.branches)}")
    print(
        f"  board        {report.queued} queued, {report.in_flight} in flight "
        "(re-queued when the daemon starts)"
    )
    print(f"  transcripts  {report.transcripts}")
    if report.identity:
        warn(f"Identity key not restored: {report.identity}")
    else:
        print("  identity     restored from the vault")
    if report.host_paths:
        warn("These paths do not exist here; override them in config.local.yaml:")
        for line in report.host_paths:
            print(f"    {line}")
    print()
    print("Next: log the executor in on this host (e.g. `claude`), then")
    print(f"  cd {report.path} && lrd daemon")
    return 0
