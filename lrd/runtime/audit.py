"""Audit trail: the daemon's structured run log and normalized transcripts.

Two artifacts:

- ``.bbs/runlog.jsonl``, in the state repo (``core/staterepo.py``) — one line per lifecycle event (task start,
  gate attempt, deliverable check, outcome, evaluation, verdicts, ...).
  Machine-readable, greppable by task id, survives daemon restarts.
- ``workspace/transcripts/<task-id>.jsonl``, in the uncommitted workspace — the executor's run normalized
  into TranscriptEvents (turns, tool calls, results), executor-agnostic.
  The adapter's raw stream sits beside it as ``<task-id>.json``.

``lrd bbs tasks show <id>`` stitches these with the BBS record into one
view of what exactly happened.
"""

import json
from pathlib import Path
from typing import Any

from lrd.core import runlog
from lrd.engine.base import TranscriptEvent


class AuditLog:
    """Append-only JSONL run log for daemon lifecycle events."""

    def __init__(self, data_path: str | Path):
        self.data_path = Path(data_path)
        self.path = runlog.path(data_path)

    def log(self, event: str, task_id: str = "", **fields: Any) -> None:
        """Append one event. Never raises — auditing must not break the run."""
        runlog.append(self.data_path, event, task_id, **fields)


def read_events(data_path: str | Path, event: str | None = None) -> list[dict[str, Any]]:
    """All run-log events, optionally filtered by event name, in order."""
    return runlog.read(data_path, event)


def read_task_events(data_path: str | Path, task_id: str) -> list[dict[str, Any]]:
    """All run-log events for a task (including its gate retries), in order."""
    path = runlog.path(data_path)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if str(record.get("task_id", "")).startswith(task_id):
            events.append(record)
    return events


def transcript_events_path(data_path: str | Path, task_id: str) -> Path:
    return Path(data_path) / "workspace" / "transcripts" / f"{task_id}.jsonl"


def transcript_working_set(data_path: str | Path, keep: int) -> list[Path]:
    """The normalized transcripts worth carrying to another host.

    Those of tasks still in flight (running, or parked on a peer or a person),
    whose resume reads them, plus the `keep` most recent, which triage,
    dreaming and the survey read. Older ones only a person ever opens.
    """
    root = Path(data_path) / "workspace" / "transcripts"
    if not root.is_dir() or keep <= 0:
        return []
    every = sorted(root.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    in_flight = [p.stem for p in (Path(data_path) / ".bbs" / "tasks" / "running").glob("*.json")]
    chosen = every[:keep] + [
        p for p in every[keep:] if any(p.stem.startswith(task) for task in in_flight)
    ]
    return chosen


def write_transcript_events(
    data_path: str | Path, task_id: str, events: list[TranscriptEvent]
) -> Path:
    """Persist normalized transcript events beside the adapter's raw output."""
    path = transcript_events_path(data_path, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e.to_dict(), ensure_ascii=False) + "\n" for e in events))
    return path


def read_transcript_events(data_path: str | Path, task_id: str) -> list[TranscriptEvent]:
    path = transcript_events_path(data_path, task_id)
    if not path.exists():
        return []
    events: list[TranscriptEvent] = []
    for line in path.read_text().splitlines():
        try:
            events.append(TranscriptEvent.from_dict(json.loads(line)))
        except (json.JSONDecodeError, TypeError):
            continue
    return events


def trace_for_triage(events: list[TranscriptEvent], budget: int = 2500) -> str:
    """The shape of the work, for a judge deciding whether the harness is at fault.

    Triage was given the goal, the outcome and the final message — and on a
    *success* that is nothing at all. The whole reason to triage a success is
    that the work got done the long way round, and the long way round is
    exactly what the final message leaves out: a run that hit a documented
    command, read the usage error, guessed the real flags and recovered reads
    as "done" from the outside. Measured here — the judge returned `none` on
    a planted defect it could not see, and was right to, on its evidence.

    So the judge gets the sequence of tool calls and what came back. Not the
    prose: the model's own account of what it did is the least reliable thing
    in the transcript, and it already has the last of it. Just what was run
    and what the harness said back, newest last, until the budget runs out.
    """
    # Each result goes under the call it answers, matched by id. Placing it
    # under "the previous call" was wrong 14% of the time on a real instance:
    # an executor that issues several calls in one turn gets their results
    # back interleaved, and a judge shown `ls tests` failing under
    # `lrd memory search` concluded the harness's own CLI was the largest
    # source of errors. It was not; it had two. Results with no id (older
    # adapters) fall back to position, which is the best they can say.
    results: dict[str, list[TranscriptEvent]] = {}
    for event in events:
        if event.kind in ("tool_result", "error") and event.meta.get("id"):
            results.setdefault(str(event.meta["id"]), []).append(event)

    def _result_lines(found: list[TranscriptEvent]) -> list[str]:
        out = []
        for result in found:
            body = " ".join(result.text.split())[:200]
            if body:
                flag = "✗ " if result.meta.get("is_error") else ""
                out.append(f"    ↳ {flag}{body}")
        return out

    lines: list[str] = []
    step = 0
    for event in events:
        if event.kind == "tool_call":
            step += 1
            body = " ".join(event.text.split())[:200]
            lines.append(f"{step:>3} {event.tool or 'tool'}: {body}")
            call_id = str(event.meta.get("id") or "")
            if call_id:
                lines.extend(_result_lines(results.pop(call_id, [])))
        elif event.kind in ("tool_result", "error") and lines and not event.meta.get("id"):
            lines.extend(_result_lines([event]))

    # Newest last, because the recovery is the tell and it is at the end.
    out: list[str] = []
    total = 0
    for line in reversed(lines):
        if total + len(line) > budget:
            out.append(f"    … {len(lines) - len(out)} earlier step(s) omitted")
            break
        out.append(line)
        total += len(line) + 1
    return "\n".join(reversed(out))
