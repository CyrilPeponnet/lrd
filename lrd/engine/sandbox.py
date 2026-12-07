"""Turning a `daemon.sandbox` section into a wrapper the executors run behind.

LRD implements no sandboxing and validates none of it. `settings:` is the
runtime's own configuration, marshalled to JSON exactly as written, so the
whole of its surface is available and nothing here has to keep up with it —
the runtime refuses to start on a config it cannot apply, and its complaint
is better than any this module could invent.

What is added is what only LRD knows, as an allow-list:

- **The run's own**: its work directory, and its outbox
  (`workspace/outbox/<work dir>`, `core.outbox`), where it leaves what it
  asks the daemon to do: a lesson, a task, a message to a peer.
- **One branch**: in a worktree of a repository the daemon trusts, the
  task's own branch and an object directory of its own (`git_grants`).
- **Temp dirs and each executor's config directory.** pi takes a lock
  inside `PI_CODING_AGENT_DIR` and Claude Code writes its sessions under
  `~/.claude`; denied either, the executor dies at startup with no output,
  which reads exactly like a confined executor doing as it was told. Less
  what in them the operator's own sessions run (`config_denied`).

Nothing else of the instance is writable: memory, the board, the run log,
the policy, the keys, the harness. Those the daemon executes or decides by,
and it changes them itself, from a run's outbox or through a gate. An
instance inside a writable root (`/tmp`) is refused (`refusal`): there, what
is not denied would be writable.

The section is a mapping, or a raw argv string/list passed through untouched
so bubblewrap, a container or anything else still works.
"""

from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _roots(extra: list[str] | None) -> list[str]:
    """Writable roots that are not the run's own: temp dirs, config dirs."""
    paths = [*(extra or []), "/tmp", "/private/tmp"]
    if tmpdir := os.environ.get("TMPDIR"):
        paths.append(tmpdir)
    return [str(Path(p).expanduser()) for p in paths if str(p).strip()]


def refusal(data_path: Path, writable: list[str]) -> str:
    """Why this instance cannot be confined, or "".

    Its data directory inside a writable root would be writable whole:
    memory, the board, the keys, everything the allow-list leaves out.
    """
    if _inside(Path(data_path), writable):
        return (
            f"{data_path} is inside a directory every run may write"
            f" ({', '.join(writable)}); move the instance, or run it unconfined"
        )
    return ""


def instance_refusal(
    section: Any, data_path: Path, extra: list[str], config_dirs: list[str]
) -> str:
    """`refusal` for a `daemon.sandbox` section LRD renders, or "".

    A raw argv or a settings file of the operator's own is not LRD's to
    read: what it makes writable is the operator's call.
    """
    if not isinstance(section, dict) or not section.get("enabled", True):
        return ""
    settings = section.get("settings")
    if isinstance(settings, str):
        return ""
    user = ((settings or {}).get("filesystem") or {}).get("allowWrite") or []
    return refusal(Path(data_path), [*_roots([*extra, *config_dirs]), *map(str, user)])


@dataclass(frozen=True)
class TaskGit:
    """The one branch a confined task may commit, and where its objects go."""

    repo: Any  # core.git.Repo
    branch: str
    objects: Path


def task_branch(data_path: Path, work_dir: Path | None) -> str:
    """The branch the daemon made `work_dir` for, from its layout, or "".

    Never from the worktree's `HEAD`, which the task can write: a task's
    worktree is `workspace/tasks/<slug>` on `lrd/<slug>` (`_task_workspace`),
    a proposal's `workspace/evolution/worktrees/<name>` on `evolve/<name>`.
    """
    if work_dir is None:
        return ""
    try:
        parts = Path(work_dir).absolute().relative_to(Path(data_path).absolute() / "workspace").parts
    except ValueError:
        return ""
    if len(parts) == 2 and parts[0] == "tasks":
        return f"lrd/{parts[1]}"
    if len(parts) == 3 and parts[:2] == ("evolution", "worktrees"):
        return f"evolve/{parts[2]}"
    return ""


