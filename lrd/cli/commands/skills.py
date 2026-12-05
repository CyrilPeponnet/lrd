"""`lrd skills` — SKILL.md files, per the Agent Skills open standard.

`create` writes the frontmatter for you, which matters because the standard
admits only six top-level fields and a compliant harness rejects anything
else; LRD's extras belong under `metadata`.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from lrd.cli._complete import bundled_skill_names, skill_names
from lrd.cli._format import _plural, _split_list
from lrd.cli.commands.daemon import _declared_capabilities
from lrd.cli.registry import arg, command, group
from lrd.cli.ui import console, err, nothing, ok

group(
    "skills",
    help="Manage skills",
    examples=(
        "lrd skills show memory",
        "lrd skills create deploy --description '...' --content -",
    ),
)


@command(
    "skills create",
    help="Create a skill with correct frontmatter",
    args=[
        arg("name", help="Skill name (kebab-case)", completer=skill_names),
        arg("--description", required=True, help="What it does and when to use it"),
        arg("--content", required=True, help="Skill body in markdown ('-' reads stdin)"),
        arg("--triggers", help="Comma-separated activation keywords"),
        arg("--category", default="domain", help="Skill category (default: domain)"),
        arg("--requires", help="Comma-separated skill dependencies"),
        arg("--license", help="License name or bundled file reference"),
        arg(
            "--compatibility",
            help="Environment it needs, e.g. 'Requires kubectl and cluster access'",
        ),
    ],
)
def cmd_skills_create(args: argparse.Namespace) -> int:
    """Create a skill from the CLI, with correct frontmatter.

    Args:
        args: Parsed arguments with name, description, content, triggers,
            category, requires.

    Returns:
        Exit code.
    """
    from lrd.capabilities.skills import create_skill
    from lrd.core.console import ok

    content = sys.stdin.read() if args.content == "-" else args.content
    if not content.strip():
        err("Empty content: pass --content TEXT, or --content - to read stdin.")
        return 1

    if os.environ.get("LRD_CONFINED"):
        err(
            "Skills are part of the harness, which a confined run cannot change in place:"
            " record the procedure with `lrd memory add --file procedures/<topic>`."
        )
        return 1
    skill = create_skill(
        skills_path=Path(args.data_path) / "skills",
        name=args.name,
        description=args.description,
        triggers=_split_list(args.triggers),
        content=content,
        category=args.category,
        requirements=_split_list(args.requires),
        license=args.license or "",
        compatibility=args.compatibility or "",
    )
    ok(f"Created skill {skill.name} at {skill.path}")
    return 0


@command(
    "skills list",
    help="List available skills",
    args=[
        arg("--category", choices=["core", "domain"], help="Filter by category"),
    ],
)
def cmd_skills_list(args: argparse.Namespace) -> int:
    """List available skills.

    Args:
        args: Parsed arguments with optional category filter.

    Returns:
        Exit code.
    """
    from lrd.capabilities.skills import load_skills

    data_path = Path(args.data_path)
    skills_path = data_path / "skills"
    category = getattr(args, "category", None)

    skills = load_skills(skills_path)

    if category:
        skills = [s for s in skills if s.metadata.get("category") == category]

    if not skills:
        return nothing("No skills found.")

    from lrd.core.capability import unmet
    from lrd.core.console import console, escape, table

    declared = _declared_capabilities(getattr(args, "config", "config.yaml"))
    t = table("Category", "Skill", "Status", "Description", title=_plural(len(skills), "skill"))
    withheld = 0
    for skill in skills:
        missing = unmet(skill.needs, declared)
        if missing:
            withheld += 1
            status = f"[warn]needs {escape(', '.join(missing))}[/warn]"
        else:
            status = "[ok]ready[/ok]"
        t.add_row(
            f"[dim]{escape(str(skill.metadata.get('category', 'unknown')))}[/dim]",
            f"[info]{escape(skill.name)}[/info]",
            status,
            escape(skill.description[:80]),
        )
    console.print(t)
    if withheld:
        console.print(
            f"[dim]{withheld} withheld from runs — install what they need, or declare it"
            " in daemon.capabilities[/dim]"
        )

    return 0


@command(
    "skills show",
    help="Show a skill's content",
    args=[
        arg("skill_name", help="Skill name to show"),
    ],
)
def cmd_skills_show(args: argparse.Namespace) -> int:
    """Show a specific skill's content.

    Args:
        args: Parsed arguments with skill name.

    Returns:
        Exit code.
    """
    from lrd.capabilities.skills import load_skills

    data_path = Path(args.data_path)
    skills_path = data_path / "skills"
    skill_name = args.skill_name

    skills = load_skills(skills_path, level=2)
    skill = next((s for s in skills if s.name == skill_name), None)

    if not skill:
        from lrd.core.console import err

        err(f"Skill not found: {skill_name}")
        return 1

    from lrd.core.console import console, escape

    console.print(f"[heading]{escape(skill.name)}[/heading]")
    console.print(f"[dim]Category:[/dim] {escape(str(skill.metadata.get('category', 'unknown')))}")
    if skill.triggers:
        console.print(f"[dim]Triggers:[/dim] [dim]{escape(', '.join(skill.triggers))}[/dim]")
    console.print()
    console.print(escape(skill.content))

    return 0


@command(
    "skills install",
    help="Install a skill that ships with LRD but is not a default",
    args=[
        arg(
            "name",
            nargs="?",
            help="Bundled skill to install; omit to list what is available",
            completer=bundled_skill_names,
        ),
    ],
    examples=["lrd skills install fleet", "lrd skills install"],
)
def cmd_skills_install(args: argparse.Namespace) -> int:
    """Install one of the bundled skills this instance did not get by default.

    Four skills are installed everywhere, because the self-improvement loop
    does not close without them. The rest ship but wait to be asked for:
    `fleet` is noise on an instance with no remote, and the domain skills
    declare reach — kubectl, a Prometheus — that no template can honestly
    claim on a machine it has never seen.

    Args:
        args: Parsed arguments (name).

    Returns:
        Exit code.
    """
    from lrd.capabilities.skills import bundled_skills, install_core_skills, load_skills

    skills_path = Path(args.data_path) / "skills"
    available = bundled_skills()
    if not available:
        err("No bundled skills found — is the package installed correctly?")
        return 1

    installed = {skill.name for skill in load_skills(skills_path, level=2)}

    if not args.name:
        console.print("[heading]Bundled skills[/heading]")
        width = max(len(n) for n in available)
        for name, kind in sorted(available.items(), key=lambda kv: (kv[1], kv[0])):
            mark = "[ok]installed[/ok]" if name in installed else "[dim]available[/dim]"
            console.print(f"  {name:<{width}}  [dim]{kind:<6}[/dim]  {mark}")
        console.print()
        console.print("[dim]lrd skills install <name>[/dim]")
        return 0

    if args.name not in available:
        err(f"No bundled skill named {args.name!r}")
        console.print(f"[dim]available: {', '.join(sorted(available))}[/dim]")
        return 1
    if args.name in installed:
        return nothing(f"{args.name} is already installed")

    before = installed
    install_core_skills(skills_path, extras=[args.name])
    after = {skill.name for skill in load_skills(skills_path, level=2)}
    if args.name not in after:
        err(f"Could not install {args.name}")
        return 1
    for name in sorted(after - before):
        ok(f"installed {name}")
    return 0
