"""Git operations wrapper.

Provides a clean interface for common git operations used by LRD.
"""

import os
import subprocess
from pathlib import Path


def _run_git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command.

    Args:
        *args: Git command arguments.
        cwd: Working directory.
        check: Whether to raise on non-zero exit.
        stdin: Text piped to git (``hash-object --stdin`` and friends).
        env: Extra environment variables, merged over the current environment.

    Returns:
        Completed process result.

    Raises:
        CalledProcessError: When check is set and git exits non-zero.
    """
    if cwd is not None and not Path(cwd).is_dir():
        # A missing directory is "not a repo", not a crash: callers point at
        # data paths that may not exist yet (a fresh instance, a wrong
        # --data-path) and every one of them already handles failure.
        if check:
            raise subprocess.CalledProcessError(
                128, ["git", *args], "", f"no such directory: {cwd}"
            )
        return subprocess.CompletedProcess(["git", *args], 128, "", f"no such directory: {cwd}")
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        input=stdin,
        env={**os.environ, **env} if env else None,
    )


def commit(
    message: str,
    cwd: str | Path | None = None,
    allow_empty: bool = False,
) -> str:
    """Create a git commit.

    Args:
        message: Commit message.
        cwd: Repository path.
        allow_empty: Allow empty commits.

    Returns:
        Commit hash.
    """
    args = ["commit", "-m", message]
    if allow_empty:
        args.append("--allow-empty")

    _run_git("add", "-A", cwd=cwd)
    result = _run_git(*args, cwd=cwd, check=False)

    if result.returncode != 0:
        if "nothing to commit" in result.stdout:
            return ""
        raise subprocess.CalledProcessError(result.returncode, "git commit", result.stderr)

    # Get the commit hash
    hash_result = _run_git("rev-parse", "HEAD", cwd=cwd)
    return hash_result.stdout.strip()


def head(cwd: str | Path | None = None) -> str:
    """Current HEAD commit hash, or '' if the repo has no commits.

    Args:
        cwd: Repository path.

    Returns:
        Full commit hash or empty string.
    """
    result = _run_git("rev-parse", "HEAD", cwd=cwd, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def log(
    n: int = 20,
    cwd: str | Path | None = None,
    format: str = "%h|%ai|%s",
) -> list[dict[str, str]]:
    """Get git log entries.

    Args:
        n: Number of entries.
        cwd: Repository path.
        format: Log format string.

    Returns:
        List of log entries as dicts.
    """
    result = _run_git(
        "log",
        f"-{n}",
        f"--pretty=format:{format}",
        cwd=cwd,
        check=False,
    )

    if result.returncode != 0:
        return []

    entries = []
    for line in result.stdout.strip().split("\n"):
        if not line:
            continue
        parts = line.split("|", 2)
        if len(parts) >= 3:
            entries.append(
                {
                    "hash": parts[0],
                    "date": parts[1],
                    "msg": parts[2],
                }
            )

    return entries


def branch(
    name: str,
    cwd: str | Path | None = None,
    start_point: str | None = None,
) -> bool:
    """Create a git branch.

    Args:
        name: Branch name.
        cwd: Repository path.
        start_point: Optional starting commit/branch.

    Returns:
        True if created, False if already exists.
    """
    args = ["branch", name]
    if start_point:
        args.append(start_point)

    result = _run_git(*args, cwd=cwd, check=False)

    if result.returncode != 0:
        if "already exists" in result.stderr:
            return False
        raise subprocess.CalledProcessError(result.returncode, "git branch", result.stderr)

    return True


def checkout(
    ref: str,
    cwd: str | Path | None = None,
    create: bool = False,
) -> bool:
    """Checkout a branch or commit.

    Args:
        ref: Branch name or commit hash.
        cwd: Repository path.
        create: Create branch if doesn't exist.

    Returns:
        True if successful.
    """
    args = ["checkout"]
    if create:
        args.append("-b")
    args.append(ref)

    result = _run_git(*args, cwd=cwd, check=False)
    return result.returncode == 0


def cherry_pick(
    commit_hash: str,
    cwd: str | Path | None = None,
    no_commit: bool = False,
) -> bool:
    """Cherry-pick a commit.

    Args:
        commit_hash: Commit to cherry-pick.
        cwd: Repository path.
        no_commit: Stage changes but don't commit.

    Returns:
        True if successful, False if conflict.
    """
    args = ["cherry-pick", commit_hash]
    if no_commit:
        args.append("-n")

    result = _run_git(*args, cwd=cwd, check=False)

    if result.returncode != 0:
        if "conflict" in result.stderr.lower():
            return False
        # Abort on other errors
        _run_git("cherry-pick", "--abort", cwd=cwd, check=False)
        return False

    return True


def worktree_add(
    path: str | Path,
    branch: str,
    cwd: str | Path | None = None,
    detach: bool = False,
    new_branch: bool = False,
) -> bool:
    """Add a git worktree.

    Args:
        path: Path for the worktree.
        branch: Branch to checkout in worktree.
        cwd: Main repository path.
        detach: Create detached HEAD.
        new_branch: Create the branch (from current HEAD) instead of
            checking out an existing one.

    Returns:
        True if successful.
    """
    if new_branch:
        args = ["worktree", "add", "-b", branch, str(path)]
    else:
        args = ["worktree", "add", str(path), branch]
    if detach:
        args.insert(2, "--detach")

    result = _run_git(*args, cwd=cwd, check=False)
    return result.returncode == 0


def worktree_remove(
    path: str | Path,
    cwd: str | Path | None = None,
    force: bool = False,
) -> bool:
    """Remove a git worktree.

    Args:
        path: Path of the worktree.
        cwd: Main repository path.
        force: Force removal even if dirty.

    Returns:
        True if successful.
    """
    args = ["worktree", "remove", str(path)]
    if force:
        args.append("--force")

    result = _run_git(*args, cwd=cwd, check=False)
    return result.returncode == 0


def get_current_branch(cwd: str | Path | None = None) -> str:
    """Get current branch name.

    Args:
        cwd: Repository path.

    Returns:
        Branch name or empty string.
    """
    result = _run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def init(
    cwd: str | Path,
    initial_branch: str = "main",
    bare: bool = False,
) -> bool:
    """Initialize a git repository.

    Args:
        cwd: Directory to initialize.
        initial_branch: Name of initial branch.
        bare: Object store only, no working tree (fleet federation writes
            refs directly and never checks anything out).

    Returns:
        True if initialized, False if already exists.
    """
    path = Path(cwd)
    if (path / ".git").exists() or (bare and (path / "HEAD").exists()):
        return False
    path.mkdir(parents=True, exist_ok=True)

    args = ["init", "-b", initial_branch]
    if bare:
        args.append("--bare")
    _run_git(*args, cwd=cwd)

    # Configure for LRD
    _run_git("config", "user.email", "lrd@local", cwd=cwd)
    _run_git("config", "user.name", "LRD", cwd=cwd)

    return True


def rev_list_count(
    range_spec: str,
    cwd: str | Path | None = None,
) -> int:
    """Count commits in a range.

    Args:
        range_spec: Git range like "main..branch".
        cwd: Repository path.

    Returns:
        Number of commits, or 0 on error.
    """
    result = _run_git("rev-list", "--count", range_spec, cwd=cwd, check=False)
    if result.returncode != 0:
        return 0
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 0


def log_messages(
    range_spec: str,
    cwd: str | Path | None = None,
) -> list[str]:
    """Get commit messages in a range.

    Args:
        range_spec: Git range like "main..branch".
        cwd: Repository path.

    Returns:
        List of commit subject lines.
    """
    result = _run_git(
        "log",
        range_spec,
        "--pretty=format:%s",
        cwd=cwd,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.split("\n") if line]


def merge(
    branch: str,
    message: str | None = None,
    squash: bool = False,
    no_ff: bool = False,
    cwd: str | Path | None = None,
) -> bool:
    """Merge a branch.

    Args:
        branch: Branch to merge.
        message: Merge commit message.
        squash: Whether to squash commits.
        no_ff: Always create a merge commit.
        cwd: Repository path.

    Returns:
        True if successful.
    """
    args = ["merge", branch]
    if squash:
        args.append("--squash")
    if no_ff:
        args.append("--no-ff")
    if message:
        args.extend(["-m", message])

    result = _run_git(*args, cwd=cwd, check=False)
    return result.returncode == 0


def merge_abort(cwd: str | Path | None = None) -> bool:
    """Abort an in-progress merge.

    Args:
        cwd: Repository path.

    Returns:
        True if successful.
    """
    result = _run_git("merge", "--abort", cwd=cwd, check=False)
    return result.returncode == 0


def branch_delete(
    name: str,
    force: bool = False,
    cwd: str | Path | None = None,
) -> bool:
    """Delete a branch.

    Args:
        name: Branch name to delete.
        force: Force delete even if not merged.
        cwd: Repository path.

    Returns:
        True if successful.
    """
    flag = "-D" if force else "-d"
    result = _run_git("branch", flag, name, cwd=cwd, check=False)
    return result.returncode == 0


# === Plumbing: writing and reading refs without a working tree ===
# Used by fleet federation, where each agent owns one ref whose tree is its
# published state. Nothing is ever checked out, so there is no working tree to
# conflict and the refs stay out of `git branch`.


def write_tree(files: dict[str, str], cwd: str | Path) -> str:
    """Build a git tree from a path → content mapping.

    Uses a throwaway index so nested paths work without touching any working
    tree (``git update-index`` builds the directory structure for us).

    Args:
        files: Repo-relative path → file content.
        cwd: Repository (may be bare).

    Returns:
        The tree's object id.
    """
    # Inside the git directory, never the working tree: a crash between here
    # and the `finally` would otherwise leave a stray file on the branch.
    gitdir = _run_git("rev-parse", "--absolute-git-dir", cwd=cwd).stdout.strip()
    index = Path(gitdir) / f"lrd-index-{os.getpid()}"
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        for path, content in sorted(files.items()):
            blob = _run_git("hash-object", "-w", "--stdin", cwd=cwd, stdin=content).stdout.strip()
            _run_git(
                "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", cwd=cwd, env=env
            )
        return _run_git("write-tree", cwd=cwd, env=env).stdout.strip()
    finally:
        index.unlink(missing_ok=True)


def commit_tree(
    tree: str,
    message: str,
    cwd: str | Path,
    parent: str = "",
) -> str:
    """Commit a tree object directly, with no index or working tree.

    Args:
        tree: Tree object id.
        message: Commit message.
        cwd: Repository.
        parent: Parent commit, if this continues a chain.

    Returns:
        The new commit's object id.
    """
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    return _run_git(*args, cwd=cwd).stdout.strip()


def update_ref(ref: str, commit: str, cwd: str | Path) -> bool:
    """Point a ref at a commit."""
    return _run_git("update-ref", ref, commit, cwd=cwd, check=False).returncode == 0


def resolve_ref(ref: str, cwd: str | Path) -> str:
    """Object id a ref points at, or empty when it does not exist."""
    result = _run_git("rev-parse", "--verify", "--quiet", ref, cwd=cwd, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def list_refs(pattern: str, cwd: str | Path) -> dict[str, str]:
    """Refs matching a pattern, as ref → object id."""
    result = _run_git(
        "for-each-ref", "--format=%(refname) %(objectname)", pattern, cwd=cwd, check=False
    )
    if result.returncode != 0:
        return {}
    refs = {}
    for line in result.stdout.splitlines():
        name, _, oid = line.strip().partition(" ")
        if name and oid:
            refs[name] = oid
    return refs


def resolve(ref: str, cwd: str | Path) -> str:
    """The commit a ref points at, or '' when it does not resolve.

    Cheap enough to use as a cache key — one `rev-parse` against a full
    `read_tree`, which has to stream every blob in the tree.
    """
    result = _run_git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=cwd, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def read_tree(ref: str, cwd: str | Path) -> dict[str, str]:
    """Every file in a ref's tree, as repo-relative path -> content.

    One `cat-file --batch` for the whole tree, not one `cat-file blob` per
    file. The per-file version cost a process each: measured, a bare fork/exec
    is ~3ms and git's own startup another ~14ms, so a thirty-file tree spent
    half a second in process creation — and `Fleet.state()` reads a tree eight
    times per sync cycle, which is where a fleet poll quietly became seconds
    of forking.

    The batch protocol is size-delimited, so this reads bytes rather than text:
    the header gives a length in BYTES, and decoding before counting would
    mis-split any object containing a multi-byte character. Content is decoded
    per object afterwards, replacing anything undecodable rather than failing
    the whole tree for one bad blob.

    Args:
        ref: Ref or commit to read.
        cwd: Repository.

    Returns:
        Path -> content; empty when the ref does not resolve.
    """
    listing = _run_git(
        "ls-tree", "-r", "-z", "--format=%(objectname) %(path)", ref, cwd=cwd, check=False
    )
    if listing.returncode != 0:
        return {}

    order: list[tuple[str, str]] = []
    for entry in listing.stdout.split("\0"):
        oid, _, path = entry.strip().partition(" ")
        if oid and path:
            order.append((oid, path))
    if not order:
        return {}

    try:
        batch = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=str(cwd),
            input="\n".join(oid for oid, _ in order).encode(),
            capture_output=True,
            check=False,
        )
    except OSError:
        return {}
    if batch.returncode != 0:
        return {}

    files: dict[str, str] = {}
    out, pos = batch.stdout, 0
    for _oid, path in order:
        newline = out.find(b"\n", pos)
        if newline == -1:
            break
        header = out[pos:newline].split()
        # `<oid> missing` for anything the batch could not resolve — skip it
        # rather than abandoning the objects that follow.
        if len(header) < 3:
            pos = newline + 1
            continue
        try:
            size = int(header[2])
        except ValueError:
            pos = newline + 1
            continue
        start = newline + 1
        files[path] = out[start : start + size].decode("utf-8", "replace")
        pos = start + size + 1  # git writes a trailing newline after each blob
    return files


def fetch(remote: str, refspec: str, cwd: str | Path) -> tuple[bool, str]:
    """Fetch a refspec from a remote. Returns (ok, error)."""
    result = _run_git("fetch", "--quiet", "--prune", remote, refspec, cwd=cwd, check=False)
    return result.returncode == 0, result.stderr.strip()


def push(remote: str, refspec: str, cwd: str | Path, force: bool = False) -> tuple[bool, str]:
    """Push a refspec to a remote. Returns (ok, error)."""
    args = ["push", "--quiet"]
    if force:
        args.append("--force")
    result = _run_git(*args, remote, refspec, cwd=cwd, check=False)
    return result.returncode == 0, result.stderr.strip()


def set_remote(name: str, url: str, cwd: str | Path) -> bool:
    """Add or update a remote's URL."""
    if _run_git("remote", "set-url", name, url, cwd=cwd, check=False).returncode == 0:
        return True
    return _run_git("remote", "add", name, url, cwd=cwd, check=False).returncode == 0


def revert(commit: str, cwd: str | Path, mainline: int = 0) -> tuple[bool, str]:
    """Revert a commit, recording the undo as a new commit.

    History is never rewritten: a bad merge is undone by a commit that says so,
    which keeps the archive of what was tried intact.

    Args:
        commit: Commit to revert.
        cwd: Repository.
        mainline: For a merge commit, which parent to treat as the mainline
            (1 = the branch merged into). 0 for an ordinary commit.

    Returns:
        (ok, error).
    """
    args = ["revert", "--no-edit"]
    if mainline:
        args += ["-m", str(mainline)]
    result = _run_git(*args, commit, cwd=cwd, check=False)
    if result.returncode != 0:
        _run_git("revert", "--abort", cwd=cwd, check=False)
        return False, result.stderr.strip()
    return True, ""


def rename_branch(old: str, new: str, cwd: str | Path) -> bool:
    """Move a branch, replacing any branch already at the new name."""
    return _run_git("branch", "-M", old, new, cwd=cwd, check=False).returncode == 0
