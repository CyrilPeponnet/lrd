"""`lrd surface owui` — run a chat surface against the gateway.

```yaml
surfaces:
  owui:
    url: https://chat.example.com        # the Open WebUI
    token: ${OWUI_BOT_TOKEN}             # the bot account's API key
    channel: <channel id>
    bot_user_id: <the bot account's user id>
    gateway: http://127.0.0.1:8765
    gateway_token: ${OWUI_GATEWAY_TOKEN} # a surface at level `act`
    interval: 5
```

The bot account must be linked to an operator (`lrd people link`) so the
channel hears about every task it posted; it never acts as itself — every
action names the account of the person who typed or reacted.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, ok

group("surface", help="Chat surfaces that reach the board through the gateway")


@command(
    "surface owui",
    help="Bridge an Open WebUI channel to the board (not yet verified live)",
    args=[arg("--once", action="store_true", help="One cycle, then exit")],
)
def cmd_surface_owui(args: argparse.Namespace) -> int:
    try:
        import httpx
    except ImportError:
        err("lrd surface owui needs httpx: pip install 'lrd[surface]'")
        return 1

    from lrd.core.config import load_config
    from lrd.surfaces.owui import Bridge, OpenWebUIChannel

    config_path = getattr(args, "config", "") or "config.yaml"
    config = load_config(config_path) if Path(config_path).exists() else {}
    spec = (config.get("surfaces") or {}).get("owui") or {}
    missing = [
        k for k in ("url", "token", "channel", "bot_user_id", "gateway_token") if not spec.get(k)
    ]
    if missing:
        err(f"surfaces.owui needs {', '.join(missing)}")
        return 1
    gateway = str(spec.get("gateway") or "http://127.0.0.1:8765").rstrip("/")

    def call(method: str, path: str, account: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {spec['gateway_token']}", "X-LRD-Account": account}
        reply = httpx.request(method, gateway + path, headers=headers, json=body, timeout=30)
        return reply.status_code, (reply.json() if reply.content else {})

    channel = OpenWebUIChannel(str(spec["url"]), str(spec["token"]), str(spec["channel"]))
    state = Path(args.data_path) / "workspace" / "surfaces" / "owui.json"
    bridge = Bridge(channel, call, str(spec["bot_user_id"]), state)
    ok(f"bridging channel {spec['channel']} on {spec['url']} to {gateway}")
    while True:
        try:
            done = bridge.poll()
        except httpx.HTTPError as error:
            err(f"cycle failed, retrying: {error}")
            done = 0
        if args.once:
            return 0 if done >= 0 else 1
        time.sleep(float(spec.get("interval") or 5))