def task_git(data_path: Path, work_dir: Path | None) -> TaskGit | None:
    """What git a confined task in `work_dir` gets, or None for none.

    Only a linked worktree of a trusted repository (`core.git.locate`), made
    for this task's branch. Its objects are written to a directory of its
    own (`GIT_OBJECT_DIRECTORY`, the repository's store as a read-only
    alternate) and taken in by the daemon through `index-pack`, which
    computes every object's name from its content (`adopt`): a store a task
    could write is a store in which it could replace the contents of any
    branch, `main` included.
    """
    from lrd.core import git

    branch = task_branch(data_path, work_dir)
    if not branch or work_dir is None:
        return None
    repo = git.locate(work_dir)
    if repo is None or repo.worktree is None or repo.gitdir == repo.common:
        return None
    objects = Path(data_path) / "workspace" / "objects" / Path(work_dir).name
    return TaskGit(repo=repo, branch=branch, objects=objects)


def git_grants(
    data_path: Path, work_dir: Path | None, writable: list[str] | None = None
) -> list[str]:
    """What in git a task in `work_dir` may write: its own branch, no more.

    Its worktree's git directory (`HEAD`, index, logs; less its links back,
    `protected`), its own object directory, and its one ref, with the lock
    file git writes beside it and its reflog.

    Nothing for a repository inside a `writable` root (one under `/tmp`):
    there what is not denied is writable, and a deny cannot name a branch or
    a file that does not exist yet. Such a repository is denied whole, and a
    task's work there is not committed.
    """
    found = task_git(data_path, work_dir)
    if found is None or _inside(found.repo.common, writable or []):
        return []
    common = found.repo.common
    found.objects.mkdir(parents=True, exist_ok=True)
    # The ref's directories exist, or git cannot create the ref in them
    # (`pack-refs` removes the loose one, and with it an emptied directory).
    for parent in (common / "refs" / "heads", common / "logs" / "refs" / "heads"):
        (parent / found.branch).parent.mkdir(parents=True, exist_ok=True)
    return [
        str(found.repo.gitdir),
        str(found.objects),
        str(common / "refs" / "heads" / found.branch),
        str(common / "refs" / "heads" / f"{found.branch}.lock"),
        str(common / "logs" / "refs" / "heads" / found.branch),
    ]


def task_env(data_path: Path, work_dir: Path | None) -> dict[str, str]:
    """What a confined run's environment adds: its outbox, and where its git
    writes its objects."""
    from lrd.core import outbox

    if work_dir is None:
        return {}
    env = {outbox.ENV: str(outbox.for_work_dir(data_path, work_dir))}
    found = task_git(data_path, work_dir)
    if found is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(found.objects)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(found.repo.common / "objects")
    return env


def adopt(data_path: Path, work_dir: Path) -> str:
    """Take in a confined task's objects and put its worktree back on its
    branch. "" when its branch is whole, else why not."""
    from lrd.core import git

    found = task_git(data_path, work_dir)
    if found is None:
        return ""
    return git.adopt_objects(work_dir, found.objects, found.branch)


#: In an executor's own configuration directory, which it must be able to
#: write, what the operator's own unconfined sessions load and run: hooks
#: and settings, instructions, commands, agents, skills, extensions.
EXECUTOR_CONFIG = (
    "settings.json",
    "settings.local.json",
    "CLAUDE.md",
    "AGENTS.md",
    "SYSTEM.md",
    "keybindings.json",
    "commands",
    "agents",
    "skills",
    "hooks",
    "plugins",
    "output-styles",
    "extensions",
    "prompts",
    "themes",
)


def config_denied(config_dirs: list[str] | None) -> list[str]:
    """The parts of each executor config directory no task may write.

    Missing ones too, and never created: this is the operator's home. A
    deny names a path whether or not it exists (on Linux srt stands an empty
    placeholder up for the length of a run, which here changes nothing).
    """
    return [
        str(Path(config).expanduser() / name)
        for config in config_dirs or []
        if Path(config).expanduser().is_dir()
        for name in EXECUTOR_CONFIG
    ]


