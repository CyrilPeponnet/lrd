"""Memory: an index, and one-line lessons with their sources, in git.

The layout follows the Agent Memory Repo standard (cognition.com/agent-memory-repo)
where LRD's measurements agree with it (docs/DESIGN.md, "Memory"):

    memory/
      MEMORY.md              the index — always loaded, hard budget
      procedures/<topic>.md  how to do things here; shareable with the fleet
      world/<topic>.md       facts about this instance's world; local
      people/<id>/...        a person's preferences

An entry is one line — ``- <lesson> [source: task:<id>; added: 2026-10-06]`` —
and files link to each other with ``[[procedures/git]]``. There are no events
(run history is the run log and the transcripts), no node types, no
frontmatter and no hot flag: "always loaded" means "in MEMORY.md".

What replaced the old map, and why: it listed every node in every prompt,
capped at 8,000 characters, and on two lab instances it was mostly one event
line per run — 194 events against 16 lessons on one, 413 against 11 on the
other. Prefill is the cost (input ran ~37x output), so that was the most
expensive text LRD sent.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from lrd.core import git
from lrd.core.keywords import extract_keywords, jaccard_similarity
from lrd.core.result import Result

INDEX = "MEMORY.md"
#: The index is in every prompt for every task, so it has a hard ceiling.
INDEX_BUDGET = 2000
#: Goal-relevant entries added to a prompt beside the index.
RETRIEVE_BUDGET = 1500
#: Top-level folders. `procedures/` is what the fleet may share.
AREAS = ("procedures", "world", "people")
SHAREABLE = "procedures"
EMPTY_INDEX = "# Memory\n\n## Index\n"

#: How alike two entries must be before the second is the first reworded.
#: Measured over four instances' memories (2026-10-02): every pair in the
#: 0.30-0.40 keyword-Jaccard band was the same fact reworded, and distinct
#: lessons scored 0.08 at most.
DUPLICATE_SIMILARITY = 0.3

_META = re.compile(r"\s*\[(?!\[)((?:[a-z_]+:\s*[^\[\]]*?;?\s*)+)\]\s*$")
_LINK = re.compile(r"\[\[([^\[\]]+)\]\]")


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@dataclass
class Entry:
    """One lesson: a bullet line, its metadata, and where it lives."""

    text: str
    file: str = INDEX  # repo-relative path, e.g. 'procedures/git.md'
    sources: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)  # added, pin, seen, ...
    line: int = 0

    @property
    def pinned(self) -> bool:
        return self.meta.get("pin", "").lower() == "true"

    @property
    def key(self) -> str:
        """Identity for usage and comparison: the lesson's words, normalised."""
        return " ".join(_LINK.sub(r"\1", self.text).lower().split())

    def render(self) -> str:
        parts = [f"source: {s}" for s in self.sources]
        parts += [f"{k}: {v}" for k, v in self.meta.items()]
        return f"- {self.text}" + (f" [{'; '.join(parts)}]" if parts else "")

    @classmethod
    def parse(cls, raw: str, file: str = INDEX, line: int = 0) -> Entry | None:
        """A bullet line as an entry, or None for anything that is not one."""
        stripped = raw.strip()
        if not stripped.startswith(("- ", "* ")):
            return None
        body = stripped[2:].strip()
        sources: list[str] = []
        meta: dict[str, str] = {}
        # Metadata groups at the end of the line; several may follow each other
        while True:
            match = _META.search(body)
            if not match:
                break
            group: list[str] = []
            for pair in match.group(1).split(";"):
                key, sep, value = pair.partition(":")
                key, value = key.strip(), value.strip()
                if not sep or not key:
                    continue
                if key == "source":
                    group.append(value)
                else:
                    meta.setdefault(key, value)
            sources = group + sources  # groups are read from the end
            body = body[: match.start()].rstrip()
        if not body:
            return None
        return cls(text=body, file=file, sources=sources, meta=meta, line=line)


