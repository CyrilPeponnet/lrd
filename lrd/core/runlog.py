"""The run log: one JSON line per lifecycle event, in the state repo (`core/staterepo.py`).

Here rather than in `runtime/audit.py` so layers below the runtime can record
a decision without importing upward — an evolution verdict is history, and
history belongs in the run log, not in memory.

One file per UTC day, `.bbs/runlog/<YYYY-MM-DD>.jsonl`. The state branch is
snapshotted every 30 seconds, and git stores each changed file whole: a
single ever-growing log would be stored again, in full, at every snapshot.
Split by day, a snapshot re-stores only today's file, and finished days never
change again.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def directory(data_path: str | Path) -> Path:
    return Path(data_path) / ".bbs" / "runlog"


def path(data_path: str | Path, when: datetime | None = None) -> Path:
    """The file an event at `when` (default: now) is appended to."""
    day = (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d")
    return directory(data_path) / f"{day}.jsonl"


def files(data_path: str | Path) -> list[Path]:
    """Every day's file, oldest first."""
    root = directory(data_path)
    return sorted(root.glob("*.jsonl")) if root.is_dir() else []


def append(data_path: str | Path, event: str, task_id: str = "", **fields: Any) -> None:
    """Append one event. Never raises — recording must not break the run.

    Not from a confined run, which cannot write the run log
    (`engine.sandbox`): its history is what the daemon records about it.
    """
    if os.environ.get("LRD_CONFINED"):
        return
    now = datetime.now(UTC)
    record = {"ts": now.isoformat(), "event": event, "task_id": task_id, **fields}
    target = path(data_path, now)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def records(data_path: str | Path) -> list[dict[str, Any]]:
    """Every event, oldest first. A line that is not JSON (one a snapshot
    caught half-written) is skipped."""
    found: list[dict[str, Any]] = []
    for day in files(data_path):
        try:
            text = day.read_text()
        except OSError:
            continue
        for line in text.splitlines():
            try:
                found.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return found


def read(data_path: str | Path, event: str | None = None) -> list[dict[str, Any]]:
    """Every event in the log, oldest first, optionally of one kind."""
    every = records(data_path)
    return every if event is None else [r for r in every if r.get("event") == event]
