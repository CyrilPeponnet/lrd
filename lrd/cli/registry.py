"""The command registry: declare a command, don't wire it.

`__main__.py` grew to 4,302 lines because every command was three things in
three places — a handler, a block of `add_parser`/`add_argument` calls several
hundred lines away, and an entry in a hand-maintained `COMMAND_GROUPS` table
for the usage text. Adding a subcommand meant editing all three and hoping the
completion script kept up. Seventy-seven parsers and a hundred and twenty-six
arguments later, nobody could see the shape of the CLI by reading it.

Here a command declares itself, beside its own code:

    @command(
        "bbs tasks list",
        help="List tasks on the board",
        args=[
            arg("--state", choices=STATES, help="Filter by state"),
            arg("--json", action="store_true", help="Machine-readable output"),
        ],
    )
    def bbs_tasks_list(args: Namespace) -> int:
        ...

The parser, the help, the group usage block and the shell completion are all
derived from that one declaration. Nothing else has to be told.

Groups — the intermediate nodes like `bbs` or `bbs tasks` — carry only help
text and examples:

    group("bbs tasks", help="List, approve, reject and inspect tasks")

A group with no registered children is a bug, and `validate()` says so rather
than letting `lrd bbs tasks` dead-end at runtime.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

#: A command handler: takes parsed args, returns a process exit code.
Handler = Callable[[argparse.Namespace], int]


@dataclass(frozen=True)
class Arg:
    """One argparse argument, declared next to the command that uses it.

    `flags` is empty for a positional; `kwargs` passes straight through to
    `add_argument`, so anything argparse accepts works here without this
    module having to know about it.
    """

    flags: tuple[str, ...]
    kwargs: dict[str, Any]
    #: Called with the partial word to offer shell completions. Registered
    #: with argcomplete when the parser is built, so a dynamic completion —
    #: task ids, peer names, skill names — lives with the argument it
    #: completes rather than in a separate table that drifts.
    completer: Callable[..., Iterable[str]] | None = None

    @property
    def name(self) -> str:
        """What this argument is called in the parsed namespace."""
        if "dest" in self.kwargs:
            return str(self.kwargs["dest"])
        if not self.flags:
            return ""
        longest = max(self.flags, key=len)
        return longest.lstrip("-").replace("-", "_")


def arg(
    *flags: str,
    completer: Callable[..., Iterable[str]] | None = None,
    **kwargs: Any,
) -> Arg:
    """Declare an argument. Positional when no flags are given."""
    return Arg(flags=flags, kwargs=kwargs, completer=completer)


@dataclass(frozen=True)
class Command:
    """A leaf: something `lrd` can actually run."""

    path: tuple[str, ...]
    handler: Handler
    help: str = ""
    description: str = ""
    args: tuple[Arg, ...] = ()
    aliases: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    #: Extra namespace values, for commands that share a handler and differ
    #: only by a constant — `connector add webhook` vs `connector add cron`.
    defaults: dict[str, Any] = field(default_factory=dict)
    hidden: bool = False
    #: Administrative: run from inside a task only when that task was
    #: requested by an operator (`federation.commands.task_authority`).
    operator_only: bool = False

    @property
    def name(self) -> str:
        return self.path[-1]

    @property
    def parent(self) -> tuple[str, ...]:
        return self.path[:-1]

    @property
    def full(self) -> str:
        return " ".join(("lrd", *self.path))


@dataclass(frozen=True)
class Group:
    """An intermediate node: `bbs`, or `bbs tasks`. Runs nothing itself."""

    path: tuple[str, ...]
    help: str = ""
    description: str = ""
    examples: tuple[str, ...] = ()
    #: What the placeholder reads as in the usage block — `<command>` for
    #: most groups, but `connector add` takes a *type*, and saying so is the
    #: difference between a helpful usage line and a confusing one.
    placeholder: str = "<command>"

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else "lrd"

    @property
    def full(self) -> str:
        return " ".join(("lrd", *self.path))


class Registry:
    """Every command and group in one place, assembled by import.

    Kept as a class rather than module globals so tests can build an isolated
    one instead of mutating process state — a registry that can only ever be
    the real one makes its own tests awkward, and awkward tests get skipped.
    """

    def __init__(self) -> None:
        self.commands: dict[tuple[str, ...], Command] = {}
        self.groups: dict[tuple[str, ...], Group] = {}

    # --- registration ----------------------------------------------------

    def add_command(self, cmd: Command) -> None:
        if cmd.path in self.commands:
            raise ValueError(f"duplicate command: {' '.join(cmd.path)}")
        if cmd.path in self.groups:
            raise ValueError(f"{' '.join(cmd.path)} is already a group")
        self.commands[cmd.path] = cmd

    def add_group(self, grp: Group) -> None:
        if grp.path in self.commands:
            raise ValueError(f"{' '.join(grp.path)} is already a command")
        # Re-declaring a group is allowed and takes the richer text, so a
        # group can be declared beside whichever module cares most about it.
        existing = self.groups.get(grp.path)
        if existing and not grp.help and existing.help:
            return
        self.groups[grp.path] = grp

    # --- queries ---------------------------------------------------------

    def children(self, path: tuple[str, ...]) -> list[Command | Group]:
        """Direct children of a node, groups first then commands, each sorted."""
        depth = len(path) + 1
        groups = [g for p, g in self.groups.items() if len(p) == depth and p[:-1] == path]
        commands = [
            c
            for p, c in self.commands.items()
            if len(p) == depth and p[:-1] == path and not c.hidden
        ]
        return [
            *sorted(groups, key=lambda g: g.name),
            *sorted(commands, key=lambda c: c.name),
        ]

    def child_help(self, path: tuple[str, ...]) -> dict[str, str]:
        """`{name: help}` for a node's children, for a usage block."""
        return {child.name: child.help for child in self.children(path)}

    def tree(self) -> list[tuple[str, ...]]:
        """Every command path, sorted — the completion source of truth."""
        return sorted(self.commands)

    def find(self, path: Sequence[str]) -> Command | Group | None:
        key = tuple(path)
        return self.commands.get(key) or self.groups.get(key)

    # --- integrity -------------------------------------------------------

    def validate(self) -> list[str]:
        """Problems that would only show up as a confusing runtime CLI.

        Called by the test suite rather than at import: a broken registry
        should fail the build, not the user's next command.
        """
        problems: list[str] = []

        for path, cmd in sorted(self.commands.items()):
            for i in range(1, len(path)):
                if path[:i] not in self.groups:
                    problems.append(
                        f"{cmd.full}: no group declared for " f"{' '.join(('lrd', *path[:i]))}"
                    )
            if not cmd.help:
                problems.append(f"{cmd.full}: no help text")
            seen: set[str] = set()
            for a in cmd.args:
                if a.name and a.name in seen:
                    problems.append(f"{cmd.full}: duplicate argument {a.name!r}")
                seen.add(a.name)

        for path, grp in sorted(self.groups.items()):
            if not self.children(path):
                problems.append(f"{grp.full}: group with no commands")
            if not grp.help:
                problems.append(f"{grp.full}: no help text")

        return problems