#: The instance repo branch memory lives on (`core/instance_repo.py`).
BRANCH = "memory"


def root(data_path: str | Path) -> Path:
    return Path(data_path) / "memory"


# Reading takes the memory directory itself (`*_in`) so a dream's worktree
# can be checked exactly as main is; the plain forms take the instance.


def files_in(base: Path) -> list[Path]:
    """Memory's files under `base`: the index, then everything in an area, by path.

    Only those. A dream runs in a memory worktree, and an executor leaves its
    own files in its work directory — pi once wrote its context file there —
    which are not memory and must not fail a dream's admission.
    """
    if not base.exists():
        return []
    index = base / INDEX
    found = sorted(
        p for area in AREAS if (base / area).is_dir() for p in (base / area).rglob("*.md")
    )
    return ([index] if index.exists() else []) + found


def files(data_path: str | Path) -> list[Path]:
    return files_in(root(data_path))


def address(path: Path, data_path: str | Path) -> str:
    return path.relative_to(root(data_path)).as_posix()


def read_index(data_path: str | Path) -> str:
    return index_in(root(data_path))


def index_in(base: Path) -> str:
    path = base / INDEX
    return path.read_text() if path.exists() else ""


def is_navigation(text: str) -> bool:
    """A line that opens with a link is navigation, not a lesson.

    `- [[procedures/git]]` and `- [[procedures/git]] — branching and rebases`
    both point at a file; neither is a lesson, so neither needs a source. A
    dream wrote the second form — the Agent Memory Repo standard's index
    style — and was refused for it until this said so.
    """
    return text.lstrip().startswith("[[")


def entries_in(base: Path) -> list[Entry]:
    """Every entry under `base`, with its file and line."""
    found: list[Entry] = []
    for path in files_in(base):
        name = path.relative_to(base).as_posix()
        try:
            text = path.read_text()
        except OSError:
            continue
        for number, raw in enumerate(text.splitlines(), start=1):
            entry = Entry.parse(raw, name, number)
            if entry is not None and not is_navigation(entry.text):
                found.append(entry)
    return found


def entries(data_path: str | Path) -> list[Entry]:
    """Every entry in memory, with its file and line."""
    return entries_in(root(data_path))


def links_in(base: Path) -> dict[str, list[str]]:
    """File → the files it links to, as `[[path]]` targets."""
    out: dict[str, list[str]] = {}
    for path in files_in(base):
        try:
            out[path.relative_to(base).as_posix()] = _LINK.findall(path.read_text())
        except OSError:
            continue
    return out


def links(data_path: str | Path) -> dict[str, list[str]]:
    return links_in(root(data_path))


def backlinks(data_path: str | Path, name: str) -> list[str]:
    """Files that link to `name`."""
    wanted = _target(name[:-3] if name.endswith(".md") else name)
    return [
        src for src, targets in links(data_path).items() if wanted in {_target(t) for t in targets}
    ]


def _target(link: str) -> str:
    """A `[[path]]` target as a file address: `.md` is implied when omitted."""
    return link if Path(link).suffix else f"{link}.md"


def problems_in(base: Path) -> list[str]:
    """Everything wrong with the shape of the memory at `base`. Empty is healthy.

    The checks a dream must pass before it merges, and what `lrd memory check`
    reports: the index within budget, every link resolving, every file
    reachable from the index, every entry with a source.
    """
    found: list[str] = []
    index_path = base / INDEX
    index = index_path.read_text() if index_path.exists() else ""
    if len(index) > INDEX_BUDGET:
        found.append(f"{INDEX} is {len(index)} characters; the budget is {INDEX_BUDGET}")
    graph = links_in(base)
    present = set(graph)
    for name, targets in graph.items():
        for link in targets:
            if _target(link) not in present and not (base / link).exists():
                found.append(f"{name} links to [[{link}]], which does not exist")
    linked_from_index = {_target(t) for t in graph.get(INDEX, [])}
    for name in sorted(present - {INDEX}):
        if name not in linked_from_index:
            found.append(f"{name} is not linked from {INDEX}")
    for entry in entries_in(base):
        if not entry.sources:
            found.append(f"{entry.file}:{entry.line} has no source: {entry.text[:60]}")
    return found


