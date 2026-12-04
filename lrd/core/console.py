"""Shared terminal output for the CLI and daemon.

One rich Console for the whole process. Rich handles the commodity
concerns: colors auto-disable when piped or under NO_COLOR, widths adapt,
markup degrades to plain text. Keep semantics here (ok/warn/err/info and
outcome colors) so every surface renders consistently.
"""

from typing import Any

from rich.console import Console
from rich.markup import escape as escape  # noqa: F401  (re-export: escape user text in cells)
from rich.panel import Panel
from rich.table import Table
from rich.theme import Theme

_THEME = Theme(
    {
        "ok": "green",
        "warn": "yellow",
        "err": "red bold",
        "info": "cyan",
        "dim": "grey58",
        "accent": "magenta",
        "heading": "bold magenta",
        # Task outcomes
        "success": "green",
        "partial": "yellow",
        "failure": "red",
        # BBS task states
        "pending": "yellow",
        "approved": "cyan",
        "running": "blue",
        "completed": "green",
        "failed": "red",
        "rejected": "red dim",
    }
)

console = Console(theme=_THEME, highlight=False)

# Diagnostics go to stderr: stdout may be piped, redirected, or — for
# `lrd completion` — eval'd by a shell, where stray text is a syntax error.
error_console = Console(theme=_THEME, highlight=False, stderr=True)


def ok(message: str) -> None:
    console.print(f"[ok]✓[/ok] {message}")


def warn(message: str) -> None:
    error_console.print(f"[warn]![/warn] {message}")


def err(message: str) -> None:
    error_console.print(f"[err]✗[/err] {message}")


def info(message: str) -> None:
    console.print(f"[info]›[/info] {message}")


def header(title: str, subtitle: str = "") -> None:
    """A titled panel used as a command/daemon banner."""
    console.print(
        Panel.fit(subtitle or title, title=title if subtitle else None, border_style="accent")
    )


def outcome_markup(outcome: str) -> str:
    """Render a task outcome with its color (success/partial/failure)."""
    style = outcome if outcome in ("success", "partial", "failure") else "dim"
    return f"[{style}]{outcome}[/{style}]"


def state_markup(state: str) -> str:
    """Render a BBS task state with its color."""
    # `awaiting_peer` is not an ordinary state: the work is on somebody else's
    # machine, and a dim word would read as unimportant. It is the opposite.
    style = (
        "accent"
        if state == "awaiting_peer"
        else (
            state
            if state in ("pending", "approved", "running", "completed", "failed", "rejected")
            else "dim"
        )
    )
    return f"[{style}]{state}[/{style}]"


def usage_block(
    command: str,
    commands: dict[str, str],
    examples: tuple[str, ...] = (),
    placeholder: str = "<command>",
) -> int:
    """Render a command group's usage when invoked without a subcommand.

    Args:
        command: The group, e.g. "lrd bbs tasks".
        commands: subcommand -> one-line description.
        examples: Optional example invocations.
        placeholder: What the group expects next.

    Returns:
        1 — a bare group invocation is a usage error.
    """
    console.print(f"[dim]Usage:[/dim] {command} [heading]{placeholder}[/heading]")
    console.print()
    width = max((len(name) for name in commands), default=0)
    for name, description in commands.items():
        console.print(f"  [info]{name:<{width}}[/info]  [dim]{description}[/dim]")
    if examples:
        console.print()
        console.print("[dim]Examples:[/dim]")
        for example in examples:
            console.print(f"  [dim]{example}[/dim]")
    return 1


def table(*columns: str, title: str = "", **kwargs: Any) -> Table:
    """A consistently styled table.

    Cells fold rather than truncate — identifiers (task ids, addresses)
    must stay copyable and greppable.
    """
    t = Table(title=title or None, header_style="heading", border_style="dim", **kwargs)
    for column in columns:
        t.add_column(column, overflow="fold")
    return t
