"""Where memory's lessons are kept: a hive.

Memory's model is memory v2's (`capabilities/memory.py`, docs/DESIGN.md
"Memory"): an index, one-line lessons with their sources in topic files under
`procedures/`, `world/` and `people/`, dreams that rewrite them under
admission, and the same text in every prompt. The lessons are stored in a
[Hive](https://github.com/CyrilPeponnet/hive) notebook, so a person reads and
corrects an instance's memory with Hive's tools (`hive --hive data/memory
list`, `hive serve`):

    memory/                              the hive: Hive's `index.md` marks it
      index.md                           Hive's bundle root
      MEMORY.md                          memory's index, a file of its own
      lessons/procedures/git/README.md   a topic: one v2 file's prose and layout
      lessons/procedures/git/<slug>.md   one item per lesson: its text, sources,
                                         `added` / `pin` / `seen`, its place
      procedures/git.md, world/...       the v2 files, rendered from the hive;
                                         never in git

Every run, executor and dream reads and edits the v2 files, so what was
measured on v2 is what runs: the files are the view, the hive the record.
Reads render them when the hive moved under them (a merged dream, a person's
`hive edit`); every commit reads them back into the hive, and so does the
first read after anyone edited them directly. A hand edit and a change in the
hive made before the next read are merged lesson by lesson; on the same
lesson the hand wins.

Items are written with Hive's frontmatter writer, not `hive.core.store.save`:
`save` rewrites `[[ref]]` short links in an item's text into Markdown links,
and a lesson's words must reach the prompt exactly as they were written.

A dream's worktree is written by a confined run and read and written here by
the daemon, unconfined: nothing in it is followed (`unsafe`), and every file
written here is a new one put in place by rename, never one opened by name.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hive.core import okf
from hive.core.frontmatter import load_node, save_node
from hive.core.store import Node, new_handle, now, write_index

from lrd.core import git

#: Where the lessons are kept, one folder (a Hive topic) per v2 file.
LESSONS = "lessons"
#: A topic's page in Hive.
PAGE = "README"
#: The rendered v2 files: on disk for executors and dreams, never in git.
VIEW = ("procedures", "world", "people")
#: LRD's fields on an item. Not Hive's `sources`: OKF owns that key and
#: rebuilds it from `evidence` on every write.
FILE, SOURCES, META, LAYOUT = "lrd-file", "lrd-sources", "lrd-meta", "lrd-layout"
#: On a topic's page: its lessons' addresses, in order. On the page, not on each
#: lesson: an order per lesson changed every later lesson when one was removed,
#: and a dream then conflicted with any `seen` bump in that topic.
ORDER = "lrd-order"
_STATE = "lrd-memory-view.json"  # in the worktree's own git directory


def is_hive(base: Path) -> bool:
    """True when the memory at `base` is kept in a hive: Hive's `index.md` is there."""
    path = base / okf.INDEX
    if not path.is_file():
        return False
    try:
        metadata, _ = load_node(path)
    except Exception:  # noqa: BLE001 - an index.md that is not Hive's
        return False
    return "okf_version" in metadata


# --- the v2 files, as topics -------------------------------------------------


SLOT = "␞"  # where a lesson goes in a topic's layout (␞: nothing a file says)


@dataclass
class Topic:
    """One v2 file: its layout (every line, a slot where each lesson goes) and its lessons in order.

    The layout gives the file back exactly as it was written, so a memory moved
    into a hive is, to the character, what runs were given before.
    """

    file: str
    layout: list[str] = field(default_factory=list)
    entries: list[Any] = field(default_factory=list)  # memory.Entry

    @property
    def prose(self) -> str:
        """What the file says besides its lessons and its heading: the topic's page in Hive."""
        lines = [line for line in self.layout if line != SLOT]
        if lines and lines[0].startswith("# "):
            lines = lines[1:]
        return "\n".join(lines).strip()


