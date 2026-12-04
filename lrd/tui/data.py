"""What the TUI shows, without any of the showing.

Kept apart from the widgets so it can be tested without a terminal, and so a
refresh is a cheap function call rather than a screen rebuild. Nothing here
imports textual.

Two rules, both of which the board depends on:

  - **Reads only.** The TUI never claims, approves or writes. A viewer that
    can act is a second actor on a board the daemon is already polling, and
    two writers on one queue is the bug this project has fixed twice.
  - **Never raises.** The daemon is writing these files while we read them, so
    a half-written record is normal, not exceptional. Every loader degrades to
    "nothing to show" rather than killing a long-running view.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: The lifecycle, in the order work moves through it — which is also the order
#: a board reads best in. `TaskState`'s own declaration order is arbitrary.
STATE_ORDER = (
    "running",
    "awaiting_peer",
    "approved",
    "pending",
    "completed",
    "failed",
    "rejected",
)


@dataclass(frozen=True)
class BoardTask:
    """One row of the board."""

    task_id: str
    state: str
    goal: str
    submitter: str
    source: str
    kind: str
    executor: str
    created: str
    peer_result: str = ""
    headline: str = ""  # what came of it, once it closed

    @property
    def delegated(self) -> bool:
        return bool(self.peer_result) or self.state == "awaiting_peer"

    @property
    def age(self) -> str:
        """How long since it was created, in the largest unit that fits."""
        return ago(self.created)


@dataclass
class Board:
    """The whole board, grouped the way it is read."""

    tasks: list[BoardTask] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    daemon_running: bool = False
    data_path: Path = Path()

    def by_state(self, state: str) -> list[BoardTask]:
        return [t for t in self.tasks if t.state == state]

    @property
    def in_flight(self) -> int:
        """Work this instance is actually spending capacity on right now.

        `awaiting_peer` is excluded on purpose: a parked task holds no
        execution slot, which is the whole reason the state exists.
        """
        return self.counts.get("running", 0)


def ago(timestamp: str) -> str:
    """'3m', '2h', '5d' — or '' when the timestamp is unusable."""
    if not timestamp:
        return ""
    try:
        when = datetime.fromisoformat(timestamp)
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (datetime.now(UTC) - when).total_seconds()
    if seconds < 0:
        return "now"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def _folders(data_path: Path) -> Path:
    return data_path / ".bbs" / "tasks"


def load_board(data_path: str | Path) -> Board:
    """Read the board straight off disk.

    Deliberately not through `BBS`: constructing one needs an agent identity
    and takes locks, and this is a viewer. Reading the JSON is the same data
    with none of the side effects.
    """
    root = Path(data_path)
    board = Board(data_path=root)
    folder = _folders(root)
    if not folder.is_dir():
        return board

    for state_dir in sorted(folder.iterdir()):
        if not state_dir.is_dir():
            continue
        for record in sorted(state_dir.glob("*.json")):
            task = _read_task(record)
            if task is not None:
                board.tasks.append(task)

    for task in board.tasks:
        board.counts[task.state] = board.counts.get(task.state, 0) + 1
    board.tasks.sort(key=_row_order)
    board.daemon_running = daemon_holds_lock(root)
    return board


def daemon_holds_lock(data_path: str | Path) -> bool:
    """Is a daemon actually running against this instance?

    The lock FILE outlives the process that held it — flock releases on exit,
    the file stays — so its existence means "a daemon ran here once", which is
    not the question. The authoritative test is the one the daemon itself
    uses: try to take the lock. If it can be taken, nobody holds it.

    Opened read-only on purpose. Opening for write would truncate the pid of a
    daemon that IS running, which is a viewer corrupting what it looked at.
    """
    path = Path(data_path) / "workspace" / "daemon.lock"
    if not path.is_file():
        return False
    try:
        import fcntl

        with path.open("r") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True  # somebody holds it exclusively — a live daemon
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except (OSError, ImportError):
        # No flock (Windows) or an unreadable lock: fall back to the weaker
        # signal rather than claiming to know.
        return path.is_file()


def _row_order(task: BoardTask) -> tuple[int, str]:
    try:
        rank = STATE_ORDER.index(task.state)
    except ValueError:
        rank = len(STATE_ORDER)
    # Newest first inside a state: what just happened is what is being watched.
    return (rank, _invert(task.created))


def _invert(text: str) -> str:
    """Sort a timestamp descending without a reverse pass."""
    return "".join(chr(0x10FFFD - ord(c)) if ord(c) < 0x10FFFD else c for c in text)


def _read_task(path: Path) -> BoardTask | None:
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        # The daemon writes these while we read them. A half-written record is
        # ordinary; skipping it and picking it up next refresh is correct.
        return None
    if not isinstance(raw, dict):
        return None
    return BoardTask(
        task_id=str(raw.get("task_id", path.stem)),
        state=str(raw.get("state", "")),
        goal=" ".join(str(raw.get("goal", "")).split()),
        submitter=str(raw.get("submitter_id", "")),
        source=str(raw.get("source", "")),
        kind=str(raw.get("kind", "")),
        executor=str(raw.get("executor", "")),
        created=str(raw.get("created_at", "")),
        peer_result=str(raw.get("peer_result", "")),
        headline=" ".join(str(raw.get("headline", "")).split()),
    )


@dataclass(frozen=True)
class Step:
    """One turn of a transcript, as the browser lists it."""

    index: int
    kind: str
    role: str
    tool: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        """The one line that stands for this step in the list."""
        if self.tool:
            return f"{self.tool}  {summarise(self.text)}"
        return summarise(self.text) or self.kind

    #: Steps whose text is prose the model wrote, and therefore markdown: it
    #: uses headings, lists and fenced code, and rendering it flat throws all
    #: of that away. Everything else is machine output and wants a code block.
    PROSE_KINDS = ("message", "thinking", "result")

    @property
    def detail(self) -> str:
        """The full body, pretty-printed when it is JSON.

        Tool calls arrive as a JSON blob on one line; read as-is they are a
        wall. Most of the value of a transcript browser is this one thing.
        """
        text = self.text
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text
        if isinstance(parsed, (dict, list)):
            return json.dumps(parsed, indent=2, sort_keys=True)
        return text

    @property
    def is_prose(self) -> bool:
        return self.kind in self.PROSE_KINDS

    @property
    def markdown(self) -> str:
        """The body as markdown source, ready to render.

        Prose passes through — it already IS markdown, and the model wrote it
        that way. Machine output is fenced instead, so JSON and diffs get a
        code block rather than being mangled by a markdown parser that reads
        `*` as emphasis and `#` as a heading.
        """
        heading = f"**{self.kind}**"
        if self.tool:
            heading += f" · `{self.tool}`"
        if self.role:
            heading += f" · {self.role}"

        if self.is_prose:
            return f"{heading}\n\n{self.text}"
        return f"{heading}\n\n{fence(self.detail, language=self.language)}"

    @property
    def language(self) -> str:
        """What to highlight the fenced body as."""
        try:
            json.loads(self.text)
        except (json.JSONDecodeError, TypeError):
            return "diff" if self.detail.lstrip().startswith(("diff --git", "---")) else ""
        return "json"


def fence(body: str, language: str = "") -> str:
    """Wrap `body` in a fence longer than any backtick run inside it.

    A tool result containing ``` would otherwise close the block early and
    spill the rest of the output into the document as markdown — which is how
    a diff full of backticks turns into headings and emphasis.
    """
    longest = 0
    run = 0
    for char in body:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    marker = "`" * max(3, longest + 1)
    return f"{marker}{language}\n{body}\n{marker}"


def summarise(text: str, width: int = 88) -> str:
    """One line, collapsed and clipped — a list row, not the content."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def load_steps(data_path: str | Path, task_id: str) -> list[Step]:
    """A task's transcript, as numbered steps.

    Goes through `runtime.audit`, which owns the on-disk shape, rather than
    reading the file here — the two would drift and the drift would be silent.
    """
    try:
        from lrd.runtime.audit import read_transcript_events

        events = read_transcript_events(data_path, task_id)
    except Exception:
        return []
    return [
        Step(
            index=i,
            kind=event.kind,
            role=event.role,
            tool=event.tool,
            text=event.text,
            meta=dict(event.meta or {}),
        )
        for i, event in enumerate(events, start=1)
    ]


def task_ids_with_transcripts(data_path: str | Path) -> list[str]:
    """Tasks that have something to read, newest first."""
    root = Path(data_path) / "workspace" / "transcripts"
    if not root.is_dir():
        return []
    return sorted((p.stem for p in root.glob("*.jsonl")), reverse=True)
