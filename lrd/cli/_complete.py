"""Dynamic completions: the values only this instance knows.

Command *names* complete for free — the registry is the vocabulary, so a new
command is completable the moment it exists. What still has to be written is
completion for the values: a task id, a peer, a skill, an experiment.

Three rules hold for everything here, because a completer runs on every press
of TAB in an interactive shell:

  - **Never raise.** A completer that throws makes the shell print a traceback
    over the user's half-typed command line. Every one of these swallows
    everything and returns nothing, which degrades to no suggestions.
  - **Never be slow.** These read a directory or a file. Nothing here may make
    a network call, take a lock, or start a daemon.
  - **Never print.** Diagnostics on stdout are parsed by the shell as
    completion candidates; on stderr they scribble over the prompt.

Completers are attached where the argument is declared —
``arg("task_id", completer=task_ids)`` — so the suggestion lives next to the
thing it suggests for, rather than in a table that drifts.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def _data_path(parsed_args: Any = None) -> Path:
    """The instance being completed against.

    An explicit `--data-path` on the line wins, because that is what the
    command is about to run against; otherwise the environment, which is what
    an executor inside a task sees.
    """
    explicit = getattr(parsed_args, "data_path", None)
    return Path(explicit or os.environ.get("LRD_DATA_PATH", "data"))


def _safe(fn: Any) -> Any:
    """Wrap a completer so it can only ever return suggestions or nothing."""

    def guarded(prefix: str = "", parsed_args: Any = None, **_: Any) -> list[str]:
        # The wrapper owns prefix filtering, so a completer only has to say
        # what exists — one less thing for each of them to get subtly wrong.
        try:
            values = list(fn(parsed_args))
        except Exception:
            return []
        return sorted({v for v in values if v and v.startswith(prefix)})

    guarded.__name__ = getattr(fn, "__name__", "completer")
    guarded.__doc__ = fn.__doc__
    return guarded


def _stems(directory: Path, suffix: str = ".json") -> Iterable[str]:
    if not directory.is_dir():
        return []
    return [p.stem for p in directory.iterdir() if p.suffix == suffix]


@_safe
def task_ids(parsed_args: Any) -> Iterable[str]:
    """Task ids on this instance's board, across every state folder."""
    board = _data_path(parsed_args) / ".bbs" / "tasks"
    out: list[str] = []
    for folder in ("pending", "approved", "running", "completed"):
        out.extend(_stems(board / folder))
    return out


@_safe
def pending_task_ids(parsed_args: Any) -> Iterable[str]:
    """Only what can still be approved or rejected.

    Offering a completed task to `approve` is a suggestion that cannot work,
    and a completion that leads to an error is worse than none.
    """
    return _stems(_data_path(parsed_args) / ".bbs" / "tasks" / "pending")


@_safe
def peer_ids(parsed_args: Any) -> Iterable[str]:
    """Peers already fetched into the local fleet repo.

    Read from refs in the local object store, never from the remote: a
    completer that fetches would put a network round trip behind the TAB key.
    So this offers what the last `lrd fleet sync` brought in, which is also
    what the commands being completed will act on.
    """
    repo = _data_path(parsed_args) / "workspace" / "fleet" / "repo.git"
    refs = repo / "refs" / "fleet"
    if not refs.is_dir():
        # Refs may be packed rather than loose, in which case they are lines
        # in one file. Both layouts are normal; a fresh clone tends to pack.
        packed = repo / "packed-refs"
        if not packed.is_file():
            return []
        return [
            line.split("refs/fleet/", 1)[1].strip()
            for line in packed.read_text().splitlines()
            if "refs/fleet/" in line
        ]
    return [p.name for p in refs.iterdir()]


@_safe
def skill_names(parsed_args: Any) -> Iterable[str]:
    """Installed skills, core and domain."""
    root = _data_path(parsed_args) / "skills"
    if not root.is_dir():
        return []
    return [p.parent.name for p in root.rglob("SKILL.md")]


@_safe
def bundled_skill_names(parsed_args: Any) -> Iterable[str]:
    """Bundled skills that are NOT already installed here.

    Offering one that is installed suggests a command that will decline.
    """
    from lrd.capabilities.skills import bundled_skills, load_skills

    installed = {s.name for s in load_skills(_data_path(parsed_args) / "skills", level=2)}
    return [name for name in bundled_skills() if name not in installed]


@_safe
def experiment_names(parsed_args: Any) -> Iterable[str]:
    """Live evolution experiments, from the registry they are recorded in.

    One JSON document keyed by name, not a file per experiment — read
    directly rather than through `load_experiments`, which also verifies that
    each branch still exists and would shell out to git on every TAB.
    """
    import json

    registry = _data_path(parsed_args) / ".bbs" / "evolution" / "experiments.json"
    if not registry.is_file():
        return []
    return list(json.loads(registry.read_text()) or {})


@_safe
def executor_profiles(parsed_args: Any) -> Iterable[str]:
    """Executor profile names from the config this command will use."""
    config = getattr(parsed_args, "config", None) or os.environ.get("LRD_CONFIG", "config.yaml")
    if not Path(config).is_file():
        return []
    from lrd.core.config import load_config

    settings = load_config(config) or {}
    return list((settings.get("daemon") or {}).get("executors") or {})


@_safe
def memory_files(parsed_args: Any = None) -> Iterable[str]:
    """Memory files by address, without `.md` (procedures/git, world/api)."""
    from lrd.capabilities.memory import AREAS, INDEX

    memory = _data_path(parsed_args) / "memory"
    if (memory / INDEX).is_file():
        yield INDEX.removesuffix(".md")
    for area in AREAS:  # the files, not the hive's items they are rendered from
        for path in sorted((memory / area).rglob("*.md")):
            yield path.relative_to(memory).with_suffix("").as_posix()