def parse_topic(file: str, text: str) -> Topic:
    """A v2 file as a topic. Lines that are entries are lessons; every line keeps its place."""
    from lrd.capabilities.memory import Entry, is_navigation

    topic = Topic(file)
    for number, raw in enumerate(text.splitlines(), start=1):
        entry = Entry.parse(raw, file, number)
        if entry is not None and not is_navigation(entry.text):
            topic.entries.append(entry)
            topic.layout.append(SLOT)
        else:
            topic.layout.append(raw)
    return topic


def render_topic(topic: Topic) -> str:
    """A topic as its v2 file: its layout with each lesson in its slot; lessons added since, at the end."""
    lessons = iter(topic.entries)
    layout = topic.layout or [f"# {Path(topic.file).stem}"]  # a topic only Hive knows: v2's shape
    lines: list[str] = []
    for line in layout:
        if line == SLOT:
            entry = next(lessons, None)
            if entry is not None:
                lines.append(entry.render())
        else:
            lines.append(line)
    lines += [entry.render() for entry in lessons]
    return "\n".join(lines) + "\n"


def _relaid(layout: list[str], prose: str) -> list[str]:
    """A layout whose prose was rewritten in Hive (the topic's page): heading, prose, lessons."""
    head = layout[:1] if layout and layout[0].startswith("# ") else []
    slots = [SLOT] * layout.count(SLOT)
    return head + ([""] if head and prose else []) + (prose.splitlines() + [""] if prose else []) + slots


# --- the hive ------------------------------------------------------------------


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-.") or "x"


@dataclass
class _Item:
    address: str
    metadata: dict[str, Any]
    content: str


def _items(base: Path) -> list[_Item]:
    """Every item under `lessons/`, read from the files (no cache: a write and the next read are
    often within one clock tick)."""
    found: list[_Item] = []
    folder = base / LESSONS
    if not folder.is_dir():
        return found
    for path in sorted(folder.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(base).parts) or not _plain(base, path):
            continue
        try:
            metadata, content = load_node(path)
        except Exception:  # noqa: BLE001 - one unreadable file must not hide the rest
            continue
        if str(metadata.get("type") or "").strip():
            found.append(_Item(path.relative_to(base).with_suffix("").as_posix(), metadata, content))
    return found


def _folder_of(address: str) -> str:
    return address.rsplit("/", 1)[0]


def _sources(metadata: dict[str, Any]) -> list[str]:
    """A lesson's sources: LRD's own key, else what Hive was told (`hive add --evidence`)."""
    if isinstance(metadata.get(SOURCES), list):
        return [str(s) for s in metadata[SOURCES]]
    said = metadata.get("sources")
    resources = [str(s.get("resource")) for s in said if isinstance(s, dict)] if isinstance(said, list) else []
    return [s.strip() for r in resources for s in r.split(";") if s.strip()]


def _is_page(item: _Item) -> bool:
    return item.address.endswith(f"/{PAGE}") and okf.KINDS.get(str(item.metadata.get("type") or "").lower()) == "topic"


