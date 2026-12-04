"""Framework update management for LRD instances.

Handles pulling updates from parent and root sources,
and contributing improvements back.
"""

import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from lrd.capabilities.lineage import load_lineage, save_lineage


@dataclass
class UpdateStatus:
    """Status of framework updates."""

    parent_behind: int  # Commits behind parent
    root_behind: int  # Commits behind root
    parent_source: str
    root_source: str
    last_parent_sync: datetime
    last_root_sync: datetime
    can_update: bool
    message: str


@dataclass
class UpdateResult:
    """Result of an update operation."""

    success: bool
    source: str
    commits_pulled: int
    message: str
    conflicts: list[str] | None = None


@dataclass
class ContributeResult:
    """Result of a contribution operation."""

    success: bool
    target: str
    branch: str
    message: str


def _run_git(
    *args: str,
    cwd: str | Path,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a git command.

    Args:
        *args: Git command arguments.
        cwd: Working directory.
        check: Whether to raise on non-zero exit.

    Returns:
        Completed process result.
    """
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def _run_git_subtree(
    *args: str,
    cwd: str | Path,
) -> subprocess.CompletedProcess[str]:
    """Run a git subtree command.

    Args:
        *args: Subtree command arguments.
        cwd: Working directory.

    Returns:
        Completed process result.
    """
    return subprocess.run(
        ["git", "subtree", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _get_remote_commit_count(
    repo_url: str,
    local_commit: str,
    cwd: str | Path,
) -> int:
    """Count commits between local and remote.

    This is an approximation - we fetch and compare.

    Args:
        repo_url: Remote repository URL.
        local_commit: Local commit hash to compare from.
        cwd: Working directory.

    Returns:
        Number of commits behind, or -1 if unable to determine.
    """
    # Add temporary remote
    remote_name = f"_check_{hash(repo_url) % 10000}"

    try:
        # Add remote
        _run_git("remote", "add", remote_name, repo_url, cwd=cwd)

        # Fetch
        result = _run_git("fetch", remote_name, "main", "--depth=50", cwd=cwd)
        if result.returncode != 0:
            return -1

        # Count commits
        result = _run_git(
            "rev-list",
            "--count",
            f"{local_commit}..{remote_name}/main",
            cwd=cwd,
        )

        if result.returncode == 0:
            try:
                return int(result.stdout.strip())
            except ValueError:
                return -1

        return -1

    finally:
        # Clean up remote
        _run_git("remote", "remove", remote_name, cwd=cwd)


def check_updates(repo_path: str | Path) -> UpdateStatus:
    """Check for available framework updates.

    Args:
        repo_path: Path to LRD instance repository.

    Returns:
        UpdateStatus with available updates.
    """
    repo_path = Path(repo_path)
    lineage_path = repo_path / "lineage.yaml"

    lineage = load_lineage(lineage_path)
    if lineage is None:
        return UpdateStatus(
            parent_behind=0,
            root_behind=0,
            parent_source="",
            root_source="",
            last_parent_sync=datetime.now(),
            last_root_sync=datetime.now(),
            can_update=False,
            message="No lineage.yaml found - not an LRD instance",
        )

    # Check for updates from parent
    parent_behind = 0
    if lineage.framework.parent_source:
        parent_behind = _get_remote_commit_count(
            lineage.framework.parent_source,
            lineage.framework.parent_commit,
            repo_path,
        )

    # Check for updates from root (if different from parent)
    root_behind = 0
    if (
        lineage.framework.root_source
        and lineage.framework.root_source != lineage.framework.parent_source
    ):
        root_behind = _get_remote_commit_count(
            lineage.framework.root_source,
            lineage.framework.root_commit,
            repo_path,
        )

    # Determine if updates are available
    can_update = parent_behind > 0 or root_behind > 0

    if can_update:
        parts = []
        if parent_behind > 0:
            parts.append(f"{parent_behind} commits from parent")
        if root_behind > 0:
            parts.append(f"{root_behind} commits from root")
        message = f"Updates available: {', '.join(parts)}"
    else:
        message = "Framework is up to date"

    return UpdateStatus(
        parent_behind=max(0, parent_behind),
        root_behind=max(0, root_behind),
        parent_source=lineage.framework.parent_source,
        root_source=lineage.framework.root_source,
        last_parent_sync=lineage.framework.last_parent_sync,
        last_root_sync=lineage.framework.last_root_sync,
        can_update=can_update,
        message=message,
    )


def pull_updates(
    repo_path: str | Path,
    source: Literal["parent", "root", "all"] = "parent",
) -> UpdateResult:
    """Pull framework updates from specified source.

    Args:
        repo_path: Path to LRD instance repository.
        source: Which source to pull from.

    Returns:
        UpdateResult with operation details.
    """
    repo_path = Path(repo_path)
    lineage_path = repo_path / "lineage.yaml"

    lineage = load_lineage(lineage_path)
    if lineage is None:
        return UpdateResult(
            success=False,
            source="",
            commits_pulled=0,
            message="No lineage.yaml found",
        )

    prefix = lineage.framework.subtree_prefix

    results = []

    # Pull from parent
    if source in ("parent", "all") and lineage.framework.parent_source:
        result = _pull_from_source(
            repo_path,
            lineage.framework.parent_source,
            prefix,
            "parent",
        )
        results.append(result)

        if result.success:
            # Update lineage
            lineage.framework.last_parent_sync = datetime.now()
            # Get new commit
            head_result = _run_git("rev-parse", "HEAD", cwd=repo_path)
            if head_result.returncode == 0:
                lineage.framework.parent_commit = head_result.stdout.strip()[:12]

    # Pull from root (if different)
    if (
        source in ("root", "all")
        and lineage.framework.root_source
        and lineage.framework.root_source != lineage.framework.parent_source
    ):
        result = _pull_from_source(
            repo_path,
            lineage.framework.root_source,
            prefix,
            "root",
        )
        results.append(result)

        if result.success:
            lineage.framework.last_root_sync = datetime.now()
            head_result = _run_git("rev-parse", "HEAD", cwd=repo_path)
            if head_result.returncode == 0:
                lineage.framework.root_commit = head_result.stdout.strip()[:12]

    # Save updated lineage
    save_lineage(lineage, lineage_path)

    # Combine results
    if not results:
        return UpdateResult(
            success=False,
            source=source,
            commits_pulled=0,
            message="No valid source to pull from",
        )

    successes = [r for r in results if r.success]
    total_commits = sum(r.commits_pulled for r in successes)

    if all(r.success for r in results):
        return UpdateResult(
            success=True,
            source=source,
            commits_pulled=total_commits,
            message=f"Pulled {total_commits} commits from {source}",
        )
    elif successes:
        failed = [r for r in results if not r.success]
        return UpdateResult(
            success=True,
            source=source,
            commits_pulled=total_commits,
            message=f"Partial success: {failed[0].message}",
            conflicts=failed[0].conflicts if failed else None,
        )
    else:
        return UpdateResult(
            success=False,
            source=source,
            commits_pulled=0,
            message=results[0].message,
            conflicts=results[0].conflicts,
        )


def _pull_from_source(
    repo_path: Path,
    source_url: str,
    prefix: str,
    source_name: str,
) -> UpdateResult:
    """Pull subtree updates from a specific source.

    Args:
        repo_path: Path to repository.
        source_url: Source repository URL.
        prefix: Subtree prefix (usually "lrd").
        source_name: Name for logging ("parent" or "root").

    Returns:
        UpdateResult for this pull.
    """
    # Check for uncommitted changes
    status = _run_git("status", "--porcelain", cwd=repo_path)
    if status.stdout.strip():
        return UpdateResult(
            success=False,
            source=source_name,
            commits_pulled=0,
            message="Uncommitted changes - please commit or stash first",
        )

    # Pull via subtree
    result = _run_git_subtree(
        "pull",
        f"--prefix={prefix}",
        source_url,
        "main",
        "--squash",
        cwd=repo_path,
    )

    if result.returncode == 0:
        # Count commits (approximation from output)
        commits = 1 if "Squash commit" in result.stdout else 0
        return UpdateResult(
            success=True,
            source=source_name,
            commits_pulled=commits,
            message=f"Successfully pulled from {source_name}",
        )
    elif "CONFLICT" in result.stdout or "conflict" in result.stderr.lower():
        # Extract conflict files
        conflicts = []
        for line in result.stdout.split("\n"):
            if "CONFLICT" in line:
                conflicts.append(line)

        return UpdateResult(
            success=False,
            source=source_name,
            commits_pulled=0,
            message="Merge conflicts detected - manual resolution required",
            conflicts=conflicts,
        )
    else:
        return UpdateResult(
            success=False,
            source=source_name,
            commits_pulled=0,
            message=f"Pull failed: {result.stderr or result.stdout}",
        )


def contribute(
    repo_path: str | Path,
    target: Literal["parent", "root"] = "parent",
    branch_name: str | None = None,
) -> ContributeResult:
    """Push framework improvements to parent or root.

    This creates a branch in the target repo for review.

    Args:
        repo_path: Path to LRD instance repository.
        target: Where to contribute ("parent" or "root").
        branch_name: Name for the contribution branch.

    Returns:
        ContributeResult with operation details.
    """
    repo_path = Path(repo_path)
    lineage_path = repo_path / "lineage.yaml"

    lineage = load_lineage(lineage_path)
    if lineage is None:
        return ContributeResult(
            success=False,
            target="",
            branch="",
            message="No lineage.yaml found",
        )

    # Determine target URL
    if target == "parent":
        target_url = lineage.framework.parent_source
    else:
        target_url = lineage.framework.root_source

    if not target_url:
        return ContributeResult(
            success=False,
            target=target,
            branch="",
            message=f"No {target} source configured",
        )

    # Generate branch name
    if branch_name is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M")
        branch_name = f"contribute/{lineage.name}/{timestamp}"

    prefix = lineage.framework.subtree_prefix

    # Push via subtree
    result = _run_git_subtree(
        "push",
        f"--prefix={prefix}",
        target_url,
        branch_name,
        cwd=repo_path,
    )

    if result.returncode == 0:
        return ContributeResult(
            success=True,
            target=target,
            branch=branch_name,
            message=f"Pushed to {target} as branch '{branch_name}'. Create a PR to merge.",
        )
    else:
        return ContributeResult(
            success=False,
            target=target,
            branch=branch_name,
            message=f"Push failed: {result.stderr or result.stdout}",
        )


def add_root_remote(
    repo_path: str | Path,
    root_url: str,
) -> bool:
    """Add root repository as a remote for pulling community updates.

    Args:
        repo_path: Path to LRD instance repository.
        root_url: URL of the root lrd-core repository.

    Returns:
        True if added successfully.
    """
    repo_path = Path(repo_path)
    lineage_path = repo_path / "lineage.yaml"

    lineage = load_lineage(lineage_path)
    if lineage is None:
        return False

    # Update lineage with root source
    if not lineage.framework.root_source:
        lineage.framework.root_source = root_url
        lineage.framework.root_commit = ""
        lineage.framework.last_root_sync = datetime.now()
        save_lineage(lineage, lineage_path)

    # Add git remote
    _run_git("remote", "add", "lrd-core", root_url, cwd=repo_path)

    return True
