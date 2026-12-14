"""BBS Connectors - External sources that submit tasks to BBS.

Connectors translate external protocols (HTTP webhooks, Matrix messages, cron)
into BBS tasks. BBS is the single source of truth for all tasks.

Architecture:
    ┌─────────────────────────────────────────────────────────┐
    │                    CONNECTORS                           │
    │  ┌─────────┐  ┌────────┐  ┌───────┐  ┌──────────┐     │
    │  │ Webhook │  │ Matrix │  │ Cron  │  │ Agent-to │     │
    │  │Connector│  │Connector│  │Connector│ │  Agent   │     │
    │  └────┬────┘  └────┬───┘  └───┬───┘  └────┬─────┘     │
    │       │            │          │           │            │
    │       └────────────┴────┬─────┴───────────┘            │
    │                         │                              │
    │                         ▼                              │
    │              ┌──────────────────┐                      │
    │              │       BBS        │                      │
    │              │  .bbs/tasks/     │                      │
    │              │   pending/       │                      │
    │              │   approved/      │                      │
    │              │   running/       │                      │
    │              │   completed/     │                      │
    │              └──────────────────┘                      │
    └─────────────────────────────────────────────────────────┘

Usage:
    from lrd.federation.connectors import WebhookConnector, CronConnector

    # Create connectors
    webhook = WebhookConnector(bbs, WebhookConnectorConfig(port=8080))
    cron = CronConnector(bbs, [CronSchedule(schedule="0 9 * * *", goal="daily report")])

    # Start connectors
    await webhook.start()
    await cron.start()

    # Connectors submit tasks to BBS automatically
    # Daemon polls BBS for approved tasks
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS, Task


@runtime_checkable
class BBSConnector(Protocol):
    """Interface for external sources that submit tasks to BBS.

    All connectors:
    - Have a name for identification
    - Can be started/stopped
    - Submit tasks to BBS via publish_task()
    """

    @property
    def name(self) -> str:
        """Connector name (e.g., 'webhook', 'matrix', 'cron')."""
        ...

    async def start(self) -> None:
        """Start listening for external events."""
        ...

    async def stop(self) -> None:
        """Stop listening."""
        ...


@dataclass
class ConnectorConfig:
    """Base configuration for connectors."""

    # Trust settings
    auto_approve: bool = False  # If True, tasks are created as approved
    trust_level: str = "trusted"  # trusted or delegated


class BaseConnector(ABC):
    """Base class for BBS connectors.

    Provides common functionality for submitting tasks to BBS.
    """

    def __init__(self, bbs: BBS, config: ConnectorConfig | None = None):
        """Initialize connector.

        Args:
            bbs: BBS instance to submit tasks to.
            config: Optional connector configuration.
        """
        self.bbs = bbs
        self.config = config or ConnectorConfig()
        self._running = False

    @property
    @abstractmethod
    def name(self) -> str:
        """Connector name."""
        ...

    @property
    def source_type(self) -> str:
        """Source type for task metadata."""
        return self.name.split(":")[0]

    @abstractmethod
    async def start(self) -> None:
        """Start the connector."""
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Stop the connector."""
        ...

    def _generate_fingerprint(self, identifier: str) -> str:
        """Generate fingerprint for connector source."""
        return f"{self.source_type}:{hashlib.sha256(identifier.encode()).hexdigest()[:16]}"

    def submit_to_bbs(
        self,
        goal: str,
        context: str = "",
        priority: str = "normal",
        submitter_id: str | None = None,
        submitter_fingerprint: str | None = None,
        **fields: Any,
    ) -> Task | None:
        """Submit a task to BBS.

        Args:
            goal: Task goal description.
            context: Additional context (JSON).
            priority: Task priority.
            submitter_id: Override submitter ID.
            submitter_fingerprint: Override fingerprint.
            **fields: Further task fields (verifier, executor, kind, ...).

        Returns:
            Created Task if successful, None otherwise.
        """
        result = self.bbs.publish_task(
            goal=goal,
            submitter_id=submitter_id or f"{self.source_type}:{self.name}",
            submitter_fingerprint=submitter_fingerprint or self._generate_fingerprint(self.name),
            context=context,
            priority=priority,
            source=self.source_type,
            **fields,
        )

        if not result.success:
            return None

        task: Task | None = result.value
        return task


# Re-export connector implementations (must be at end to avoid circular imports)
from lrd.federation.connectors.cron import (  # noqa: E402
    CronConnector,
    CronConnectorConfig,
    CronSchedule,
)
from lrd.federation.connectors.fleet import (  # noqa: E402
    FleetConnector,
    FleetConnectorConfig,
)
from lrd.federation.connectors.webhook import (  # noqa: E402
    WebhookConnector,
    WebhookConnectorConfig,
)

__all__ = [
    "BBSConnector",
    "BaseConnector",
    "ConnectorConfig",
    "WebhookConnector",
    "WebhookConnectorConfig",
    "CronConnector",
    "CronConnectorConfig",
    "CronSchedule",
    "FleetConnector",
    "FleetConnectorConfig",
]