def problems(data_path: str | Path) -> list[str]:
    return problems_in(root(data_path))


def search_in(base: Path, query: str, limit: int = 20) -> list[tuple[Entry, float]]:
    """Entries under `base` by keyword similarity to `query`, best first."""
    wanted = extract_keywords(query)
    if not wanted:
        return []
    scored = []
    for entry in entries_in(base):
        score = jaccard_similarity(wanted, extract_keywords(entry.text))
        if score > 0:
            scored.append((entry, score))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]


def search(data_path: str | Path, query: str, limit: int = 20) -> list[tuple[Entry, float]]:
    """Entries by keyword similarity to `query`, best first."""
    return search_in(root(data_path), query, limit)


def retrieve(data_path: str | Path, goal: str, budget: int = RETRIEVE_BUDGET) -> list[Entry]:
    """The entries most relevant to a goal, within `budget` characters."""
    return retrieve_in(root(data_path), goal, budget)


def retrieve_in(base: Path, goal: str, budget: int = RETRIEVE_BUDGET) -> list[Entry]:
    """The entries under `base` most relevant to a goal, within `budget` characters.

    Entries already in the index are skipped: the index is in the prompt.
    """
    chosen: list[Entry] = []
    used = 0
    for entry, _score in search_in(base, goal, limit=50):
        if entry.file == INDEX:
            continue
        cost = len(entry.text) + len(entry.file) + 8
        if used + cost > budget:
            continue
        chosen.append(entry)
        used += cost
    return chosen


def find_duplicate(data_path: str | Path, text: str) -> tuple[Entry, float] | None:
    """An entry that already says this, if there is one."""
    wanted = extract_keywords(text)
    if not wanted:
        return None
    best: tuple[Entry, float] | None = None
    for entry in entries(data_path):
        score = jaccard_similarity(wanted, extract_keywords(entry.text))
        if score >= DUPLICATE_SIMILARITY and (best is None or score > best[1]):
            best = (entry, score)
    return best


_READ_FILE = re.compile(r"memory/((?:" + "|".join(AREAS) + r")/[\w./-]+?\.md|MEMORY\.md)")
_READ_CLI = re.compile(r"lrd memory (show|search)\s+(?:--\S+\s+)*['\"]?([^'\"\n|;&]+)")


def reads_in(calls: list[str]) -> dict[str, list[str]]:
    """What a run looked at in memory, from the text of its tool calls.

    Returns ``{"read": [file, ...], "searched": [query, ...]}``: files opened
    by path or through `lrd memory show`, and searches run. Approximate on
    purpose — it is a usage signal for dreaming, not an access log.
    """
    read: list[str] = []
    searched: list[str] = []
    for text in calls:
        read += _READ_FILE.findall(text)
        for verb, argument in _READ_CLI.findall(text):
            argument = argument.strip()
            if verb == "show":
                read.append(argument if argument.endswith(".md") else f"{argument}.md")
            else:
                searched.append(argument)
    return {"read": sorted(set(read)), "searched": sorted(set(searched))}


# --- writing ---------------------------------------------------------------

_writer_lock = threading.RLock()
_writer_depth = 0


