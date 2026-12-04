"""The state branch: the board, trust, people, run log and registries, under git.

`.bbs/` is the instance repo's `state` branch, checked out as a worktree
(`core/instance_repo.py`). It holds everything an instance has done and is
doing that is not harness or memory:

    tasks/, results/, inbox/      the board
    trust.json, people.json       who may do what
    runlog.jsonl                  every lifecycle event, read by evolution,
                                  policy replay, forgetting and the survey
    evolution/                    the running experiment, merges on probation
    dreams/                       the dream on trial
    surfaces/                     each chat bridge's cursor

Writers do not commit. The board is written by the daemon, the CLI and the
gateway at once, so every write is an atomic rename (`write_atomic`) and a
snapshot taken at any moment sees each file before or after a write, never
half of one. The daemon snapshots on a cadence and once more on shutdown.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from lrd.core import git, instance_repo, runlog
from lrd.core.result import Result

ROOT = ".bbs"
BRANCH = "state"

#: What never belongs in history. Locks are host-local by definition, and a
#: `.tmp` is a write caught before its rename.
IGNORED = ("/locks/", "*.tmp")

#: State that used to live in the gitignored workspace, by its old path and
#: its place on the state branch. Moved once, at daemon start.
MOVED = {
    "workspace/logs/daemon.jsonl": f"{ROOT}/runlog.jsonl",
    "workspace/evolution/experiments.json": f"{ROOT}/evolution/experiments.json",
    "workspace/evolution/watches.json": f"{ROOT}/evolution/watches.json",
    "workspace/memory-jobs/trial.json": f"{ROOT}/dreams/trial.json",
    "workspace/surfaces/owui.json": f"{ROOT}/surfaces/owui.json",
}


def root(data_path: str | Path) -> Path:
    return Path(data_path) / ROOT


def ensure(data_path: str | Path, migrate: bool = False) -> Path:
    """The state worktree, created if missing.

    With `migrate` (daemon start, `lrd create`), an instance made before the
    state branch existed is brought up to date: a standalone `.bbs/.git`
    joins the instance repo, and state left in the workspace moves in.
    """
    data_path = Path(data_path)
    base = instance_repo.attach(data_path, ROOT, BRANCH, migrate=migrate)
    _ensure_lines(base / ".gitignore", IGNORED)
    # The data directory belongs to the harness branch. Without this, `.bbs/`
    # shows there as an untracked nested checkout forever.
    data_ignore = data_path / ".gitignore"
    changed = data_ignore.exists() and _ensure_lines(data_ignore, (f"/{ROOT}/",))
    # Committed, that one file only, so an upgrade leaves the harness branch
    # clean rather than holding an edit nobody made.
    if changed and migrate and (home := instance_repo.root(data_path)):
        git._run_git(
            "commit",
            "-m",
            "chore: ignore the state worktree",
            "--",
            str(data_ignore),
            cwd=home,
            check=False,
        )
    if migrate:
        _move_workspace_state(data_path)
    return base


def snapshot(data_path: str | Path, message: str = "state: snapshot") -> Result[str]:
    """Commit whatever changed. `ok("")` when nothing did."""
    base = root(data_path)
    if not (base / ".git").exists():
        return Result.fail(f"no state repo at {base}")
    try:
        return Result.ok(git.commit(message, cwd=base))
    except subprocess.CalledProcessError as error:
        return Result.fail(str(error.stderr or error).strip())


def write_atomic(path: Path, text: str) -> None:
    """Write `path` so that a snapshot never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _ensure_lines(path: Path, lines: tuple[str, ...]) -> bool:
    """Append whichever of `lines` are missing; True if any were."""
    text = path.read_text() if path.exists() else ""
    missing = [line for line in lines if line not in text.splitlines()]
    if missing:
        path.write_text(text.rstrip("\n") + ("\n" if text else "") + "\n".join(missing) + "\n")
    return bool(missing)


def _move_workspace_state(data_path: Path) -> None:
    """Move state out of the workspace and onto the state branch.

    Whatever is already at the new path is newer. The run log is a log, so
    the old one goes in front of it; any other file at both paths keeps the
    new one, and the old one stays where it was.
    """
    for old_rel, new_rel in MOVED.items():
        old, new = data_path / old_rel, data_path / new_rel
        if not old.exists():
            continue
        new.parent.mkdir(parents=True, exist_ok=True)
        if not new.exists():
            old.rename(new)
        elif new == runlog.path(data_path):
            before = old.read_text()
            if before and not before.endswith("\n"):
                before += "\n"
            new.write_text(before + new.read_text())
            old.unlink()
