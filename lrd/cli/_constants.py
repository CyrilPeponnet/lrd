"""Values shared by more than one command module."""

from __future__ import annotations

from typing import Any, Literal

STANDALONE_CONNECTORS: dict[str, dict[str, Any]] = {
    "webhook": {"port": 8080},
    "cron": {"schedules": []},
}

POLICY_POINTS = ("competitors", "attempts")


#: Which upstream `lrd update` pulls from, and which `lrd contribute` pushes
#: to. Literals rather than plain strings so mypy checks the call sites that
#: cast into them.
UpdateSource = Literal["parent", "root", "all"]
ContributeTarget = Literal["parent", "root"]
