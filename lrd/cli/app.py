"""Build the CLI from the registry, and run it.

Everything here is derived. The parser tree, the coloured `--help`, the usage
block a bare group prints, and the shell completion vocabulary all come from
the same declarations — so a new command appears in all four the moment its
module is imported, and none of them can drift from the others.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from lrd.cli.registry import REGISTRY, Arg, Command, Group, Registry

PROG = "lrd"
DESCRIPTION = "LRD — Loop, Reflect, Delegate. An orchestrator for commodity executors."


def _add_args(parser: argparse.ArgumentParser, args: tuple[Arg, ...]) -> None:
    for a in args:
        action = parser.add_argument(*a.flags, **a.kwargs)
        if a.completer is not None:
            # argcomplete reads this attribute off the action; setting it here
            # keeps a dynamic completion beside the argument it completes.
            action.completer = a.completer  # type: ignore[attr-defined]


def _global_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-path",
        # Executors run in a task work dir or a target-repo worktree, never
        # the instance root, so a cwd-relative default cannot find the
        # instance. `main` exports this for every subprocess it spawns.
        default=os.environ.get("LRD_DATA_PATH", "data"),
        help="Path to data directory (env: LRD_DATA_PATH)",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("LRD_CONFIG", "config.yaml"),
        help="Path to config file (env: LRD_CONFIG)",
    )


def _build_node(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...],
    registry: Registry,
    depth: int = 0,
) -> None:
    """Attach a node's children to its parser, recursively.

    `dest` is depth-derived — `command`, `subcommand1`, `subcommand2` — so a
    group four levels deep needs no hand-chosen destination name, which is
    where the old tree accumulated `bbs_command`, `tasks_command`,
    `trust_command`, `connector_type` and the table that remembered them.
    """
    children = registry.children(path)
    if not children:
        return

    sub = parser.add_subparsers(dest=_dest(depth), metavar="<command>")
    for child in children:
        if isinstance(child, Group):
            child_parser = sub.add_parser(
                child.name,
                help=child.help,
                description=child.description or child.help,
            )
            _global_args(child_parser)
            _build_node(child_parser, child.path, registry, depth + 1)
        else:
            child_parser = sub.add_parser(
                child.name,
                help=child.help,
                description=child.description or child.help,
                aliases=list(child.aliases),
            )
            _global_args(child_parser)
            _add_args(child_parser, child.args)
            child_parser.set_defaults(_handler=child.handler, **child.defaults)


def _dest(depth: int) -> str:
    """Namespace key holding the chosen child at this depth."""
    return "command" if depth == 0 else f"subcommand{depth}"


def build_parser(registry: Registry | None = None) -> argparse.ArgumentParser:
    """The full parser tree, built from the registry.

    Separate from `main` so tests and completion inspect the real command
    vocabulary rather than a copy of it.
    """
    reg = registry or REGISTRY
    parser = argparse.ArgumentParser(prog=PROG, description=DESCRIPTION)
    _global_args(parser)
    _build_node(parser, (), reg, 0)
    style_help(parser)
    return parser


def style_help(parser: argparse.ArgumentParser) -> None:
    """Colour every parser in the tree, matching the rest of the output.

    A no-op when rich-argparse is absent — help still renders, plain.
    """
    try:
        from rich_argparse import RichHelpFormatter
    except ImportError:
        return

    from lrd.cli.ui import HELP_STYLES

    RichHelpFormatter.styles.update(HELP_STYLES)

    def walk(node: argparse.ArgumentParser) -> None:
        node.formatter_class = RichHelpFormatter
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    walk(child)

    walk(parser)


def resolve(args: argparse.Namespace, registry: Registry | None = None) -> Any:
    """What the user actually selected: a Command, a Group, or None.

    A Group means they stopped short — `lrd bbs` with no subcommand — which
    is not an error, it is a request to be shown what is available.
    """
    reg = registry or REGISTRY
    path: list[str] = []
    depth = 0
    while True:
        chosen = getattr(args, _dest(depth), None)
        if not chosen:
            break
        path.append(str(chosen))
        depth += 1
    if not path:
        return None
    return reg.find(path)


def _export_environment(data_path: str, config: str = "") -> None:
    """Make this instance reachable from every subprocess LRD spawns.

    Executors inherit `os.environ`, and skills tell the agent to run plain
    `lrd ...` commands. Both need to work from a task work dir: the data path
    has to travel, and the console script has to be on PATH even when the
    venv was never activated.

    The config travels for the same reason. Anything that lives in config
    rather than the data directory — the fleet remote above all — is
    invisible to a plain `lrd ...` inside a task, because `--config` defaults
    to a relative `config.yaml` that is not there. An agent told by its skills
    to run `lrd fleet peers` got "No fleet remote configured" and had no way
    to know the daemon was federated at all. One worked around it by finding
    the daemon's config file and passing `--config` itself, after thirteen
    attempts; that should not be something an agent has to deduce.
    """
    os.environ["LRD_DATA_PATH"] = str(Path(data_path).resolve())
    if config:
        resolved = Path(config).expanduser()
        if resolved.is_file():
            os.environ["LRD_CONFIG"] = str(resolved.resolve())
    bin_dir = str(Path(sys.executable).parent)
    path = os.environ.get("PATH", "")
    if bin_dir not in path.split(os.pathsep):
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{path}" if path else bin_dir


def _trust_instance(data_path: str) -> None:
    """Pin this process's git to the instance's repositories, if there is one.

    The CLI runs git in the same worktrees the daemon does (`core/git.py`).
    Not before an instance exists: `lrd create` and `lrd clone` make the
    repositories they then work in.
    """
    if not (Path(data_path) / "agent.md").exists():
        return
    from lrd.core.instance_repo import trust_instance

    trust_instance(data_path)


def main(argv: list[str] | None = None, registry: Registry | None = None) -> int:
    """Parse, dispatch, return an exit code."""
    reg = registry or REGISTRY
    parser = build_parser(reg)

    try:
        import argcomplete

        argcomplete.autocomplete(parser)
    except ImportError:
        pass

    argv = list(sys.argv[1:] if argv is None else argv)

    # `lrd "some goal"` with no subcommand runs the goal. Checked before
    # parsing, because argparse would reject the bare words as an unknown
    # command and print a usage error instead of doing the obvious thing.
    if argv and not argv[0].startswith("-") and tuple(argv[:1]) not in _roots(reg):
        mistyped = near_miss(argv[0], reg)
        if mistyped:
            # A typo must not become an LLM call. `lrd ui` ran "ui" as a GOAL
            # — a real executor invocation, billed and slow — when it plainly
            # meant `lrd tui`. Anything that looks like a command name gets
            # refused with the fix, and `lrd run ...` remains the way to force
            # a goal that happens to resemble one.
            from lrd.cli.ui import console, err

            err(f"Unknown command: {argv[0]}")
            console.print(f"[dim]Did you mean:[/dim] lrd {mistyped}")
            console.print(f'[dim]To run it as a goal:[/dim] lrd run "{" ".join(argv)}"')
            return 2
        argv = ["run", *argv]

    args = parser.parse_args(argv)
    _export_environment(getattr(args, "data_path", "data"), getattr(args, "config", ""))
    _trust_instance(getattr(args, "data_path", "data"))

    target = resolve(args, reg)

    if target is None:
        parser.print_help()
        return 1

    if isinstance(target, Group):
        from lrd.cli.ui import usage_block

        return usage_block(
            target.full,
            reg.child_help(target.path),
            target.examples,
            target.placeholder,
        )

    if target.operator_only and os.environ.get("LRD_TASK_ID"):
        # Inside a task the agent runs this on somebody's behalf: the task's
        # requester, who must be an operator. A person at a terminal is the
        # operator of the instance they are typing into, and is not asked.
        from lrd.cli.ui import err
        from lrd.federation.commands import task_authority

        authority = task_authority(getattr(args, "data_path", "data"), os.environ["LRD_TASK_ID"])
        if not authority.success or authority.value is None:
            err(f"{target.full}: {authority.error}")
            return 1
        args._person = authority.value.person_id

    handler = getattr(args, "_handler", None) or target.handler
    code: int = handler(args)
    return code


def near_miss(word: str, registry: Registry | None = None) -> str:
    """The command `word` was probably a typo of, or "".

    Only close misses: a goal is ordinary English and must still reach the
    executor, so `lrd deploy the thing` has to work. `ui` against `tui` is a
    0.80 match and `stat` against `status` 0.80, while a real goal's first
    word rarely lands that near a command name.
    """
    import difflib

    reg = registry or REGISTRY
    names = sorted({str(child.name) for child in reg.children(())})
    matches = difflib.get_close_matches(word, names, n=1, cutoff=0.7)
    return matches[0] if matches else ""


def _roots(registry: Registry) -> set[tuple[str, ...]]:
    """Top-level names, including aliases, that are real commands."""
    out: set[tuple[str, ...]] = set()
    for child in registry.children(()):
        out.add((child.name,))
        if isinstance(child, Command):
            out.update((alias,) for alias in child.aliases)
    return out


def load_commands() -> None:
    """Import every command module, which is what registers them.

    Discovery by walking the package rather than a hand-written import list:
    the list is the thing that goes stale, and a command that exists but was
    never imported is invisible in a way nothing else catches.
    """
    import importlib
    import pkgutil

    from lrd.cli import commands

    for info in pkgutil.iter_modules(commands.__path__):
        if not info.name.startswith("_"):
            importlib.import_module(f"{commands.__name__}.{info.name}")
