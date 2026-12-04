"""Webhook Connector - HTTP webhook that submits tasks to BBS.

Receives HTTP POST requests and converts them to BBS tasks.
Universal entry point for any HTTP-capable system.

Expected JSON payload:
    {
        "goal": "do something",
        "priority": "normal",
        "sender": "system-name",
        "context": {...}
    }

Or plain text body is used as goal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from lrd.federation.connectors import BaseConnector, ConnectorConfig

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS


@dataclass
class WebhookConnectorConfig(ConnectorConfig):
    """Configuration for webhook connector."""

    host: str = "0.0.0.0"
    port: int = 8080
    path: str = "/webhook"
    secret: str | None = None  # For HMAC validation
    name: str = "default"  # Connector instance name


class WebhookConnector(BaseConnector):
    """HTTP webhook receiver that submits tasks to BBS.

    Accepts POST requests and creates BBS tasks.

    Usage:
        bbs = BBS(data_path, agent_id, fingerprint)
        connector = WebhookConnector(bbs, WebhookConnectorConfig(port=8080))
        await connector.start()

        # POST http://localhost:8080/webhook
        # {"goal": "deploy to staging", "priority": "high"}

        # Task is created in .bbs/tasks/pending/
    """

    def __init__(self, bbs: BBS, config: WebhookConnectorConfig | None = None):
        """Initialize webhook connector.

        Args:
            bbs: BBS instance to submit tasks to.
            config: Webhook configuration.
        """
        self._config = config or WebhookConnectorConfig()
        super().__init__(bbs, self._config)
        self._server: Any = None  # web.TCPSite, once aiohttp is installed
        self._runner: Any = None  # web.AppRunner
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    @property
    def name(self) -> str:
        return f"webhook:{self._config.name}"

    @property
    def source_type(self) -> str:
        return "webhook"

    async def start(self) -> None:
        """Start HTTP server."""
        if self._running:
            return

        try:
            from aiohttp import web
        except ImportError as err:
            raise ImportError(
                "aiohttp required for webhook connector: pip install aiohttp"
            ) from err

        app = web.Application()
        app.router.add_post(self._config.path, self._handle_webhook)
        app.router.add_get("/health", self._handle_health)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._server = web.TCPSite(self._runner, self._config.host, self._config.port)
        await self._server.start()
        self._running = True

        print(
            f"Webhook connector '{self._config.name}' listening on "
            f"{self._config.host}:{self._config.port}{self._config.path}"
        )

    async def stop(self) -> None:
        """Stop HTTP server."""
        self._running = False
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
            self._server = None

    async def _handle_health(self, request: Any) -> Any:
        """Health check endpoint."""
        from aiohttp import web

        _ = request
        return web.json_response({"status": "ok", "connector": self.name})

    async def _handle_webhook(self, request: Any) -> Any:
        """Handle incoming webhook and submit to BBS."""
        from aiohttp import web

        # Validate secret if configured
        if self._config.secret and not await self._validate_secret(request):
            return web.Response(status=401, text="Invalid signature")

        content_type = request.content_type
        sender = request.headers.get("X-Sender", request.remote or "webhook")

        # Parse payload
        if content_type == "application/json":
            try:
                data = await request.json()
                goal = data.get("goal", data.get("content", data.get("text", "")))
                if not goal and isinstance(data, dict):
                    # Use entire payload as context
                    goal = f"Process webhook: {list(data.keys())}"
                priority = data.get("priority", "normal")
                sender = data.get("sender", sender)
                context = data
            except Exception:
                return web.Response(status=400, text="Invalid JSON")
        else:
            # Plain text body
            goal = await request.text()
            priority = "normal"
            context = {}

        if not goal or not goal.strip():
            return web.Response(status=400, text="Empty goal")

        # Build context JSON
        context_json = json.dumps(
            {
                "raw_payload": context if isinstance(context, dict) else {},
                "content_type": content_type,
                "headers": dict(request.headers),
                "remote": request.remote,
                "received_at": datetime.now().isoformat(),
            }
        )

        # Generate fingerprint from secret or request origin
        if self._config.secret:
            fingerprint = self._generate_fingerprint(
                hashlib.sha256(self._config.secret.encode()).hexdigest()[:16]
            )
        else:
            fingerprint = self._generate_fingerprint(request.remote or "unknown")

        # Submit to BBS
        task = self.submit_to_bbs(
            goal=goal.strip(),
            context=context_json,
            priority=priority,
            submitter_id=f"webhook:{sender}",
            submitter_fingerprint=fingerprint,
        )

        if task is None:
            return web.Response(status=500, text="Failed to create task")

        return web.json_response(
            {
                "status": "queued",
                "task_id": task.task_id,
                "goal": goal[:100],
            }
        )

    async def _validate_secret(self, request: Any) -> bool:
        """Validate webhook secret/signature.

        Supports multiple signature schemes:
        - X-Hub-Signature-256 (GitHub style)
        - X-Webhook-Secret (simple header)

        Args:
            request: aiohttp request object.

        Returns:
            True if valid, False otherwise.
        """
        import hashlib
        import hmac

        if not self._config.secret:
            return True

        secret = self._config.secret.encode()

        # GitHub-style: HMAC-SHA256 over the raw body, hex, prefixed.
        signature = request.headers.get("X-Hub-Signature-256")
        if signature:
            body = await request.read()
            expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
            # A signature that is present and wrong is a rejection, never a
            # fall-through to the weaker header check. The sender chooses
            # which headers to send, so falling through would let anyone skip
            # the stronger scheme by offering a malformed signature — which is
            # what this did when it answered every `sha256=` header with True.
            return hmac.compare_digest(signature, expected)

        header_secret = request.headers.get("X-Webhook-Secret")
        if header_secret:
            return hmac.compare_digest(header_secret, self._config.secret)

        return False


__all__ = ["WebhookConnector", "WebhookConnectorConfig"]
