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

A data directory outside any repository (a bare `data/` in a test, an
instance made before `lrd create` initialised one) keeps standalone repos,
exactly as before.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from lrd.core import git

#: The tree with nothing in it, which every orphan branch starts from.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def root(data_path: str | Path) -> Path | None:
    """The repository enclosing the data directory (the instance repo), if any."""
    result = git._run_git("rev-parse", "--show-toplevel", cwd=data_path, check=False)
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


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


def attach(data_path: str | Path, subdir: str, branch: str, migrate: bool = False) -> Path:
    """`data_path/subdir` as a worktree of the instance repo on `branch`.

    Idempotent. With no instance repo, a standalone repo instead. A standalone
    repo already there is left alone unless `migrate` is set: migration moves
    history, so it runs only where one process holds the instance (daemon
    start, `lrd create`), never from an arbitrary CLI call.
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
    if (target / ".git").is_dir():
        if migrate:
            _migrate(home, data_path, target, branch)
        return target
    _ensure_branch(home, branch)
    _add_worktree(home, target, branch)
    return target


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


def _add_worktree(home: Path, target: Path, branch: str) -> None:
    """Check `branch` out at `target`, keeping whatever was already on disk there.

    `git worktree add` wants an empty directory, and the board may already
    hold files (the BBS lays its folders down on first use). Those are moved
    aside, the worktree is added, and they are moved back over the checkout:
    what is on disk is newer than the branch, and the next commit records it.
    """
    aside: Path | None = None
    if target.exists() and any(target.iterdir()):
        aside = target.with_name(f"{target.name}.attaching")
        if aside.exists():
            shutil.rmtree(aside)
        target.rename(aside)
    elif target.exists():
        target.rmdir()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Relative links survive the instance being copied or moved.
    git._run_git("config", "worktree.useRelativePaths", "true", cwd=home, check=False)
    git._run_git("worktree", "prune", cwd=home, check=False)
    added = git._run_git("worktree", "add", str(target), branch, cwd=home, check=False)
    if added.returncode != 0:
        if aside is not None:
            if target.exists():
                shutil.rmtree(target)
            aside.rename(target)
        raise subprocess.CalledProcessError(added.returncode, "git worktree add", added.stderr)
    if aside is not None:
        for entry in aside.iterdir():
            destination = target / entry.name
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            elif destination.exists():
                destination.unlink()
            entry.rename(destination)
        aside.rmdir()


def _migrate(home: Path, data_path: Path, target: Path, branch: str) -> None:
    """Fold a standalone repo at `target` into the instance repo as `branch`.

    The standalone repo's checked-out branch becomes `branch`; its other
    branches (a dream's, an archived trial's) keep their names unless the
    instance repo already has one. A repo with a live worktree of its own (a
    dream on trial) is left for a later start: moving it would orphan that
    worktree. The old directory is kept under `workspace/migrated/`.
    """
    git._run_git("worktree", "prune", cwd=target, check=False)
    listed = git._run_git("worktree", "list", "--porcelain", cwd=target, check=False).stdout
    if sum(line.startswith("worktree ") for line in listed.splitlines()) > 1:
        return
    git.commit(
        f"migrate: uncommitted changes before joining the instance repo as {branch}", cwd=target
    )

    current = git.get_current_branch(cwd=target)
    names = git._run_git(
        "for-each-ref", "refs/heads", "--format=%(refname:short)", cwd=target
    ).stdout.split()
    for name in names:
        destination = branch if name == current else name
        if destination != branch and _branch_exists(home, destination):
            continue
        git._run_git(
            "fetch",
            "--no-tags",
            str(target),
            f"+refs/heads/{name}:refs/heads/{destination}",
            cwd=home,
        )

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    backup = data_path / "workspace" / "migrated" / f"{target.name.lstrip('.')}-{stamp}"
    backup.parent.mkdir(parents=True, exist_ok=True)
    target.rename(backup)
    try:
        _add_worktree(home, target, branch)
    except subprocess.CalledProcessError:
        if target.exists():
            shutil.rmtree(target)
        backup.rename(target)
        raise
