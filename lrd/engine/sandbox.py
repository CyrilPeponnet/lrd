"""Turning a `daemon.sandbox` section into a wrapper the executors run behind.

LRD implements no sandboxing and validates none of it. `settings:` is the
runtime's own configuration, marshalled to JSON exactly as written, so the
whole of its surface is available and nothing here has to keep up with it —
the runtime refuses to start on a config it cannot apply, and its complaint
is better than any this module could invent.

What is added is what only LRD knows:

- **Writable**: the data directory, temp dirs and each profile's executor
  config directory. pi takes a lock inside `PI_CODING_AGENT_DIR` and Claude
  Code insists on `/tmp/claude-<uid>`; denied either, the executor dies at
  startup with no output, which reads exactly like a confined executor doing
  as it was told.
- **One branch, per task**: a task working in a worktree of a repository may
  commit its own branch there and nothing else (`git_grants`).
- **Never writable** (`protected`): whatever the daemon trusts or executes.
  The daemon runs git unconfined in this data directory's repositories,
  loads the policy, reads the registries and the run log to decide what
  merges, and signs as the identity key. A task that could write those would
  act outside its confinement through the daemon.

Every denied path exists before the settings are written: on Linux, srt
stands an empty file up on the host for a denied path that does not exist,
for as long as each run lasts, and the daemon would meet it.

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

#: Files no task may write, and what each holds when there is none yet.
EMPTY = {
    ".bbs/trust.json": '{"trusted": []}\n',
    ".bbs/people.json": '{"codes": {}, "people": {}}\n',
}

#: What every later run is built from. A run that edited them in place would
#: change the harness past the evolution gate and memory past the dream's.
HARNESS = ("memory", "skills", "tools", "prompts")

#: The daemon's own areas of the workspace. Entered only by the task whose
#: work directory is inside one.
DAEMON_AREAS = ("evolution", "memory-jobs", "fleet", "sandbox")


def _writables(data_path: Path, extra: list[str] | None) -> list[str]:
    paths = [str(data_path), *(extra or []), "/tmp", "/private/tmp"]
    if tmpdir := os.environ.get("TMPDIR"):
        paths.append(tmpdir)
    return [str(Path(p).expanduser()) for p in paths if str(p).strip()]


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
    """The environment a confined task's git needs to write its objects."""
    found = task_git(data_path, work_dir)
    if found is None:
        return {}
    return {
        "GIT_OBJECT_DIRECTORY": str(found.objects),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(found.repo.common / "objects"),
    }


def adopt(data_path: Path, work_dir: Path) -> str:
    """Take in a confined task's objects and put its worktree back on its
    branch. "" when its branch is whole, else why not."""
    from lrd.core import git

    found = task_git(data_path, work_dir)
    if found is None:
        return ""
    return git.adopt_objects(work_dir, found.objects, found.branch)


def protected(
    data_path: Path, work_dir: Path | None = None, writable: list[str] | None = None
) -> list[str]:
    """Paths in the data directory no task may write, created if missing.

    - git: every repository link and git directory here, and `objects/info`
      of any repository a task commits to;
    - authority: trust, people, the identity keys;
    - what the daemon executes or decides on: the policy, `agent.md`, the
      experiment and dream registries, the run log;
    - the harness every later run is given (`HARNESS`), and memory: these
      change through a gate (an experiment, a dream) or the spool
      (`memory._spool`), never by a run writing them in place;
    - the confinement itself (`workspace/sandbox/`);
    - the daemon's work areas, except the one this task works in, and in
      that one the dream on trial.
    """
    data = Path(data_path)
    workspace = data / "workspace"
    dirs = [
        *(data / name for name in HARNESS),
        data / "policies",
        data / "private" / "keys",
        data / ".bbs" / "evolution",
        data / ".bbs" / "dreams",
        data / ".bbs" / "runlog",
    ]
    own = _area(workspace, work_dir)
    dirs += [workspace / area for area in DAEMON_AREAS if area != own]
    if own == "memory-jobs":
        dirs.append(workspace / "memory-jobs" / "trial")
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
    for file, empty in EMPTY.items():
        if not (data / file).exists():
            (data / file).parent.mkdir(parents=True, exist_ok=True)
            (data / file).write_text(empty)
    denied = [str(p) for p in dirs] + [str(data / file) for file in EMPTY]
    # Only what exists: a placeholder `.git` would turn its directory into a
    # nested repository for the daemon's git. One planted where none exists
    # (`data/.git`) is never trusted: `core.git.locate` refuses it and
    # `instance_repo.enclosing` searches above the data directory.
    denied += [
        str(path)
        for path in (data / "agent.md", data / "memory" / ".git", data / ".bbs" / ".git")
        if path.exists()
    ]
    denied += _repositories(data_path, work_dir, writable)
    return denied


