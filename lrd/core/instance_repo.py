"""One repository per instance: the harness on `main`, memory and state on their own branches.

An instance is one git repository. Its histories change at different speeds
and through different gates, so each is a branch with no common ancestor,
checked out as a worktree where the code has always looked for it:

    main    → the instance root       harness: agent.md, skills, policies, config
    memory  → data/memory/            MEMORY.md, procedures/, world/
    state   → data/.bbs/              the board, trust, people, run log, registries

Each worktree has its own index and HEAD, so a memory commit, a state
snapshot and a harness merge never contend for one `index.lock`, and none of
them can sweep another's files into its history. One clone and one push move
the whole instance (docs/DESIGN.md, "Portability").

A data directory outside any repository (a bare `data/` in a test) keeps
standalone repos.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from lrd.core import git

#: The tree with nothing in it, which every orphan branch starts from.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def root(data_path: str | Path) -> Path | None:
    """The instance repo: the repository enclosing the data directory, if it owns it.

    Not merely the enclosing one. A `data/` that its repository ignores (a
    development instance inside the framework checkout) belongs to no
    instance repo: making it one would put memory, trust and the run log on
    branches of the framework, and push the framework's `main` as the
    instance. Such a data directory keeps standalone repos.
    """
    home = enclosing(data_path)
    if home is None:
        return None
    # The directory, and a file in it: `data/*` and `data/**` ignore what is
    # inside and not the directory. A tracked `agent.md` is never reported
    # ignored, whatever the patterns, which is right: it is the instance's.
    data = Path(data_path).absolute()
    ignored = git._run_git("check-ignore", str(data), str(data / "agent.md"), cwd=home, check=False)
    return None if ignored.returncode == 0 else home


def enclosing(data_path: str | Path) -> Path | None:
    """The repository the data directory sits in, found without asking git.

    Git would start at the data directory itself, where a `.git` a confined
    run planted would answer first. An instance's data directory is never a
    repository's root, so the search starts above it, and only a real `.git`
    directory counts.
    """
    data = Path(data_path).absolute()
    for directory in data.parents:
        link = directory / ".git"
        if link.is_symlink() or link.is_file():
            return None
        if link.is_dir():
            return Path(os.path.realpath(directory))
    return None


def trust_instance(data_path: str | Path, *also: str | Path) -> None:
    """Pin this process's git to the instance's repositories (`git.trust`).

    Read from the layout, before any command runs: the enclosing repository
    (the instance repo, or the framework around a development instance),
    memory and the board when they are standalone, the fleet's bare repo, and
    whatever the caller adds (the target repository, the framework checkout).
    """
    data = Path(data_path).absolute()
    commons: list[Path] = []
    if (home := enclosing(data)) is not None:
        commons.append(home / ".git")
    for standalone in (data / "memory" / ".git", data / ".bbs" / ".git"):
        if standalone.is_dir() and not standalone.is_symlink():
            commons.append(standalone)
    commons.append(data / "workspace" / "fleet" / "repo.git")
    for repo in also:
        if (common := common_of(Path(repo).expanduser().absolute())) is not None:
            commons.append(common)
    git.trust(*commons)


def common_of(repo: Path) -> Path | None:
    """The common git directory of the repository checked out at `repo`.

    Its `.git` directory, or for a linked worktree (a `.git` file) the
    directory its `commondir` names. Read once, at startup, for a repository
    the operator configured; nothing a task writes is read here.
    """
    dot = repo / ".git"
    if dot.is_dir():
        return dot
    try:
        line = dot.read_text().strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = (repo / line.removeprefix("gitdir:").strip()).resolve()
    try:
        common = (gitdir / "commondir").read_text().strip()
    except OSError:
        return gitdir
    return (gitdir / common).resolve()


#: Never committed on any branch: what belongs to one host only.
HOST_ONLY = ("/config.local.yaml",)


def exclude_host_files(home: Path) -> None:
    """Keep host-only files out of every branch (`.git/info/exclude`).

    The exclude file is shared by every worktree, and these patterns are
    anchored, so they match only at the instance root.
    """
    exclude = home / ".git" / "info" / "exclude"
    if not (home / ".git").is_dir():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    missing = [p for p in HOST_ONLY if p not in text.splitlines()]
    if missing:
        exclude.write_text(text.rstrip("\n") + ("\n" if text else "") + "\n".join(missing) + "\n")


def is_worktree(path: Path) -> bool:
    """A linked worktree has a `.git` *file* naming its gitdir."""
    return (path / ".git").is_file()


def attach(data_path: str | Path, subdir: str, branch: str) -> Path:
    """`data_path/subdir` as a worktree of the instance repo on `branch`.

    Idempotent. With no instance repo, a standalone repo instead (a data
    directory outside any repository, as in most tests). A worktree is added
    only where nothing is on disk yet: files there would have to be moved
    aside or overwritten, and either can lose a board. So the worktree comes
    first, at `lrd create` and `lrd clone`, before anything writes into it.
    """
    # Absolute: git resolves a relative worktree path against the repository,
    # not the caller's directory, so `lrd clone x` put memory at x/x/data.
    data_path = Path(data_path).absolute()
    target = data_path / subdir
    if is_worktree(target):
        if not _linked_here(target):
            _repair(data_path, target)
        return target
    home = root(data_path) if data_path.exists() else None
    if home is None:
        target.mkdir(parents=True, exist_ok=True)
        git.init(target)
        return target
    if target.exists() and any(target.iterdir()):
        raise RuntimeError(
            f"{target} holds files but is not a worktree of {home}; refusing to move or "
            "overwrite them. It should have been created by `lrd create` or `lrd clone`."
        )
    _ensure_branch(home, branch)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Relative links survive the instance being copied or moved.
    git._run_git("config", "worktree.useRelativePaths", "true", cwd=home, check=False)
    git._run_git("worktree", "prune", cwd=home, check=False)
    added = git._run_git("worktree", "add", str(target), branch, cwd=home, check=False)
    if added.returncode != 0:
        raise subprocess.CalledProcessError(added.returncode, "git worktree add", added.stderr)
    return target


def gitdir(target: Path) -> Path | None:
    """The per-worktree git directory a worktree's `.git` file names."""
    try:
        text = (target / ".git").read_text().strip().removeprefix("gitdir:").strip()
    except OSError:
        return None
    return (target / text).resolve()


