"""What a confined run asks the daemon to do on its behalf.

Under `daemon.sandbox` a run may write its work directory and nothing else of
the instance: not memory, not the board, not the fleet repository
(`engine/sandbox.py`). Where it legitimately changes them (`lrd memory add`,
`lrd bbs submit`, `lrd fleet send`) the CLI leaves a request in the run's own
outbox, `workspace/outbox/<work dir>/`, named by `LRD_OUTBOX`. The daemon
drains it, knows from the directory which task asked, and does the work
itself with its own checks (`runtime/orchestration/outbox.py`).

Everything in an outbox was written by the run, so the daemon follows
nothing in it: not the directory if it became a link, not a request that is
a link, a FIFO or a directory. A request is small JSON or it is dropped.
"""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any

from lrd.core.result import Result

#: The run's outbox, in a confined executor's environment.
ENV = "LRD_OUTBOX"

#: The largest request read; anything bigger is dropped unread.
LIMIT = 64 * 1024

#: What a request may ask for: `<area>.<verb>`.
_KIND = re.compile(r"[a-z]+\.[a-z]+")


def root(data_path: str | Path) -> Path:
    return Path(data_path) / "workspace" / "outbox"


def for_work_dir(data_path: str | Path, work_dir: Path) -> Path:
    """The outbox of the run working in `work_dir`."""
    return root(data_path) / Path(work_dir).name


def confined() -> bool:
    """Is this process a confined run? (`engine.base.CONFINED`)"""
    return bool(os.environ.get("LRD_CONFINED"))


def put(kind: str, payload: dict[str, Any]) -> Result[str]:
    """Leave a request for the daemon. Fails where the run has no outbox."""
    if not _KIND.fullmatch(kind):
        return Result.fail(f"not a request kind: {kind}")
    directory = os.environ.get(ENV, "")
    if not directory or not Path(directory).is_dir():
        return Result.fail(
            "this run cannot change the instance: it is confined and has no outbox"
            " (only a task's run has one)"
        )
    text = json.dumps(payload)
    if len(text) > LIMIT:
        return Result.fail(f"request too large ({len(text)} bytes; {LIMIT} at most)")
    name = f"{kind}.{uuid.uuid4().hex}"
    partial = Path(directory) / f".{name}.part"
    partial.write_text(text)
    partial.rename(Path(directory) / f"{name}.json")
    return Result.ok(name)


def drain(directory: Path) -> list[tuple[str, dict[str, Any]]]:
    """Take every request out of `directory`: (kind, payload), oldest first.

    Removes what it reads and what it refuses, and follows nothing.
    """
    try:
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except OSError:
        if directory.is_symlink():
            directory.unlink()  # the link, never what it points at
        return []
    found: list[tuple[float, str, str, dict[str, Any]]] = []
    try:
        for name in os.listdir(folder):  # noqa: PTH208 (by descriptor)
            payload, when = _read(folder, name)
            _remove(folder, name)
            kind = name.rsplit(".", 2)[0] if name.endswith(".json") else ""
            if payload is not None and _KIND.fullmatch(kind):
                found.append((when, name, kind, payload))
    finally:
        os.close(folder)
    return [(kind, payload) for _, _, kind, payload in sorted(found)]


def _read(folder: int, name: str) -> tuple[dict[str, Any] | None, float]:
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError:
        return None, 0.0
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
            return None, 0.0
        raw = json.loads(os.read(handle, LIMIT + 1))
    except (OSError, ValueError):
        return None, 0.0
    finally:
        os.close(handle)
    return (raw, info.st_mtime) if isinstance(raw, dict) else (None, 0.0)


def _remove(folder: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=folder)
    except (IsADirectoryError, PermissionError):
        import shutil

        shutil.rmtree(name, dir_fd=folder, ignore_errors=True)
    except OSError:
        pass


def boxes(data_path: str | Path) -> list[Path]:
    """Every outbox there is, links and all (`drain` refuses those)."""
    base = root(data_path)
    try:
        with os.scandir(base) as entries:
            return [base / e.name for e in entries if e.is_dir() or e.is_symlink()]
    except OSError:
        return []
