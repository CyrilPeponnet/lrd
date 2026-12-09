"""Git operations wrapper.

Provides a clean interface for common git operations used by LRD.

**Which repository a command runs in is LRD's decision, never the work
tree's.** The daemon runs git, unconfined, in directories a confined executor
wrote. Left to itself, git finds its repository through the `.git` it meets
on the way up, and through a worktree gitdir's `commondir`: a run that
rewrote either chooses the config the daemon's next command reads, and with
it `core.fsmonitor`, hooks, filters and remotes, i.e. code run outside the
sandbox and a push sent anywhere.

So once a process has said which repositories it trusts (`trust`), every
command is pinned (`locate`): `GIT_DIR` and `GIT_WORK_TREE` come from those
repositories' own records. A linked worktree is recognised only if exactly
one gitdir there names it back, its `.git` file names that gitdir, and that
gitdir's `commondir` names the repository it is in; anything else is
refused. Every command also runs
with fsmonitor, hooks, submodule recursion and replace refs off (`SAFE`).
A process that trusts nothing (a test, `lrd create`) runs git as git does.
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: Off for every command LRD runs: what a repository's own files could
#: otherwise make git execute or substitute.
SAFE = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "submodule.recurse=false",
    "-c",
    "diff.ignoreSubmodules=all",
    "-c",
    "status.submoduleSummary=false",
)

#: Commands that make a repository rather than run in one.
_UNPINNED = frozenset({"init", "clone", "ls-remote", "version"})

#: Variables that say where the repository is.
_LOCATION = frozenset(
    {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
    }
)

_TRUSTED: list[str] = []


def trust(*commons: str | Path) -> None:
    """Pin every later command in this process to these git directories."""
    for common in commons:
        real = os.path.realpath(str(common))
        if real not in _TRUSTED:
            _TRUSTED.append(real)


def forget_trust() -> None:
    """Back to plain git (tests)."""
    _TRUSTED.clear()


def trusted() -> tuple[str, ...]:
    return tuple(_TRUSTED)


@dataclass(frozen=True)
class Repo:
    gitdir: Path
    common: Path
    worktree: Path | None


def _real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def locate(cwd: str | Path) -> Repo | None:
    """The trusted repository `cwd` belongs to, or None.

    The trusted repositories' records are read first: a directory one of them
    records as a worktree is that worktree, whatever is on disk there now, and
    a missing or rewritten `.git` makes it refused, never a reason to look
    further up (where the instance's `main` is). Otherwise the first `.git`
    on the way up decides, and an untrusted one means "not ours".
    """
    records = _worktree_records()
    start = Path(cwd).absolute()
    for directory in (start, *start.parents):
        real = os.path.realpath(str(directory))
        link = directory / ".git"
        claims = records.get(os.path.realpath(str(link)), [])
        if claims:
            return _linked(directory, link, claims)
        if real in _TRUSTED and _real_dir(directory):
            if (directory / "commondir").exists():
                return None
            return Repo(Path(real), Path(real), None)  # a git dir itself (bare, or inside .git)
        if link.is_symlink() or link.is_file():
            return None  # a link no trusted repository records
        if link.is_dir():
            common = os.path.realpath(str(link))
            # A `commondir` in a main git directory moves the repository
            # somewhere else entirely, and git honours it.
            if common not in _TRUSTED or (link / "commondir").exists():
                return None
            return Repo(Path(common), Path(common), directory)
    return None


def _worktree_records() -> dict[str, list[tuple[Path, Path]]]:
    """Every linked worktree the trusted repositories record: the real path
    of the `.git` it should have, to (its gitdir, the repository)."""
    records: dict[str, list[tuple[Path, Path]]] = {}
    for trusted_dir in _TRUSTED:
        worktrees = Path(trusted_dir) / "worktrees"
        if not _real_dir(worktrees):
            continue
        for candidate in worktrees.iterdir():
            if not _real_dir(candidate):
                continue
            try:
                back = (candidate / "gitdir").read_text().strip()
            except OSError:
                continue
            target = back if Path(back).is_absolute() else str(candidate / back)
            records.setdefault(os.path.realpath(target), []).append(
                (candidate, Path(trusted_dir))
            )
    return records


def _linked(top: Path, link: Path, claims: list[tuple[Path, Path]]) -> Repo | None:
    if len(claims) != 1 or link.is_symlink() or not link.is_file():
        return None
    gitdir, common = claims[0]
    try:
        named = link.read_text().strip().removeprefix("gitdir:").strip()
    except OSError:
        return None
    named = named if Path(named).is_absolute() else str(top / named)
    if os.path.realpath(named) != os.path.realpath(str(gitdir)):
        return None
    # Git takes the common directory from this file whatever the
    # environment says, so it must name the repository it sits in.
    try:
        commondir = (gitdir / "commondir").read_text().strip()
    except OSError:
        return None
    commondir = commondir if Path(commondir).is_absolute() else str(gitdir / commondir)
    if os.path.realpath(commondir) != os.path.realpath(str(common)):
        return None
    return Repo(gitdir, common, top)


def pinned_env(cwd: str | Path) -> dict[str, str] | None:
    """The environment that pins git to `cwd`'s trusted repository, or None."""
    repo = locate(cwd)
    if repo is None:
        return None
    env = {"GIT_DIR": str(repo.gitdir), "GIT_NO_REPLACE_OBJECTS": "1"}
    if repo.worktree is not None:
        env["GIT_WORK_TREE"] = str(repo.worktree)
    return env


def _environment(
    args: tuple[str, ...], cwd: str | Path | None, extra: dict[str, str] | None
) -> dict[str, str] | str:
    """The environment for one command, or why it is refused."""
    # Where the repository is comes from here or from git's own search,
    # never from whatever this process inherited.
    base = {k: v for k, v in os.environ.items() if k not in _LOCATION}
    base.update(extra or {})
    if not _TRUSTED or cwd is None or (args and args[0] in _UNPINNED):
        return base
    pinned = pinned_env(cwd)
    if pinned is None:
        return f"refused: {cwd} is not in a repository LRD trusts"
    return {**base, **pinned}


def _run_git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command, pinned and hardened (see the module docstring).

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

    def refused(why: str) -> subprocess.CompletedProcess[str]:
        if check:
            raise subprocess.CalledProcessError(128, ["git", *args], "", why)
        return subprocess.CompletedProcess(["git", *args], 128, "", why)

    if cwd is not None and not Path(cwd).is_dir():
        # A missing directory is "not a repo", not a crash: callers point at
        # data paths that may not exist yet (a fresh instance, a wrong
        # --data-path) and every one of them already handles failure.
        return refused(f"no such directory: {cwd}")
    environment = _environment(args, cwd, env)
    if isinstance(environment, str):
        return refused(environment)
    return subprocess.run(
        ["git", *SAFE, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        input=stdin,
        env=environment,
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
    _drop_gitlinks(cwd)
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


def _drop_gitlinks(cwd: str | Path | None) -> None:
    """Unstage every nested repository `add -A` picked up.

    A directory holding a `.git` is staged as a gitlink (a submodule), and
    git later recurses into it with that repository's own config. Nothing
    LRD commits is ever a submodule.
    """
    staged = _run_git("ls-files", "--stage", "-z", cwd=cwd, check=False)
    links = [
        entry.split("\t", 1)[1]
        for entry in staged.stdout.split("\0")
        if entry.startswith("160000 ") and "\t" in entry
    ]
    if links:
        _run_git("rm", "--cached", "-f", "-q", "-r", "--", *links, cwd=cwd, check=False)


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
    if _TRUSTED:
        # Made here, by this process: as trusted as the repositories it was
        # told about.
        trust(path if bare else path / ".git")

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
        environment = _environment(("cat-file",), cwd, None)
        if isinstance(environment, str):
            return {}
        batch = subprocess.run(
            ["git", *SAFE, "cat-file", "--batch"],
            cwd=str(cwd),
            input="\n".join(oid for oid, _ in order).encode(),
            capture_output=True,
            check=False,
            env=environment,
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


def ls_remote(remote: str, pattern: str, cwd: str | Path) -> tuple[bool, dict[str, str], str]:
    """Refs a remote advertises under `pattern`, as ref -> object id. Returns (ok, refs, error)."""
    result = _run_git("ls-remote", "--refs", remote, pattern, cwd=cwd, check=False)
    if result.returncode != 0:
        return False, {}, result.stderr.strip()
    refs = {}
    for line in result.stdout.splitlines():
        oid, _, ref = line.partition("\t")
        if ref:
            refs[ref.strip()] = oid.strip()
    return True, refs, ""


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


def adopt_objects(work_dir: str | Path, objects: Path, branch: str) -> str:
    """Take a confined task's objects into its repository, checked.

    The task wrote its objects to a directory of its own. They come in
    through `pack-objects | index-pack`, and `index-pack` names every
    object by hashing its content, so a file planted under another object's
    name lands under its own and replaces nothing. Then the worktree is put
    back on `branch` (its `HEAD` was the task's to write), and the branch
    must be whole in the repository. "" when it is, else why not.
    """
    import shutil

    if objects.is_symlink():
        objects.unlink()
        return "refused: the run's object directory is a link"
    for here, dirs, names in os.walk(objects, followlinks=False):
        for name in [*dirs, *names]:
            if (Path(here) / name).is_symlink():
                shutil.rmtree(objects, ignore_errors=True)
                return f"refused: the run's objects hold a link ({name})"
    # `info/alternates` would add another repository's objects to what is
    # listed, packed and stored here: objects are content, never pointers.
    shutil.rmtree(objects / "info", ignore_errors=True)
    if objects.is_dir() and any(objects.iterdir()):
        private = {"GIT_OBJECT_DIRECTORY": str(objects), "GIT_ALTERNATE_OBJECT_DIRECTORIES": ""}
        listed = _run_git(
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname)",
            cwd=work_dir,
            env=private,
            check=False,
        )
        if listed.returncode != 0:
            return f"could not list the run's objects: {listed.stderr.strip()}"
        if listed.stdout.strip():
            pack_env = _environment(("pack-objects",), work_dir, private)
            store_env = _environment(("index-pack",), work_dir, None)
            if isinstance(pack_env, str) or isinstance(store_env, str):
                return "refused: the work directory is not a trusted worktree"
            packed = subprocess.run(
                ["git", *SAFE, "pack-objects", "--stdout"],
                cwd=work_dir,
                input=listed.stdout.encode(),
                capture_output=True,
                env=pack_env,
                check=False,
            )
            if packed.returncode != 0:
                return f"could not pack the run's objects: {packed.stderr.decode().strip()}"
            stored = subprocess.run(
                ["git", *SAFE, "index-pack", "--stdin"],
                cwd=work_dir,
                input=packed.stdout,
                capture_output=True,
                env=store_env,
                check=False,
            )
            if stored.returncode != 0:
                return f"could not store the run's objects: {stored.stderr.decode().strip()}"
        shutil.rmtree(objects, ignore_errors=True)
    _run_git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=work_dir, check=False)
    whole = _run_git(
        "rev-list", "--objects", "--quiet", f"refs/heads/{branch}", cwd=work_dir, check=False
    )
    if whole.returncode != 0:
        return f"{branch} names objects the repository does not have"
    return ""