def topics(base: Path) -> dict[str, Topic]:
    """Every topic the hive holds, by v2 file, with its lessons in order.

    A lesson a person added with `hive add` into a topic's folder belongs to
    that topic's file. A lesson Hive marks as replaced (`superseded_by`) is no
    longer one.
    """
    from lrd.capabilities.memory import Entry

    items = _items(base)
    pages = {_folder_of(i.address): i for i in items if _is_page(i) and i.metadata.get(FILE)}
    found: dict[str, Topic] = {}
    for page in pages.values():
        file = str(page.metadata[FILE])
        topic = found.setdefault(file, Topic(file))
        topic.layout = [str(line) for line in page.metadata.get(LAYOUT) or []]
        if topic.prose != page.content.strip():  # its page was edited in Hive
            topic.layout = _relaid(topic.layout, page.content.strip())
    ranks: dict[str, int] = {}
    for page in pages.values():
        listed = page.metadata.get(ORDER)
        for n, address in enumerate(listed if isinstance(listed, list) else []):
            ranks.setdefault(str(address), n)
    lessons: list[tuple[str, int, str, Any]] = []
    for item in items:
        if _is_page(item) or item.metadata.get("superseded_by"):
            continue
        home = pages.get(_folder_of(item.address))
        file = str(item.metadata.get(FILE) or (home.metadata[FILE] if home else ""))
        text = " ".join(item.content.split())
        if not file or not text:
            continue
        meta = {str(k): str(v) for k, v in (item.metadata.get(META) or {}).items()}
        written = item.metadata.get(ORDER)  # where the order was kept before it moved to the page
        rank = ranks.get(item.address, written if isinstance(written, int) else 1 << 30)  # added in Hive: last
        lessons.append((file, rank, item.address, Entry(text=text, file=file, sources=_sources(item.metadata), meta=meta)))
    for file, _, _, entry in sorted(lessons, key=lambda t: (t[0], t[1], t[2])):
        found.setdefault(file, Topic(file)).entries.append(entry)
    return found


def _plain(base: Path, path: Path) -> bool:
    """A regular file with one name, reached through no link: what a dream wrote is never followed."""
    here = path
    while here != base:
        if here.is_symlink():
            return False
        here = here.parent
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def unsafe(base: Path) -> str:
    """Why the tree at `base` must not be read or written by the daemon, or "".

    Anything but directories and regular files with one name: a link, a hard
    link to a file outside (a later write there would change memory after
    admission), a FIFO, a device. `.git` is git's, read through the trusted
    records (`core.git.locate`).
    """
    for here, dirs, names in os.walk(base, followlinks=False):
        for name in [*dirs, *names]:
            path = Path(here) / name
            if Path(here) == base and name == ".git":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            relative = path.relative_to(base).as_posix()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                return f"{relative} is not a plain file"
            if info.st_nlink != 1:
                return f"{relative} is a hard link"
        dirs[:] = [d for d in dirs if not (Path(here) == base and d == ".git")]
    return ""


def _view_names(base: Path) -> list[str]:
    """The v2 files on disk under `base` (the index excluded); links are not files of memory."""
    return sorted(
        p.relative_to(base).as_posix()
        for area in VIEW
        if (base / area).is_dir() and not (base / area).is_symlink()
        for p in (base / area).rglob("*.md")
        if _plain(base, p)
    )


def _write_item(base: Path, address: str, metadata: dict[str, Any], content: str, title: str, description: str) -> None:
    node = Node(address=address, title=title, content=content, description=description, metadata=metadata)
    path = base / f"{address}.md"
    _mkdirs(base, path.parent)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".lrd-", suffix=".tmp")
    os.close(handle)
    try:
        save_node(Path(temp), node.frontmatter(), content.rstrip() + "\n")
        Path(temp).replace(path)  # replaces a link at `path`, never follows one
    finally:
        Path(temp).unlink(missing_ok=True)


def _mkdirs(base: Path, folder: Path) -> None:
    """`folder` and its parents under `base`, refusing any that is a link."""
    here = base
    for part in folder.relative_to(base).parts:
        here = here / part
        if here.is_symlink():
            raise OSError(f"{here.relative_to(base)} is a link")
        here.mkdir(exist_ok=True)


def _free(base: Path, folder: str, text: str, taken: set[str]) -> str:
    words = "-".join(_slug(w) for w in text.split()[:6])[:48].strip("-.") or "lesson"
    if words.lower() == PAGE.lower():
        words = "lesson"
    stem = f"{folder}/{words}"
    address, n = stem, 2
    while address in taken or os.path.lexists(base / f"{address}.md"):
        address, n = f"{stem}-{n}", n + 1
    taken.add(address)
    return address


