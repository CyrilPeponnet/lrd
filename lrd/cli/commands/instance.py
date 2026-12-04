"""Lineage: `create`, `update`, `contribute`, `lineage`.

An instance is a git repository with a parent, so these four are one subject
even though none of them shares a command prefix: `create` makes a child,
`update` pulls the parent's framework down by subtree, `contribute` pushes an
improvement back up, and `lineage` shows the resulting tree.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import cast

from lrd.cli._constants import ContributeTarget, UpdateSource
from lrd.cli.registry import arg, command
from lrd.cli.ui import err, nothing, ok


def _instance_root(args: argparse.Namespace) -> Path:
    """The instance repo — where `lineage.yaml` and the framework subtree live.

    `contribute`, `lineage` and `update` resolved this as the current working
    directory, which is right from the instance directory and nowhere else.
    Every other command honours `--data-path` / `LRD_DATA_PATH`, and the CLI
    is documented as working from a task's work dir — which is where an agent
    runs it, and precisely where the cwd is not the instance.
    `lrd lineage --data-path <instance>/data` answered "this may not be an LRD
    instance" about an instance whose `lineage.yaml` was one directory up.

    The data directory is `<instance>/data`, so the root is its parent. The
    default `--data-path` is the relative `data`, whose parent is the cwd, so
    a run from the instance directory behaves exactly as it always did.
    """
    return Path(getattr(args, "data_path", None) or "data").resolve().parent


@command(
    "contribute",
    help="Contribute to parent/root",
    args=[
        arg("--target", default="parent", choices=["parent", "root"], help="Where to contribute"),
        arg("--branch", help="Branch name for contribution"),
    ],
)
def cmd_contribute(args: argparse.Namespace) -> int:
    """Contribute improvements back to parent or root.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.update import contribute

    repo_path = _instance_root(args)
    target = args.target or "parent"

    print(f"Contributing to {target}...")

    result = contribute(
        repo_path,
        target=cast(ContributeTarget, target),
        branch_name=args.branch if hasattr(args, "branch") and args.branch else None,
    )

    if result.success:
        ok(f"\nSuccess: {result.message}")
        print(f"\nBranch: {result.branch}")
        print("\nTo complete the contribution:")
        print(f"  gh pr create --repo <{target}-repo> --head {result.branch}")
        return 0
    else:
        err(f"\nFailed: {result.message}")
        return 1


