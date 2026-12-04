"""The run log: one JSON line per lifecycle event, in the ephemeral workspace.

Here rather than in `runtime/audit.py` so layers below the runtime can record
a decision without importing upward — an evolution verdict is history, and
history belongs in the run log, not in memory.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def path(data_path: str | Path) -> Path:
    return Path(data_path) / "workspace" / "logs" / "daemon.jsonl"


def append(data_path: str | Path, event: str, task_id: str = "", **fields: Any) -> None:
    """Append one event. Never raises — recording must not break the run."""
    record = {"ts": datetime.now(UTC).isoformat(), "event": event, "task_id": task_id, **fields}
    target = path(data_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def read(data_path: str | Path, event: str | None = None) -> list[dict[str, Any]]:
    """Every event in the log, oldest first, optionally of one kind."""
    target = path(data_path)
    if not target.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in target.read_text().splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event is None or record.get("event") == event:
            events.append(record)
    return events
