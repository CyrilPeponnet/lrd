"""The state branch: the board, trust, people, run log and registries, under git.

`.bbs/` is the instance repo's `state` branch, checked out as a worktree
(`core/instance_repo.py`). It holds everything an instance has done and is
doing that is not harness or memory:

    tasks/, results/, inbox/      the board
    trust.json, people.json       who may do what
    runlog/<day>.jsonl            every lifecycle event, read by evolution,
                                  policy replay, forgetting and the survey
    evolution/                    the running experiment, merges on probation
    dreams/                       the dream on trial
    surfaces/                     each chat bridge's cursor

Writers do not commit. The board is written by the daemon, the CLI and the
gateway at once, so every file is replaced by an atomic rename
(`write_atomic`), and a task changes folder by a rename too: a snapshot taken
at any moment sees each file before or after a write, never half of one, and
each task in one folder. The run log and the notification key lists are
appended to instead; a snapshot can catch the last line half-written, which
their readers skip and the next snapshot completes. The daemon snapshots on a
cadence and once more on shutdown.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from lrd.core import git, instance_repo
from lrd.core.result import Result

ROOT = ".bbs"
BRANCH = "state"

#: What never belongs in history. Locks are host-local by definition, and a
#: `.tmp` is a write caught before its rename.
IGNORED = ("/locks/", "*.tmp")


def root(data_path: str | Path) -> Path:
    return Path(data_path) / ROOT


def ensure(data_path: str | Path) -> Path:
    """The state worktree, created if missing."""
    base = instance_repo.attach(data_path, ROOT, BRANCH)
    _ensure_lines(base / ".gitignore", IGNORED)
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
    # Per thread as well as per process: the daemon writes from worker threads.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _ensure_lines(path: Path, lines: tuple[str, ...]) -> bool:
    """Append whichever of `lines` are missing; True if any were."""
    text = path.read_text() if path.exists() else ""
    missing = [line for line in lines if line not in text.splitlines()]
    if missing:
        path.write_text(text.rstrip("\n") + ("\n" if text else "") + "\n".join(missing) + "\n")
    return bool(missing)