def _folder_for(file: str, pages: dict[str, str]) -> str:
    """The topic folder for a v2 file: `lessons/<file, lowercased>`, another if a file differing
    only in case has that one."""
    stem = f"{LESSONS}/" + "/".join(_slug(part) for part in file.removesuffix(".md").split("/"))
    folder, n = stem, 2
    while pages.get(folder, file) != file:
        folder, n = f"{stem}-{n}", n + 1
    return folder


def sync(base: Path, message: str, trigger: str = "operator") -> str:
    """Read the v2 files on disk into the hive and commit everything with `message`.

    A lesson is matched to its item by file and words: an unchanged one keeps
    its item, a changed count or source updates it, a new one gets an item, and
    one no longer in any file loses its item (git history keeps it). Returns
    the commit, or '' when nothing changed.
    """
    from lrd.capabilities.memory import Entry

    want = {name: parse_topic(name, (base / name).read_text()) for name in _view_names(base)}
    items = _items(base)
    taken = {i.address for i in items}
    pages: dict[str, _Item] = {}
    for item in items:
        if _is_page(item) and item.metadata.get(FILE):
            pages[str(item.metadata[FILE])] = item
    folders = {_folder_of(p.address): file for file, p in pages.items()}
    lessons: dict[tuple[str, str], list[_Item]] = {}
    for item in items:
        if _is_page(item) or item.metadata.get("superseded_by"):
            continue
        page_file = folders.get(_folder_of(item.address), "")
        file = str(item.metadata.get(FILE) or page_file)
        if file:
            lessons.setdefault((file, Entry(text=" ".join(item.content.split())).key), []).append(item)
    kept: set[str] = set()
    stamp = now()
    for file, topic in want.items():
        page = pages.get(file)
        if page is None:
            folder = _folder_for(file, folders)
            folders[folder] = file
            address = f"{folder}/{PAGE}"
            page = _Item(address, {"type": "Topic", "handle": new_handle(base, address), "created": stamp, FILE: file}, "")
        else:
            folder = _folder_of(page.address)
        order: list[str] = []
        for entry in topic.entries:
            fields = {FILE: file, SOURCES: list(entry.sources), META: dict(entry.meta)}
            evidence = "; ".join(entry.sources)
            match = lessons.get((file, entry.key))
            if match:
                item = match.pop(0)
                stale = ORDER in item.metadata  # written before the order moved to the page
                if stale or item.content.strip() != entry.text or any(item.metadata.get(k) != v for k, v in fields.items()):
                    item.metadata.pop(ORDER, None)
                    item.metadata.update(fields)
                    if evidence:
                        item.metadata["evidence"] = evidence
                    _write_item(base, item.address, item.metadata, entry.text, entry.text[:80], entry.text[:120])
            else:
                address = _free(base, folder, entry.text, taken)
                metadata = {
                    "type": "Note",
                    "handle": new_handle(base, address),
                    "created": stamp,
                    "by": okf.actor(trigger) if trigger else "lrd",
                    **fields,
                }
                if evidence:
                    metadata["evidence"] = evidence
                item = _Item(address, metadata, entry.text)
                _write_item(base, address, metadata, entry.text, entry.text[:80], entry.text[:120])
            kept.add(item.address)
            order.append(item.address)
        if (
            page.address not in taken
            or page.content.strip() != topic.prose
            or page.metadata.get(LAYOUT) != topic.layout
            or page.metadata.get(ORDER) != order
        ):
            page.metadata[LAYOUT] = topic.layout
            page.metadata[ORDER] = order
            _write_item(base, page.address, page.metadata, topic.prose, file, f"Memory: {file}")
            taken.add(page.address)
    for group in lessons.values():
        for item in group:
            if item.address not in kept:
                (base / f"{item.address}.md").unlink(missing_ok=True)
    for file, page in pages.items():
        if file not in want:
            (base / f"{page.address}.md").unlink(missing_ok=True)
    return git.commit(message, cwd=base)


