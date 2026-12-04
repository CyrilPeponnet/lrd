"""One import, one look.

Every command renders through this module, so "everything looks the same" is
enforced by there being nowhere else to go. The theme and the primitives live
in `core.console` because the daemon uses them too; this adds the pieces only
a CLI needs and re-exports the rest, so a command module writes

    from lrd.cli.ui import console, ok, table, kv

and never has to know which layer a helper came from.

Two rules worth stating, because breaking either is invisible until someone
pipes the output somewhere:

  - **Machine-readable output bypasses rich entirely.** `json_out` writes to
    `sys.stdout` directly. Rich would be happy to wrap a long line, and a
    wrapped JSON document is not JSON.
  - **Diagnostics go to stderr.** `warn` and `err` already do. A command whose
    stdout is being consumed — `lrd bbs tasks list --json | jq` — must not mix
    a warning into the payload.
"""

from __future__ import annotations

import json
import sys
from typing import Any

# Re-exported so a command module has one place to import from. The
# `x as x` form is the explicit re-export convention mypy recognises;
# without it, strict mode treats these as private to this module.
from lrd.core.console import console as console
from lrd.core.console import err as err
from lrd.core.console import error_console as error_console
from lrd.core.console import escape as escape
from lrd.core.console import header as header
from lrd.core.console import info as info
from lrd.core.console import ok as ok
from lrd.core.console import outcome_markup as outcome_markup
from lrd.core.console import state_markup as state_markup
from lrd.core.console import table as table
from lrd.core.console import usage_block as usage_block
from lrd.core.console import warn as warn

__all__ = [
    "HELP_STYLES",
    "console",
    "error_console",
    "escape",
    "err",
    "header",
    "info",
    "json_out",
    "nothing",
    "ok",
    "outcome_markup",
    "state_markup",
    "table",
    "usage_block",
    "warn",
]

#: rich-argparse styles, kept next to the theme they have to match. Without
#: this, `--help` is the one surface in the CLI with its own colour scheme.
HELP_STYLES: dict[str, str] = {
    "argparse.prog": "bold magenta",
    "argparse.groups": "bold magenta",
    "argparse.args": "cyan",
    "argparse.metavar": "grey58",
    "argparse.help": "default",
    "argparse.text": "default",
    "argparse.syntax": "bold cyan",
}


def nothing(message: str, *, hint: str = "") -> int:
    """The empty state, said once and said the same way.

    Returns 0: finding nothing is an answer, not a failure. A command that
    exits non-zero because a list was empty breaks every script that calls it.
    """
    console.print(f"[dim]{escape(message)}[/dim]")
    if hint:
        console.print(f"[dim]{escape(hint)}[/dim]")
    return 0


def json_out(payload: Any) -> int:
    """Machine-readable output, straight to stdout.

    Deliberately not through rich: it would wrap long lines to the terminal
    width, and wrapped JSON is not JSON. Sorted keys so a diff of two runs is
    a diff of their content.
    """
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")
    return 0