@contextmanager
def memory_writer(data_path: str | Path, timeout: float = 30.0) -> Iterator[None]:
    """Serialize a memory write across threads *and* processes.

    The daemon's asyncio lock only orders its own writers; `lrd memory add`
    runs in another process, and concurrent `git commit` fails on
    `index.lock`. The lock file lives in the ephemeral workspace.
    """
    global _writer_depth
    with _writer_lock:
        handle = None
        if _writer_depth == 0 and fcntl is not None:
            lock_dir = Path(data_path) / "workspace"
            lock_dir.mkdir(parents=True, exist_ok=True)
            handle = (lock_dir / "memory-writer.lock").open("w")  # noqa: SIM115
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        handle.close()
                        handle = None  # proceed unlocked rather than hang
                        break
                    time.sleep(0.05)
        _writer_depth += 1
        try:
            yield
        finally:
            _writer_depth -= 1
            if handle is not None:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()


def format_memory_commit(
    commit_type: str,
    summary: str,
    trigger: str = "operator",
    evidence: str = "none",
    files_touched: list[str] | None = None,
) -> str:
    """A memory commit message: `<type>: <summary>`, then Trigger and Evidence."""
    message = f"{commit_type}: {summary[:50]}\n\nTrigger: {trigger}\nEvidence: {evidence[:200]}"
    if files_touched:
        message += f"\nFiles: {', '.join(files_touched)}"
    return message


def ensure_repo(data_path: str | Path) -> Path:
    """The memory worktree (`memory` branch), created with an empty index if missing."""
    from lrd.core import instance_repo

    base = instance_repo.attach(data_path, "memory", BRANCH)
    ignore_strays(base)
    index = base / INDEX
    if not index.exists():
        index.write_text(EMPTY_INDEX)
    return base


#: Top-level markdown that is not the index is never memory — it is what an
#: executor left in its work directory. Ignored so a dream cannot commit it.
STRAY_PATTERNS = ("/*.md", f"!/{INDEX}")


def ignore_strays(base: Path) -> None:
    """Keep executor scratch files out of memory's history.

    A standalone repo uses `.git/info/exclude`. A worktree cannot: its
    exclude file is shared with the harness branch, where `/*.md` would hide
    the instance's README. It gets a tracked `.gitignore` instead.
    """
    if (base / ".git").is_file():
        exclude = base / ".gitignore"
    elif (base / ".git").is_dir():
        exclude = base / ".git" / "info" / "exclude"
    else:
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    missing = [p for p in STRAY_PATTERNS if p not in text.splitlines()]
    if missing:
        exclude.write_text(text.rstrip("\n") + ("\n" if text else "") + "\n".join(missing) + "\n")


def _commit(data_path: str | Path, message: str) -> str:
    base = root(data_path)
    return git.commit(message, cwd=base)


#: A memory file's name: the index, or `<area>/<topic>[/<topic>...].md`.
#: Never `..`, never absolute: the name is joined to memory's root.
_FILE_NAME = re.compile(
    rf"{re.escape(INDEX)}|(?:{'|'.join(AREAS)})(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)+\.md"
)

#: Set in a confined executor's environment (`engine.base.CONFINED`).
CONFINED = "LRD_CONFINED"

#: The longest lesson a confined run may ask for.
SPOOL_LIMIT = 1000


def spool_dir(data_path: str | Path) -> Path:
    return Path(data_path) / "workspace" / "memory-spool"


def _spool(
    data_path: str | Path, text: str, file: str, source: str, pin: bool, force: bool
) -> Result[Entry]:
    """A confined run's `lrd memory add`: a request, applied by the daemon.

    Memory is not writable inside the sandbox: a run that could edit it could
    drop a pinned entry or write anything at all, past the checks a dream must
    pass. What it may do is ask for one entry, which the daemon records with
    `add_entry`'s own checks (`apply_spool`).
    """
    import json
    import uuid

    if len(text) > SPOOL_LIMIT:
        return Result.fail(f"an entry is one line; this is {len(text)} characters")
    directory = spool_dir(data_path)
    directory.mkdir(parents=True, exist_ok=True)
    request = {"text": text, "file": file, "source": source, "pin": pin, "force": force}
    (directory / f"{uuid.uuid4().hex}.json").write_text(json.dumps(request))
    entry = Entry(text=text, file=file, sources=[source], meta={"added": today(), "spooled": "true"})
    if pin:
        entry.meta["pin"] = "true"
    return Result.ok(entry)


