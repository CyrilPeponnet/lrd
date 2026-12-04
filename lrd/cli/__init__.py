"""The command-line interface: a registry, a builder, and one look.

Adding a command is one function in one file:

    # lrd/cli/commands/weather.py
    from argparse import Namespace

    from lrd.cli.registry import arg, command
    from lrd.cli.ui import ok


    @command(
        "weather",
        help="Report the weather",
        args=[arg("--city", default="here", help="Where to look")],
    )
    def weather(args: Namespace) -> int:
        ok(f"it is fine in {args.city}")
        return 0

Nothing else is edited. The parser, `--help`, the group usage block and shell
completion are all derived from that declaration, and `load_commands()` finds
the module by walking the package rather than by a hand-written import list.
"""

from lrd.cli.app import build_parser, load_commands, main
from lrd.cli.registry import REGISTRY, arg, command, group

__all__ = ["REGISTRY", "arg", "build_parser", "command", "group", "load_commands", "main"]