#: The process-wide registry. Command modules populate it on import.
REGISTRY = Registry()


def command(
    path: str,
    *,
    help: str = "",  # noqa: A002 — mirrors argparse's own keyword
    description: str = "",
    args: Sequence[Arg] = (),
    aliases: Sequence[str] = (),
    examples: Sequence[str] = (),
    defaults: dict[str, Any] | None = None,
    hidden: bool = False,
    operator_only: bool = False,
    registry: Registry | None = None,
) -> Callable[[Handler], Handler]:
    """Register the decorated function as `lrd <path>`.

    The handler is returned unchanged, so it stays an ordinary function that
    tests can call directly with a namespace.
    """

    def decorate(handler: Handler) -> Handler:
        (registry or REGISTRY).add_command(
            Command(
                path=tuple(path.split()),
                handler=handler,
                help=help,
                description=description or (handler.__doc__ or "").strip(),
                args=tuple(args),
                aliases=tuple(aliases),
                examples=tuple(examples),
                defaults=dict(defaults or {}),
                hidden=hidden,
                operator_only=operator_only,
            )
        )
        return handler

    return decorate


def group(
    path: str,
    *,
    help: str = "",  # noqa: A002
    description: str = "",
    examples: Sequence[str] = (),
    placeholder: str = "<command>",
    registry: Registry | None = None,
) -> None:
    """Declare an intermediate node, so it can carry help and examples."""
    (registry or REGISTRY).add_group(
        Group(
            path=tuple(path.split()),
            help=help,
            description=description,
            examples=tuple(examples),
            placeholder=placeholder,
        )
    )