def apply_spool(data_path: str | Path) -> int:
    """Record what confined runs asked for (`_spool`); how many were recorded.

    Each request goes through `add_entry` as if typed here: its name, area,
    budget and duplicate check apply, and its source is a task's whatever
    the request says. Anything else is dropped.

    The spool is the task's to write, so nothing in it is followed: not the
    directory if it became a link (a run that pointed it at the keys would
    have the daemon delete them), not a request that is a link or a FIFO.
    """
    import json
    import stat

    directory = spool_dir(data_path)
    try:
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    except OSError:
        if directory.is_symlink():
            directory.unlink()  # the link, never what it points at
        return 0
    requests = []
    try:
        for name in sorted(os.listdir(folder)):  # noqa: PTH208 (by descriptor)
            raw = None
            try:
                handle = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
                )
                try:
                    info = os.fstat(handle)
                    if stat.S_ISREG(info.st_mode) and info.st_size <= 4 * SPOOL_LIMIT:
                        raw = json.loads(os.read(handle, 4 * SPOOL_LIMIT + 1))
                finally:
                    os.close(handle)
            except (OSError, ValueError):
                raw = None
            try:
                os.unlink(name, dir_fd=folder)
            except (IsADirectoryError, PermissionError):
                import shutil

                shutil.rmtree(name, dir_fd=folder, ignore_errors=True)
            except OSError:
                pass
            if isinstance(raw, dict) and name.endswith(".json"):
                requests.append(raw)
    finally:
        os.close(folder)
    recorded = 0
    for raw in requests:
        text, source = str(raw.get("text", "")), str(raw.get("source", ""))
        if len(text) > SPOOL_LIMIT:
            continue
        added = add_entry(
            data_path,
            text,
            file=str(raw.get("file", INDEX)),
            source=source if source.startswith("task:") else "task:unknown",
            pin=raw.get("pin") is True,
            force=raw.get("force") is True,
        )
        recorded += added.success
    return recorded


def commit_pending(data_path: str | Path) -> Result[str]:
    """Record what confined runs asked for, then commit anything left
    uncommitted in memory. `ok("")` if nothing was."""
    apply_spool(data_path)
    with memory_writer(data_path):
        return _commit_dirty(data_path)


def _commit_dirty(data_path: str | Path) -> Result[str]:
    import subprocess

    base = root(data_path)
    if not (base / ".git").exists():
        return Result.ok("")
    status = git._run_git("status", "--porcelain", "--untracked-files=all", cwd=base, check=False)
    if status.returncode != 0:
        return Result.fail(status.stderr.strip())
    if not status.stdout.strip():
        return Result.ok("")
    files = sorted(
        {line[3:].split(" -> ")[-1].strip() for line in status.stdout.splitlines() if line.strip()}
    )
    try:
        return Result.ok(
            git.commit(
                format_memory_commit(
                    "learn",
                    "left uncommitted",
                    trigger="daemon",
                    files_touched=files[:10],
                ),
                cwd=base,
            )
        )
    except subprocess.CalledProcessError as error:
        return Result.fail(str(error.stderr or error).strip())


def _link_into_index(data_path: str | Path, name: str) -> None:
    """Make sure the index links to `name`, so every file stays reachable."""
    if name == INDEX:
        return
    index = root(data_path) / INDEX
    text = index.read_text() if index.exists() else EMPTY_INDEX
    target = name[:-3] if name.endswith(".md") else name
    if f"[[{target}]]" in text or f"[[{name}]]" in text:
        return
    if "## Index" not in text:
        text = text.rstrip() + "\n\n## Index\n"
    index.write_text(text.rstrip() + f"\n- [[{target}]]\n")


