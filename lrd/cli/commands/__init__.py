"""Command modules, one per top-level group.

Discovered by `lrd.cli.app.load_commands`, which walks this package — so a
new module is picked up by existing, not by being added to a list. A module
whose name starts with an underscore is skipped, which is how shared helpers
live here without being mistaken for commands.
"""