def _inside(path: Path, roots: list[str]) -> bool:
    real = os.path.realpath(path)
    return any(
        real == root or real.startswith(root.rstrip("/") + "/")
        for root in (os.path.realpath(r) for r in roots)
    )


def _repositories(data_path: Path, work_dir: Path | None, roots: list[str]) -> list[str]:
    """What a grant or a writable root would otherwise reach in git.

    Every repository the daemon trusts but the task's own, outright: one
    inside a writable root (a target under `/tmp`) would be writable whole.
    In the task's own, its worktree's links back (`gitdir`, `commondir`),
    which sit in the git directory it is granted and which the daemon
    checks and git follows.
    """
    from lrd.core import git

    found = task_git(data_path, work_dir)
    if found is not None and _inside(found.repo.common, roots):
        found = None
    own = os.path.realpath(found.repo.common) if found else ""
    denied = [t for t in git.trusted() if Path(t).exists() and t != own]
    if found is not None:
        denied += [str(found.repo.gitdir / "gitdir"), str(found.repo.gitdir / "commondir")]
    return denied


def build_settings(
    settings: dict[str, Any],
    data_path: Path,
    extra_writable: list[str] | None = None,
    work_dir: Path | None = None,
    config_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """The runtime's settings as written, plus the paths only LRD knows."""
    from lrd.core import outbox

    # A copy, and a yaml value the runtime could not read fails here rather
    # than as an unexplained refusal from the wrapper.
    rendered: dict[str, Any] = json.loads(json.dumps(settings))
    filesystem = rendered.setdefault("filesystem", {})
    own: list[str] = []
    if work_dir is not None:
        box = outbox.for_work_dir(data_path, work_dir)
        box.mkdir(parents=True, exist_ok=True)
        own = [str(work_dir), str(box)]
    roots = [
        *_roots([*(extra_writable or []), *(config_dirs or [])]),
        *(filesystem.get("allowWrite") or []),
    ]
    filesystem["allowWrite"] = [*own, *roots, *git_grants(data_path, work_dir, roots)]
    # denyWrite wins over allowWrite: what in a writable root a run must not
    # reach.
    filesystem["denyWrite"] = [
        *(filesystem.get("denyWrite") or []),
        *_repositories(data_path, work_dir, roots),
        *config_denied(config_dirs),
    ]
    return rendered


def wrapper_argv(
    section: Any,
    data_path: Path,
    extra_writable: list[str] | None = None,
    work_dir: Path | None = None,
    name: str = "default",
    config_dirs: list[str] | None = None,
) -> list[str]:
    """Argv to prepend to an executor command, or [] for no confinement.

    With `work_dir`, the settings are this task's: its own branch writable
    (`git_grants`) and its own outbox. Written to
    `workspace/sandbox/<name>.json`, which no task may write.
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
        rendered = build_settings(
            settings or {}, Path(data_path), extra_writable, work_dir, config_dirs
        )
        target = Path(data_path) / "workspace" / "sandbox" / f"{name}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        from lrd.core.staterepo import write_atomic

        write_atomic(target, json.dumps(rendered, indent=2))
        _prune(target.parent)
        path = str(target)

    return [*argv, "--settings", path, "--", *TMPDIR_FIRST]


#: Run first inside the sandbox: make its `TMPDIR`. srt sets one of its own
#: (`/tmp/claude` on macOS) whatever the caller passed and does not create
#: it, and `git commit` signing (`ssh-keygen -Y sign`) writes its buffer
#: there: every signed commit in a confined run failed with "could not
#: create temporary file". `/tmp` is writable inside (`_roots`).
TMPDIR_FIRST = ("sh", "-c", 'mkdir -p "${TMPDIR:-/tmp}" 2>/dev/null; exec "$@"', "lrd-sandbox")


#: A task's settings are kept this long after they were written.
KEEP_TASK_SETTINGS = 86400.0


def _prune(directory: Path) -> None:
    """Remove task settings no run has been started with for a day."""
    import time

    cutoff = time.time() - KEEP_TASK_SETTINGS
    for old in directory.glob("task-*.json"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue
