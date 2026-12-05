"""Notifications: what people should hear about, in `.bbs/inbox/notifications/`.

Derived from the board and the run log, never written by the work itself
(docs/DESIGN.md, "People and surfaces"). Each entry has a monotonic id, so a
client that missed a push recovers with `since(<last id>)`; push is a
delivery optimisation, never the record.

`sync` is idempotent: every entry has a key (`settled:<task>`,
`ask:<message>`, …) and a key is written once, so running it on every tick
— from the daemon, the gateway, or both — never repeats an entry.

| kind        | interrupts | what |
|-------------|-----------|------|
| needs_you   | yes | a question for you; a task awaiting your approval |
| settled     | yes | your task finished, failed or was rejected |
| alert       | yes, operators | an executor that could not start; a crash |
| noted       | no  | a note delivered on attempt N |
| handed_off  | no  | handed to a peer |
| activity    | no  | the instance's own work finished |
"""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lrd.core.staterepo import write_atomic
from lrd.federation import people

KINDS = ("needs_you", "settled", "alert", "noted", "handed_off", "activity")
INTERRUPTS = ("needs_you", "settled", "alert")
#: Who an entry is for when no single person is: every operator.
OPERATORS = "operators"
#: Sources of the instance's own work: activity, not a requester's result.
SELF_PREFIXES = ("evolution:", "maintenance:", "followup:", "repair:")


@dataclass
class Notification:
    id: int
    kind: str
    key: str
    text: str
    to: list[str] = field(default_factory=list)
    task_id: str = ""
    message_id: str = ""  # a needs_you entry decides exactly this one thing
    options: list[str] = field(default_factory=list)
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


def _dir(data_path: str | Path) -> Path:
    # A folder of its own: `inbox/*.json` is read as fleet MESSAGE objects.
    return Path(data_path) / ".bbs" / "inbox" / "notifications"


@contextmanager
def _locked(data_path: str | Path) -> Iterator[Path]:
    """One writer at a time: the daemon and the gateway may both sync."""
    inbox = _dir(data_path)
    inbox.mkdir(parents=True, exist_ok=True)
    with (inbox / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield inbox
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _keys(inbox: Path) -> set[str]:
    path = inbox / ".keys"
    return set(path.read_text().splitlines()) if path.exists() else set()


def _next_id(inbox: Path) -> int:
    path = inbox / ".seq"
    n = int(path.read_text() or 0) + 1 if path.exists() else 1
    write_atomic(path, str(n))
    return n


def _write(inbox: Path, entry: Notification) -> None:
    write_atomic(inbox / f"n-{entry.id:08d}.json", json.dumps(asdict(entry), indent=2))
    with (inbox / ".keys").open("a") as keys:
        keys.write(entry.key + "\n")


def _approvers(data_path: str | Path, kind: str) -> list[str]:
    return [p.person_id for p in people.everyone(data_path) if p.may_approve_kind(kind)]


def candidates(data_path: str | Path) -> list[dict[str, Any]]:
    """Every entry the board and run log call for, by key. Ids come later."""
    from lrd.federation.bbs import BBSObjectType, GitBBSProvider
    from lrd.federation.queue import Task, TaskState

    fingerprint = ""
    with suppress(Exception):  # no persona: signatures show as not verifiable
        from lrd.identity.agent import load_agent

        fingerprint = load_agent(Path(data_path) / "agent.md").fingerprint
    raw = GitBBSProvider(Path(data_path)).list(BBSObjectType.TASK)
    tasks = [Task.from_dict(t) for t in (raw.value or [])] if raw.success else []
    out: list[dict[str, Any]] = []
    for task in sorted(tasks, key=lambda t: t.created_at):
        mine = task.source.startswith(SELF_PREFIXES)
        head = task.goal.splitlines()[0][:80] if task.goal else task.task_id
        for mid in task.open_asks():
            ask = task.asks[mid]
            out.append(
                {
                    "kind": "needs_you",
                    "key": f"ask:{mid}",
                    "text": f"{head} asks: {ask.get('question', '')}",
                    "to": [ask.get("to") or task.requested_by or OPERATORS],
                    "task_id": task.task_id,
                    "message_id": mid,
                    "options": list(ask.get("options") or []),
                }
            )
        if task.state is TaskState.PENDING and task.requested_by:
            from lrd.federation.commands import render_approval

            out.append(
                {
                    "kind": "needs_you",
                    "key": f"approve:{task.task_id}",
                    "text": render_approval(task, fingerprint),
                    "to": [p for p in _approvers(data_path, task.kind) if p != task.requested_by]
                    or [OPERATORS],
                    "task_id": task.task_id,
                    "message_id": f"approve:{task.task_id}",
                    "options": ["approve", "reject"],
                }
            )
        for note in task.notes:
            if note.get("delivered"):
                out.append(
                    {
                        "kind": "noted",
                        "key": f"note:{task.task_id}:{note.get('id')}",
                        "text": f"note delivered on attempt {note['delivered']}: {head}",
                        "to": [str(note.get("by", ""))],
                        "task_id": task.task_id,
                    }
                )
        if task.state is TaskState.AWAITING_PEER and not task.asks:
            out.append(
                {
                    "kind": "handed_off",
                    "key": f"handoff:{task.task_id}:{len(task.exchanges)}",
                    "text": f"handed to a peer: {head}",
                    "to": [task.requested_by or OPERATORS],
                    "task_id": task.task_id,
                }
            )
        if task.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.REJECTED):
            said = task.headline or task.reason
            out.append(
                {
                    "kind": "activity" if mine or not task.requested_by else "settled",
                    "key": f"settled:{task.task_id}",
                    "text": f"{task.state.value}: {head}" + (f" — {said}" if said else ""),
                    "to": [task.requested_by or OPERATORS],
                    "task_id": task.task_id,
                }
            )
    from lrd.core import runlog

    for event in runlog.read(data_path, "executor_never_ran"):
        out.append(
            {
                "kind": "alert",
                "key": f"alert:never_ran:{event.get('ts', '')}",
                "text": f"the executor could not start: {event.get('headline', '')}"[:200],
                "to": [OPERATORS],
                "task_id": str(event.get("task_id", "")),
            }
        )
    return out


def post(data_path: str | Path, kind: str, key: str, text: str, **extra: Any) -> bool:
    """Write one entry unless its key was written before. True when written."""
    with _locked(data_path) as inbox:
        if key in _keys(inbox):
            return False
        _write(inbox, Notification(id=_next_id(inbox), kind=kind, key=key, text=text, **extra))
        return True


def sync(data_path: str | Path) -> int:
    """Write every entry the board calls for that is not written yet. Returns how many."""
    found = candidates(data_path)
    written = 0
    with _locked(data_path) as inbox:
        seen = _keys(inbox)
        for c in found:
            if c["key"] in seen:
                continue
            _write(inbox, Notification(id=_next_id(inbox), **c))
            seen.add(c["key"])
            written += 1
    return written


def since(data_path: str | Path, after: int = 0, person: str = "") -> list[Notification]:
    """Entries after id `after`, oldest first; for `person` only, when given.

    An operator is given every entry — what a bridge reads as, so a channel
    hears about every task posted through it.
    """
    inbox = _dir(data_path)
    if not inbox.is_dir():
        return []
    operator = bool(person) and (p := people.get(data_path, person)) is not None and p.is_operator
    out = []
    for path in sorted(inbox.glob("n-*.json")):
        entry = Notification(**json.loads(path.read_text()))
        if entry.id <= after:
            continue
        # Operators see everything; anyone else what is addressed to them.
        if person and not operator and person not in entry.to:
            continue
        out.append(entry)
    return out