#: In an executor's own configuration directory, which it must be able to
#: write, what the operator's own unconfined sessions load and run: hooks
#: and settings, instructions, commands, agents, skills, extensions.
EXECUTOR_CONFIG = {
    "settings.json": "{}\n",
    "settings.local.json": "{}\n",
    "CLAUDE.md": "",
    "AGENTS.md": "",
    "SYSTEM.md": "",
    "keybindings.json": "[]\n",
    "commands": None,
    "agents": None,
    "skills": None,
    "hooks": None,
    "plugins": None,
    "output-styles": None,
    "extensions": None,
    "prompts": None,
    "themes": None,
}


def config_denied(config_dirs: list[str] | None) -> list[str]:
    """The parts of each executor config directory no task may write,
    created if missing (an empty file or directory changes nothing)."""
    denied: list[str] = []
    for config in config_dirs or []:
        base = Path(config).expanduser()
        if not base.is_dir():
            continue
        for name, empty in EXECUTOR_CONFIG.items():
            path = base / name
            try:
                if empty is None:
                    path.mkdir(exist_ok=True)
                elif not path.exists() and not path.is_symlink():
                    path.write_text(empty)
            except OSError:
                continue
            denied.append(str(path))
    return denied


#: In the repository a task commits to, what reaches past its own branch.
CONTROL = (
    "config",
    "hooks",
    "info",
    "HEAD",
    "index",
    "packed-refs",
    "refs/tags",
    "refs/remotes",
    "refs/replace",
    "refs/lrd",
)


def _inside(path: Path, roots: list[str]) -> bool:
    real = os.path.realpath(path)
    return any(
        real == root or real.startswith(root.rstrip("/") + "/")
        for root in (os.path.realpath(r) for r in roots)
    )


def _repositories(
    data_path: Path, work_dir: Path | None, writable: list[str] | None = None
) -> list[str]:
    """Every repository the daemon trusts, denied, but for one task branch.

    Denied outright rather than merely left out of `allowWrite`: an
    instance under `/tmp` or `$TMPDIR` sits inside a writable root. In the
    repository the task commits to, everything but its grant that exists:
    the control files, the object store, every other branch and worktree,
    and its own worktree's links back (`gitdir`, `commondir`), which the
    daemon checks and git follows.
    """
    from lrd.core import git

    found = task_git(data_path, work_dir)
    if found is not None and _inside(found.repo.common, writable or []):
        found = None
    own = os.path.realpath(found.repo.common) if found else ""
    denied: list[str] = []
    for trusted in git.trusted():
        common = Path(trusted)
        if not common.exists():
            continue
        if trusted != own or found is None:
            denied.append(str(common))
            continue
        denied += [str(common / name) for name in CONTROL if (common / name).exists()]
        denied.append(str(common / "objects"))
        space, _, leaf = found.branch.partition("/")
        heads = common / "refs" / "heads"
        if heads.is_dir():
            denied += [str(ref) for ref in heads.iterdir() if ref.name != space]
        if (heads / space).is_dir():
            denied += [
                str(ref)
                for ref in (heads / space).iterdir()
                if ref.name not in (leaf, f"{leaf}.lock")
            ]
        worktrees = common / "worktrees"
        if worktrees.is_dir():
            denied += [
                str(other)
                for other in worktrees.iterdir()
                if os.path.realpath(other) != os.path.realpath(found.repo.gitdir)
            ]
        denied += [str(found.repo.gitdir / "gitdir"), str(found.repo.gitdir / "commondir")]
    return denied


def _area(workspace: Path, work_dir: Path | None) -> str:
    if work_dir is None:
        return ""
    try:
        relative = Path(work_dir).absolute().relative_to(workspace.absolute())
    except ValueError:
        return ""
    return relative.parts[0] if relative.parts else ""


def build_settings(
    settings: dict[str, Any],
    data_path: Path,
    extra_writable: list[str] | None = None,
    work_dir: Path | None = None,
    config_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """The runtime's settings as written, plus the paths only LRD knows."""
    # A copy, and a yaml value the runtime could not read fails here rather
    # than as an unexplained refusal from the wrapper.
    rendered: dict[str, Any] = json.loads(json.dumps(settings))
    filesystem = rendered.setdefault("filesystem", {})
    writable = [
        *_writables(data_path, [*(extra_writable or []), *(config_dirs or [])]),
        *(filesystem.get("allowWrite") or []),
    ]
    # Roots other than the data directory: a repository in one is denied
    # whole (`git_grants`). The data directory holds none the daemon trusts
    # (`instance_repo.enclosing` looks above it).
    roots = [p for p in writable if os.path.realpath(p) != os.path.realpath(data_path)]
    filesystem["allowWrite"] = [*writable, *git_grants(data_path, work_dir, roots)]
    # denyWrite wins over allowWrite, which is what makes the data directory
    # writable without what in it the daemon trusts.
    filesystem["denyWrite"] = [
        *(filesystem.get("denyWrite") or []),
        *protected(data_path, work_dir, roots),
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
    (`git_grants`) and its own daemon area entered. Written to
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

    return [*argv, "--settings", path, "--"]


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