def _linked_here(target: Path) -> bool:
    """Does `target`'s `.git` file name a gitdir that names `target` back?

    Links are written relative (`worktree.useRelativePaths`), so copying or
    moving an instance keeps them right. One written absolute (an older git,
    an instance from before) still names the original after a copy, and
    the copy's memory would then commit into the original's repository.
    """
    try:
        text = (target / ".git").read_text().strip().removeprefix("gitdir:").strip()
        gitdir = (target / text).resolve()
        back = (gitdir / "gitdir").read_text().strip()
    except OSError:
        return False
    return (gitdir / back).resolve() == (target / ".git").resolve()


def _repair(data_path: Path, target: Path) -> None:
    """Point `target` at the worktree entry of *this* instance's repository."""
    home = root(data_path)
    if home is None:
        return
    git._run_git("config", "worktree.useRelativePaths", "true", cwd=home, check=False)
    git._run_git("worktree", "repair", str(target), cwd=home, check=False)


def _branch_exists(home: Path, branch: str) -> bool:
    return (
        git._run_git(
            "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=home, check=False
        ).returncode
        == 0
    )


def _ensure_branch(home: Path, branch: str) -> None:
    """Create `branch` as an orphan with one empty commit, if it does not exist."""
    if _branch_exists(home, branch):
        return
    commit = git._run_git(
        "commit-tree", EMPTY_TREE, "-m", f"init: {branch}", cwd=home
    ).stdout.strip()
    git._run_git("update-ref", f"refs/heads/{branch}", commit, cwd=home)
