"""Turning a `daemon.sandbox` section into a wrapper the executors run behind.

LRD implements no sandboxing and validates none of it. `settings:` is the
runtime's own configuration, marshalled to JSON exactly as written, so the
whole of its surface is available and nothing here has to keep up with it —
the runtime refuses to start on a config it cannot apply, and its complaint
is better than any this module could invent.

The one thing added is the set of paths only LRD knows: its data directory,
the target repo, and each profile's executor config directory. pi takes a lock
inside `PI_CODING_AGENT_DIR` and Claude Code insists on `/tmp/claude-<uid>`;
denied either, the executor dies at startup with no output, which reads
exactly like a confined executor doing as it was told. That is the one failure
an operator cannot diagnose, so it is the one thing not left to them.

The section is a mapping, or a raw argv string/list passed through untouched
so bubblewrap, a container or anything else still works.
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Any


def _writables(data_path: Path, extra: list[str] | None) -> list[str]:
    paths = [str(data_path), *(extra or []), "/tmp", "/private/tmp"]
    # Memory is a worktree of the instance repo, and a commit in a worktree
    # writes the shared object store and refs. Without this a confined
    # `lrd memory add` or dream cannot commit. What in `.git` could reach
    # outside the sandbox stays denied (`_git_control`). The harness history
    # stays writable, which confinement never protected: the harness files
    # themselves are in the writable data directory.
    from lrd.core import instance_repo

    if instance_repo.is_worktree(data_path / "memory") and (home := instance_repo.root(data_path)):
        paths.append(str(home / ".git"))
    if tmpdir := os.environ.get("TMPDIR"):
        paths.append(tmpdir)
    return [str(Path(p).expanduser()) for p in paths if str(p).strip()]


def build_settings(
    settings: dict[str, Any],
    data_path: Path,
    extra_writable: list[str] | None = None,
) -> dict[str, Any]:
    """The runtime's settings as written, plus the paths only LRD knows."""
    # A copy, and a yaml value the runtime could not read fails here rather
    # than as an unexplained refusal from the wrapper.
    rendered: dict[str, Any] = json.loads(json.dumps(settings))
    filesystem = rendered.setdefault("filesystem", {})
    filesystem["allowWrite"] = [
        *_writables(data_path, extra_writable),
        *(filesystem.get("allowWrite") or []),
    ]
    # Who may do what here: never writable by a task, which would otherwise
    # grant itself authority by editing the file the CLI checks (denyWrite
    # wins over the data directory's allowWrite).
    filesystem["denyWrite"] = [
        *(filesystem.get("denyWrite") or []),
        *(str(data_path / ".bbs" / name) for name in ("trust.json", "people.json")),
        *_git_control(data_path),
    ]
    return rendered


def _git_control(data_path: Path) -> list[str]:
    """What in git would let a task act outside its confinement, never writable.

    A task may need to commit to memory, so the object store and refs stay
    writable. What may not be: the config (a `pushurl` or `insteadOf` would
    send the instance push, memory, transcripts and vault included, wherever
    the task likes; `core.fsmonitor` or `core.hooksPath` would run its code
    unconfined at the daemon's next snapshot), the hooks, `info/` and the
    state worktree's own git directory (its `commondir` repoints the board's
    commits). Committing to `state` is the daemon's job alone.
    """
    from lrd.core import instance_repo

    memory, state = data_path / "memory", data_path / ".bbs"
    denied = [str(state / ".git")]
    home = instance_repo.root(data_path) if instance_repo.is_worktree(memory) else None
    if home is not None:
        common = home / ".git"
        denied += [str(common / "config"), str(common / "hooks"), str(common / "info")]
        if (state_gitdir := instance_repo.gitdir(state)) is not None:
            denied.append(str(state_gitdir))
    elif (memory / ".git").is_dir():
        denied += [str(memory / ".git" / "config"), str(memory / ".git" / "hooks")]
    return denied


def wrapper_argv(
    section: Any,
    data_path: Path,
    extra_writable: list[str] | None = None,
    variant: str = "",
) -> list[str]:
    """Argv to prepend to every executor command, or [] for no confinement.

    `variant` names a second settings file beside the first, so one instance
    can confine two classes of work differently — a repair task may write the
    framework's `.git` and an ordinary task may not.
    """
    if not section:
        return []
    if isinstance(section, str):
        return shlex.split(section)
    if isinstance(section, list):
        return [str(a) for a in section]
    if not section.get("enabled", True):
        return []

    command = section.get("command") or "srt"
    argv = shlex.split(command) if isinstance(command, str) else [str(a) for a in command]

    settings = section.get("settings")
    if isinstance(settings, str):
        path = settings
    else:
        name = f"sandbox-settings-{variant}.json" if variant else "sandbox-settings.json"
        target = Path(data_path) / "workspace" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(build_settings(settings or {}, data_path, extra_writable), indent=2)
        )
        path = str(target)

    return [*argv, "--settings", path, "--"]
