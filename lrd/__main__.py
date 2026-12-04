"""Entry point. The CLI itself lives in `lrd/cli/`.

This file was 4,302 lines: fifty-one handlers, seventy-seven parser blocks
several hundred lines from the code they described, and a hand-maintained
table of group metadata for the usage text. Adding a subcommand meant editing
all three and hoping shell completion kept up.

It is now a door. Commands declare themselves next to their own code
(`lrd/cli/registry.py` explains how), `load_commands` finds them by walking
the package, and the parser, the coloured help, the group usage blocks and the
completion vocabulary are all derived from those declarations — so none of
them can drift from the others.
"""

from __future__ import annotations

import argparse
import sys

from lrd.cli.app import build_parser as _build_parser
from lrd.cli.app import load_commands
from lrd.cli.app import main as _main


def build_parser() -> argparse.ArgumentParser:
    """The full parser tree, with every command module loaded.

    Kept here because `lrd.completion` and the tests want the real command
    vocabulary rather than a copy, and this is the name they already know.
    """
    load_commands()
    return _build_parser()


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns a process exit code."""
    load_commands()
    return _main(argv)


if __name__ == "__main__":
    sys.exit(main())
