"""`lrd gateway` — where people's surfaces reach the board.

Configured under `gateway:` in the instance's config:

```yaml
gateway:
  port: 8765
  surfaces:
    owui: {token: ${OWUI_GATEWAY_TOKEN}, level: act}
    digest: {token: ${DIGEST_TOKEN}, level: poll}
```
"""

from __future__ import annotations

import argparse
from pathlib import Path

from lrd.cli.registry import arg, command
from lrd.cli.ui import err, ok


@command(
    "gateway",
    help="Serve people's surfaces: tasks, questions, approvals, notifications",
    args=[arg("--port", type=int, default=0, help="Port on 127.0.0.1 (default: config or 8765)")],
)
def cmd_gateway(args: argparse.Namespace) -> int:
    from lrd.core.config import load_config
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent
    from lrd.runtime.gateway import LEVELS, Gateway, Surface

    config_path = getattr(args, "config", "") or "config.yaml"
    config = load_config(config_path) if Path(config_path).exists() else {}
    section = config.get("gateway") or {}
    target = str((config.get("daemon") or {}).get("target_repo") or "")
    surfaces = []
    for name, spec in (section.get("surfaces") or {}).items():
        level = str((spec or {}).get("level", "read"))
        if level not in LEVELS:
            err(f"surface {name}: level must be one of {', '.join(LEVELS)}")
            return 1
        token = str((spec or {}).get("token", ""))
        if not token:
            err(f"surface {name} has no token; it would be unreachable")
            return 1
        surfaces.append(Surface(name=name, token=token, level=level))
    if not surfaces:
        err("No surfaces configured under `gateway.surfaces` — nothing could connect.")
        return 1

    data_path = Path(args.data_path)
    agent = load_agent(data_path / "agent.md")
    port = args.port or int(section.get("port") or 8765)
    gateway = Gateway(
        data_path, BBS(data_path, agent.name, agent.fingerprint), surfaces, target=target
    )
    ok(f"gateway on 127.0.0.1:{port} — " + ", ".join(f"{s.name} ({s.level})" for s in surfaces))
    gateway.serve(port=port)
    return 0