def render(base: Path) -> None:
    """Write the v2 files from the hive, and remove any the hive no longer holds."""
    held = topics(base)
    for name in _view_names(base):
        if name not in held:
            (base / name).unlink()
    for name, topic in held.items():
        _write(base / name, render_topic(topic))
    _save_state(base)


def _write(path: Path, text: str) -> None:
    """Write a file so a reader sees the old text or the new one, never half of it.

    Through a new temporary file put in place by rename: nothing already
    there, a link included, is ever opened for writing.
    """
    if path.is_file() and not path.is_symlink() and path.read_text() == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".lrd-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as out:
            out.write(text)
        Path(temp).replace(path)
    finally:
        Path(temp).unlink(missing_ok=True)


# --- keeping the view and the hive in step -----------------------------------


def _git_dir(base: Path) -> Path:
    found = git._run_git("rev-parse", "--absolute-git-dir", cwd=base, check=False).stdout.strip()
    return Path(found) if found else base / ".git"


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()  # noqa: S324 - a change check, not security


def _on_disk(base: Path) -> dict[str, str]:
    return {name: _digest((base / name).read_text()) for name in _view_names(base)}


def _load_state(base: Path) -> dict[str, Any] | None:
    try:
        state: dict[str, Any] = json.loads((_git_dir(base) / _STATE).read_text())
        return state
    except (OSError, ValueError):
        return None


def _save_state(base: Path) -> None:
    """Remember the files as rendered: the common ancestor of the next hand edit and the hive."""
    rendered = {name: (base / name).read_text() for name in _view_names(base)}
    files = {name: _digest(text) for name, text in rendered.items()}
    state = {"head": git.head(base), "files": files, "rendered": rendered}
    (_git_dir(base) / _STATE).write_text(json.dumps(state))


@contextmanager
def _locked(base: Path) -> Iterator[None]:
    """LRD's memory lock, which every LRD writer takes.

    Not Hive's own (`hive.core.store.writer`): it lives at a predictable name
    in the system temp directory, which every confined run can write, so a
    run could hold it to stall memory or swap it for a link the daemon would
    truncate. A person's `hive` command racing a daemon commit fails on
    git's `index.lock` and is retried by hand.
    """
    from lrd.capabilities.memory import writer_in

    with writer_in(base):
        yield


def refresh(base: Path, message: str, trigger: str = "operator") -> str:
    """Bring the v2 files and the hive in step before anything reads them.

    Files edited since they were rendered (by a dream, by hand) go into the
    hive, committed with `message` and merged with whatever the hive took in
    meanwhile; then the files are rendered from it. Returns the commit, or ''.
    """
    with _locked(base):
        return _reconcile(base, message, trigger)


def commit(base: Path, message: str, trigger: str = "operator") -> str:
    """A memory commit: what was written to the files goes into the hive, merged; then they are rendered."""
    with _locked(base):
        return _reconcile(base, message, trigger, always=True)


def _reconcile(base: Path, message: str, trigger: str, always: bool = False) -> str:
    """The step both take, under the lock. Returns the commit made, or ''.

    Nothing at all in a tree with a link or a hard link in it (`unsafe`).
    Every file gone at once is a view wiped (`rm -r procedures`, `git clean
    -X`), rendered again rather than read as every lesson removed.
    """
    if unsafe(base):
        return ""
    state = _load_state(base)
    then = (state or {}).get("files", {})
    disk = _on_disk(base)
    wiped = bool(then) and not disk
    if wiped:
        then = {}
    edited = sorted(name for name in set(disk) | set(then) if disk.get(name) != then.get(name))
    made = ""
    if edited:
        if state is not None:  # files never rendered here are taken as they are
            _merge_view(base, state.get("rendered", {}), edited)
        made = sync(base, message, trigger)
    elif always:
        made = git.commit(message, cwd=base)  # the index alone, say
    if made or edited or wiped or state is None or state.get("head") != git.head(base):
        render(base)
    return made