def add_entry(
    data_path: str | Path,
    text: str,
    file: str = INDEX,
    source: str = "operator",
    pin: bool = False,
    force: bool = False,
) -> Result[Entry]:
    """Record one lesson, or strengthen the entry that already holds it.

    A fact re-learned is not a second entry: the existing one gains the new
    source and its `seen` count goes up. `force` writes it anyway, for a fact
    that only looks like an old one.
    """
    text = " ".join(text.split())
    if not text:
        return Result.fail("an entry needs words")
    if not file.endswith(".md"):
        file = f"{file}.md"
    if file != INDEX and file.split("/")[0] not in AREAS:
        return Result.fail(f"{file}: memory files live under {', '.join(AREAS)}/ or in {INDEX}")
    if not _FILE_NAME.fullmatch(file):
        return Result.fail(f"{file}: a memory file is named <area>/<topic>, in letters and digits")
    if os.environ.get(CONFINED):
        return _spool(data_path, text, file, source, pin, force)
    base = ensure_repo(data_path)
    with memory_writer(data_path):
        duplicate = None if force else find_duplicate(data_path, text)
        if duplicate is not None:
            held, _score = duplicate
            if source not in held.sources:
                held.sources.append(source)
            held.meta["seen"] = str(int(held.meta.get("seen", "1")) + 1)
            _replace_line(base / held.file, held.line, held.render())
            _commit(
                data_path,
                format_memory_commit(
                    "learn", f"{held.text[:40]} (again)", trigger=source, files_touched=[held.file]
                ),
            )
            return Result.ok(held)
        entry = Entry(text=text, file=file, sources=[source], meta={"added": today()})
        if pin:
            entry.meta["pin"] = "true"
        path = base / file
        if any(p.is_symlink() for p in (path, *path.parents) if base in (p, *p.parents)):
            return Result.fail(f"{file}: a link; memory files are files")
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text() if path.exists() else f"# {Path(file).stem}\n\n"
        path.write_text(existing.rstrip() + "\n" + entry.render() + "\n")
        _link_into_index(data_path, file)
        if file == INDEX and len(read_index(data_path)) > INDEX_BUDGET:
            git._run_git("checkout", "--", INDEX, cwd=base, check=False)
            return Result.fail(
                f"{INDEX} would exceed its {INDEX_BUDGET}-character budget; put this in a file"
            )
        _commit(
            data_path,
            format_memory_commit("learn", text[:40], trigger=source, files_touched=[file]),
        )
        return Result.ok(entry)


def remove_entry(data_path: str | Path, file: str, text: str, reason: str) -> Result[Entry]:
    """Remove the entry in `file` whose words match `text`."""
    if os.environ.get(CONFINED):
        return Result.fail("a confined run cannot remove memory; dreaming forgets what no run uses")
    if not file.endswith(".md"):
        file = f"{file}.md"
    wanted = " ".join(text.lower().split())
    with memory_writer(data_path):
        for entry in entries(data_path):
            if entry.file == file and wanted in entry.key:
                _replace_line(root(data_path) / file, entry.line, None)
                _commit(
                    data_path,
                    format_memory_commit(
                        "forget", entry.text[:40], evidence=reason, files_touched=[file]
                    ),
                )
                return Result.ok(entry)
    return Result.fail(f"no entry in {file} matching {text!r}")


def _replace_line(path: Path, number: int, new: str | None) -> None:
    lines = path.read_text().splitlines()
    if new is None:
        del lines[number - 1]
    else:
        lines[number - 1] = new
    path.write_text("\n".join(lines) + "\n")


# --- fleet -----------------------------------------------------------------


def shared_files(data_path: str | Path) -> dict[str, str]:
    """`procedures/` files, as address → content: what this instance offers peers."""
    out: dict[str, str] = {}
    for path in files(data_path):
        name = address(path, data_path)
        if name.startswith(f"{SHAREABLE}/"):
            try:
                out[name] = path.read_text()
            except OSError:
                continue
    return out