@command(
    "create",
    help="Create new LRD instance",
    args=[
        arg("name", help="Instance name"),
        arg("--role", required=True, help="Role description for persona generation"),
        arg("--parent", help="Parent repository URL (defaults to current repo)"),
        arg("--output", "-o", help="Output directory (defaults to name)"),
        arg("--skip-persona", action="store_true", help="Skip LLM persona generation"),
    ],
)
def cmd_create(args: argparse.Namespace) -> int:
    """Create a new LRD instance.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.create import create_instance

    name = args.name
    role = args.role

    print(f"Creating LRD instance: {name}")
    print(f"Role: {role}")

    # Determine parent
    parent_repo = args.parent if hasattr(args, "parent") and args.parent else None

    result = create_instance(
        name=name,
        role=role,
        target_dir=args.output if hasattr(args, "output") and args.output else None,
        parent_repo=parent_repo,
        skip_persona_generation=args.skip_persona if hasattr(args, "skip_persona") else False,
    )

    if result.success:
        print("\nInstance created successfully!")
        print(f"  Path: {result.path}")
        if result.agent:
            print(f"  Agent: {result.agent.name}")
            print(f"  Fingerprint: {result.agent.fingerprint}")
        if result.lineage:
            print(f"  Generation: {result.lineage.generation}")
        print("\nNext steps:")
        print(f"  1. cd {result.path}")
        print("  2. Set up API key:")
        print("     export ANTHROPIC_API_KEY='sk-...'")
        print("     # Or set up encrypted vault (see docs)")
        print("  3. Run: python -m lrd 'your goal'")
        return 0
    else:
        print(f"\nCreation failed: {result.error}")
        return 1


@command(
    "lineage",
    help="Show lineage info",
    args=[
        arg("--tree", action="store_true", help="Show full lineage tree"),
    ],
)
def cmd_lineage(args: argparse.Namespace) -> int:
    """Show lineage information.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.lineage import get_lineage_tree, load_lineage

    repo_path = _instance_root(args)
    lineage_path = repo_path / "lineage.yaml"

    lineage = load_lineage(lineage_path)

    if lineage is None:
        return nothing("No lineage.yaml found - this may not be an LRD instance")

    from lrd.core.console import console, escape, header

    if args.tree:
        header("Lineage Tree")
        console.print(escape(get_lineage_tree(lineage)))
    else:
        header("Lineage")
        console.print(f"[dim]Name:[/dim]       [info]{escape(lineage.name)}[/info]")
        console.print(f"[dim]ID:[/dim]         {escape(lineage.id)}")
        console.print(f"[dim]Generation:[/dim] {lineage.generation}")
        console.print(f"[dim]Created:[/dim]    {lineage.created.date()}")

        if lineage.parent:
            console.print(
                f"[dim]Parent:[/dim]     {escape(lineage.parent.name)} "
                f"[dim]({escape(lineage.parent.repo)})[/dim]"
            )

        console.print(
            f"[dim]Framework:[/dim]  {escape(lineage.framework.subtree_prefix)}/ "
            f"[dim]from {escape(lineage.framework.parent_source)}[/dim]"
        )
        if lineage.framework.root_source != lineage.framework.parent_source:
            console.print(f"[dim]Root:[/dim]       {escape(lineage.framework.root_source)}")

        if lineage.children:
            console.print(
                f"[dim]Children:[/dim]   {', '.join(escape(c.name) for c in lineage.children)}"
            )

    return 0


@command(
    "update",
    help="Check/pull framework updates",
    args=[
        arg("--check", action="store_true", help="Check for available updates"),
        arg("--pull", action="store_true", help="Pull available updates"),
        arg(
            "--source",
            default="parent",
            choices=["parent", "root", "all"],
            help="Source to pull from",
        ),
    ],
)
def cmd_update(args: argparse.Namespace) -> int:
    """Check for or pull framework updates.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.update import check_updates, pull_updates

    repo_path = _instance_root(args)

    if args.check:
        # Check mode
        print("Checking for framework updates...")
        status = check_updates(repo_path)

        print("\nFramework Status:")
        print(f"  Parent source: {status.parent_source or '(none)'}")
        if status.root_source and status.root_source != status.parent_source:
            print(f"  Root source: {status.root_source}")

        print("\nUpdates:")
        if status.parent_behind > 0:
            print(f"  - {status.parent_behind} commits available from parent")
        if status.root_behind > 0:
            print(f"  - {status.root_behind} commits available from root")

        if not status.can_update:
            print("  Framework is up to date")

        print("\nLast sync:")
        print(f"  Parent: {status.last_parent_sync.date()}")
        if status.root_source:
            print(f"  Root: {status.last_root_sync.date()}")

        return 0

    elif args.pull:
        # Pull mode
        source = args.source or "parent"
        print(f"Pulling updates from {source}...")

        # argparse enforces `choices`, so the value is one of the literals the
        # callee accepts — the narrowing is real, mypy just cannot see argparse
        result = pull_updates(repo_path, source=cast(UpdateSource, source))

        if result.success:
            ok(f"\nSuccess: {result.message}")
            if result.commits_pulled > 0:
                print(f"  Commits pulled: {result.commits_pulled}")
            return 0
        else:
            err(f"\nFailed: {result.message}")
            if result.conflicts:
                print("\nConflicts:")
                for conflict in result.conflicts:
                    print(f"  - {conflict}")
            return 1

    else:
        print("Use --check to check for updates or --pull to pull updates")
        return 1