def _merge_view(base: Path, rendered: dict[str, str], edited: list[str]) -> None:
    """Put the hive's present state in the files, with each hand edit applied on top.

    Three-way, lesson by lesson: what an edit changed is what differs between a
    file as it was rendered and as it is now; that change is applied to the hive
    as it is now, so whatever the hive took in meanwhile (a merged dream, a
    person's edit through Hive) is kept too.
    """
    held = topics(base)
    for name in _view_names(base):
        if name not in held and name not in edited:
            (base / name).unlink()
    for name, topic in held.items():
        if name not in edited:
            _write(base / name, render_topic(topic))
    for name in edited:
        then = parse_topic(name, rendered.get(name, ""))
        path = base / name
        now_ = parse_topic(name, path.read_text()) if path.exists() else None
        merged = _three_way(then, now_, held.get(name))
        if merged is None:
            path.unlink(missing_ok=True)
        else:
            _write(path, render_topic(merged))


def _three_way(then: Topic, now_: Topic | None, hive: Topic | None) -> Topic | None:
    """A topic with the hand edit (`then` → `now_`) applied to `hive`; None if nothing is left of it.

    Lessons are counted, not just matched: one written twice on purpose
    (`--force`) stays twice. The hive keeps its count plus what the hand
    added or removed; a lesson both sides added on their own is there once.
    """
    before, after = _by_key(then.entries), _by_key(now_.entries if now_ is not None else [])
    lessons = list(hive.entries) if hive else []
    drop: set[int] = set()
    extra = []
    for key in dict.fromkeys([*before, *after]):
        was, put = before.get(key, []), after.get(key, [])
        spots = [i for i, e in enumerate(lessons) if e.key == key]
        for j in range(min(len(was), len(put), len(spots))):
            if (put[j].text, put[j].sources, put[j].meta) != (was[j].text, was[j].sources, was[j].meta):
                lessons[spots[j]] = put[j]  # changed by hand: for that lesson, the hand wins
        want = max(len(spots), len(put)) if not was else len(spots) + len(put) - len(was)
        if want > len(spots):
            extra += put[len(put) - (want - len(spots)) :]
        elif want < len(spots):
            drop.update(spots[max(want, 0) :])
    lessons = [e for i, e in enumerate(lessons) if i not in drop] + extra
    layout = hive.layout if hive else []
    if now_ is not None and (now_.prose != then.prose or not layout):
        layout = now_.layout
    if now_ is None and not lessons:
        return None
    return Topic(then.file, layout, lessons)


def _by_key(entries: list[Any]) -> dict[str, list[Any]]:
    found: dict[str, list[Any]] = {}
    for entry in entries:
        found.setdefault(entry.key, []).append(entry)
    return found


def size(base: Path) -> int:
    """Characters of memory as runs see it: the index and the v2 files, as v2 counted them."""
    index = base / "MEMORY.md"
    total = len(index.read_text()) if index.exists() else 0
    return total + sum(len((base / name).read_text()) for name in _view_names(base))


def migrate(base: Path, message: str) -> dict[str, int]:
    """Keep a memory in a hive from now on: its files become the view of the same lessons.

    One commit: Hive's `index.md`, the topics and lessons as items, and the
    v2 files leaving git (they stay on disk, rendered from the hive). The
    caller keeps the view out of git (`memory.ignore_strays`).
    """
    with _locked(base):
        names = _view_names(base)
        write_index(base)
        for area in VIEW:
            git._run_git("rm", "-r", "-q", "--cached", "--ignore-unmatch", area, cwd=base, check=False)
        held = {name: parse_topic(name, (base / name).read_text()) for name in names}
        counts = {"topics": len(held), "lessons": sum(len(t.entries) for t in held.values())}
        sync(base, message.replace("{counts}", f"{counts['topics']} topics, {counts['lessons']} lessons"))
        render(base)
    return counts
