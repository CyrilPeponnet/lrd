"""Cron Connector - Scheduled tasks that submit to BBS.

Fires tasks on a cron schedule, writing them directly to BBS.
Internal cron tasks are typically auto-approved (delegated trust).

Example schedules:
    "*/5 * * * *"  - Every 5 minutes
    "0 * * * *"    - Every hour
    "0 0 * * *"    - Daily at midnight
    "0 9 * * 1"    - Monday at 9am
    "0 9 * * 1-5"  - Weekdays at 9am
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from lrd.federation.connectors import BaseConnector, ConnectorConfig

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS


@dataclass
class CronSchedule:
    """A single cron schedule entry."""

    schedule: str  # Cron expression
    goal: str  # Goal to trigger
    task_id: str = ""  # Unique identifier for this schedule
    priority: str = "normal"
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.task_id:
            # Generate from goal hash
            import hashlib

            self.task_id = f"cron-{hashlib.sha256(self.goal.encode()).hexdigest()[:8]}"


@dataclass
class CronConnectorConfig(ConnectorConfig):
    """Configuration for cron connector."""

    schedules: list[CronSchedule] = field(default_factory=list)
    # Internal cron tasks are auto-approved by default
    auto_approve: bool = True


class CronConnector(BaseConnector):
    """Cron-based task scheduler that submits to BBS.

    Creates BBS tasks on a cron schedule. Internal cron tasks
    are typically auto-approved since they're defined by the agent.

    Usage:
        bbs = BBS(data_path, agent_id, fingerprint)
        connector = CronConnector(bbs, CronConnectorConfig(
            schedules=[
                CronSchedule(schedule="0 9 * * *", goal="daily health check"),
                CronSchedule(schedule="0 * * * *", goal="hourly metrics"),
            ]
        ))
        await connector.start()
    """

    def __init__(self, bbs: BBS, config: CronConnectorConfig | None = None):
        """Initialize cron connector.

        Args:
            bbs: BBS instance to submit tasks to.
            config: Cron configuration with schedules.
        """
        self._config = config or CronConnectorConfig()
        super().__init__(bbs, self._config)
        self._tasks: list[asyncio.Task[None]] = []
        self._cron_iters: dict[str, Any] = {}

    @property
    def name(self) -> str:
        return "cron"

    @property
    def source_type(self) -> str:
        return "cron"

    async def start(self) -> None:
        """Start all cron schedules."""
        if self._running:
            return

        try:
            from croniter import croniter
        except ImportError as err:
            raise ImportError("croniter required for cron connector: pip install croniter") from err

        self._running = True

        # Start a task for each schedule
        for schedule in self._config.schedules:
            if not schedule.enabled:
                continue

            self._cron_iters[schedule.task_id] = croniter(schedule.schedule, datetime.now())
            task = asyncio.create_task(self._run_schedule(schedule))
            self._tasks.append(task)
            print(f"Cron schedule '{schedule.task_id}' started: {schedule.schedule}")

    async def stop(self) -> None:
        """Stop all cron schedules."""
        self._running = False

        for task in self._tasks:
            task.cancel()

        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._tasks.clear()
        self._cron_iters.clear()

    async def _run_schedule(self, schedule: CronSchedule) -> None:
        """Run a single cron schedule.

        Args:
            schedule: The schedule to run.
        """
        cron = self._cron_iters.get(schedule.task_id)
        if not cron:
            return

        while self._running:
            # Get next scheduled time
            next_time = cron.get_next(datetime)
            now = datetime.now()

            # Wait until next scheduled time
            wait_seconds = (next_time - now).total_seconds()
            if wait_seconds > 0:
                # Sleep in chunks to check _running flag
                while wait_seconds > 0 and self._running:
                    sleep_time = min(wait_seconds, 1.0)
                    await asyncio.sleep(sleep_time)
                    wait_seconds -= sleep_time

            if not self._running:
                break

            # Submit task to BBS
            context_json = json.dumps(
                {
                    "task_id": schedule.task_id,
                    "schedule": schedule.schedule,
                    "scheduled_time": next_time.isoformat(),
                    "triggered_at": datetime.now().isoformat(),
                    "metadata": schedule.metadata,
                }
            )

            task = self.submit_to_bbs(
                goal=schedule.goal,
                context=context_json,
                priority=schedule.priority,
                submitter_id=f"cron:{schedule.task_id}",
                submitter_fingerprint=self._generate_fingerprint(schedule.task_id),
            )

            if task:
                print(f"Cron '{schedule.task_id}' triggered: {task.task_id}")

                # If auto-approve is enabled, approve the task immediately
                if self._config.auto_approve:
                    result = self.bbs.approve_task(task.task_id, approved_by="cron")
                    if result.success:
                        print(f"  Auto-approved: {task.task_id}")
            else:
                print(f"Cron '{schedule.task_id}' failed to create task")


__all__ = ["CronConnector", "CronConnectorConfig", "CronSchedule"]