def adopt_file(data_path: str | Path, origin: str, name: str, content: str) -> Result[str]:
    """Take a peer's procedures file into `procedures/from-<origin>/`, attributed.

    Every entry is re-sourced to the peer, so a peer later found to be wrong
    can be traced through everything it contributed. An existing adopted file
    of the same name is refused, never overwritten.
    """
    stem = Path(name).name
    target = f"{SHAREABLE}/from-{origin}/{stem}"
    path = ensure_repo(data_path) / target
    if path.exists():
        return Result.fail(f"already adopted {target}")
    out = []
    for raw in content.splitlines():
        entry = Entry.parse(raw, target)
        if entry is None:
            out.append(raw)
            continue
        entry.sources = [f"peer:{origin}"] + [s for s in entry.sources if s != f"peer:{origin}"]
        out.append(entry.render())
    with memory_writer(data_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out).rstrip() + "\n")
        _link_into_index(data_path, target)
        _commit(
            data_path,
            format_memory_commit(
                "adopt", f"{stem} from {origin}", trigger=f"peer:{origin}", files_touched=[target]
            ),
        )
    return Result.ok(target)


# --- migration from the node format -----------------------------------------


def migrate_legacy(data_path: str | Path) -> Result[dict[str, int]]:
    """Convert a node-format memory (entities/, patterns/, events/) once.

    Patterns become `procedures/<id>.md`, entities `world/<id>.md`, each opened
    by its description as a sourced entry and followed by its body. Events are
    dropped — they are run history, which the run log and transcripts already
    hold, and git history keeps them. Hot nodes' descriptions go into the
    index. Committed as one change.
    """
    from lrd.core.frontmatter import load_node

    base = root(data_path)
    legacy = [d for d in ("entities", "patterns", "events") if (base / d).is_dir()]
    if not legacy:
        return Result.fail("no node-format memory to migrate")
    counts = {"procedures": 0, "world": 0, "events_dropped": 0, "hot": 0}
    hot_lines: list[str] = []
    stamp = today()
    with memory_writer(data_path):
        for kind, area in (("patterns", "procedures"), ("entities", "world")):
            for path in sorted((base / kind).rglob("*.md")):
                try:
                    meta, body = load_node(path)
                except Exception:
                    continue
                node_id = str(meta.get("id") or path.stem)
                title = str(meta.get("title") or node_id)
                lesson = " ".join(str(meta.get("description") or title).split())
                origin = str(meta.get("origin") or "")
                source = f"peer:{origin}" if origin else "migrated:v1"
                entry = Entry(text=lesson, sources=[source], meta={"added": stamp})
                target = base / area / f"{node_id}.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"# {title}\n\n{entry.render()}\n\n{body.strip()}\n")
                counts[area] += 1
                if meta.get("hot"):
                    hot_lines.append(
                        Entry(text=lesson, sources=[source], meta={"added": stamp}).render()
                    )
                    counts["hot"] += 1
        counts["events_dropped"] = (
            sum(1 for _ in (base / "events").rglob("*.md")) if (base / "events").is_dir() else 0
        )
        for name in legacy:
            git._run_git("rm", "-r", "-q", "--cached", name, cwd=base, check=False)
            import shutil

            shutil.rmtree(base / name, ignore_errors=True)
        names = [address(p, data_path) for p in files(data_path) if p.name != INDEX]
        index = ["# Memory", ""] + hot_lines + ["", "## Index"]
        index += [f"- [[{n[:-3]}]]" for n in names]
        (base / INDEX).write_text("\n".join(index).replace("\n\n\n", "\n\n") + "\n")
        git._run_git("add", "-A", cwd=base, check=False)
        _commit(
            data_path,
            format_memory_commit(
                "migrate",
                "node format to memory v2",
                evidence=f"{counts['procedures']} procedures, {counts['world']} world, "
                f"{counts['events_dropped']} events dropped",
            ),
        )
    return Result.ok(counts)
