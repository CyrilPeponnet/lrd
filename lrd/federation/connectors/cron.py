"""Cron Connector - Scheduled tasks that submit to BBS.

Fires tasks on a cron schedule, writing them directly to BBS.
Internal cron tasks are typically auto-approved (delegated trust).

Example schedules:
    "*/5 * * * *"  - Every 5 minutes
    "0 * * * *"    - Every hour
    "0 0 * * *"    - Daily at midnight
    "0 9 * * 1"    - Monday at 9am
    "0 9 * * 1-5"  - Weekdays at 9am

A schedule can carry what a task posted through the gateway carries
(`executor`, `verifier`, `kind`, a `context` mapping) and two guards:
`overlap: skip` (no new run while the last one is unfinished) and
`max_per_day`. `timezone` names the zone its cron expression and its day
are read in; the default is the host's local time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.federation.connectors import BaseConnector, ConnectorConfig

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS, Task

#: How often the config file is checked for changed schedules, in seconds.
RELOAD_EVERY = 10.0


@dataclass
class CronSchedule:
    """A single cron schedule entry."""

    schedule: str  # Cron expression
    goal: str  # Goal to trigger
    task_id: str = ""  # Unique identifier for this schedule
    priority: str = "normal"
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    executor: str = ""  # Executor profile; empty lets the policy choose
    verifier: str = ""  # Gate command, as in POST /tasks
    kind: str = ""
    # A mapping becomes the task's context, with the scheduler's facts under `cron`.
    context: dict[str, Any] | str | None = None
    overlap: str = "allow"  # "skip": no new run while the last one is unfinished
    max_per_day: int = 0  # 0: no cap
    timezone: str = ""  # IANA name; empty: the host's local time

    def __post_init__(self) -> None:
        if not self.task_id:
            # Generate from goal hash
            import hashlib

            self.task_id = f"cron-{hashlib.sha256(self.goal.encode()).hexdigest()[:8]}"
        if self.overlap not in ("allow", "skip"):
            raise ValueError(f"cron {self.task_id}: overlap is allow or skip, not {self.overlap!r}")
        if int(self.max_per_day) < 0:
            raise ValueError(f"cron {self.task_id}: max_per_day must be 0 or more")
        self.max_per_day = int(self.max_per_day)
        self.zone()  # an unknown zone is refused here, not at the first firing

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CronSchedule:
        """One `schedules:` entry of the config. Unknown keys are refused, so a typo is seen."""
        known = set(cls.__dataclass_fields__) | {"skip_if_running"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"cron schedule: unknown keys {', '.join(unknown)}")
        fields = {k: v for k, v in data.items() if k != "skip_if_running"}
        if data.get("skip_if_running"):
            fields["overlap"] = "skip"
        fields.setdefault("schedule", "0 * * * *")
        fields.setdefault("goal", "scheduled task")
        context = fields.get("context")
        if context is not None and not isinstance(context, dict | str):
            raise ValueError("cron schedule: context is a mapping or a string")
        return cls(**fields)

    def zone(self) -> tzinfo | None:
        """The schedule's zone, or None for the host's local time."""
        if not self.timezone:
            return None
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError(f"cron {self.task_id}: unknown timezone {self.timezone!r}") from error

    def now(self) -> datetime:
        """Now, in the schedule's zone."""
        zone = self.zone()
        return datetime.now(zone) if zone else datetime.now()

    @property
    def submitter(self) -> str:
        """Who its tasks are submitted as: how its earlier runs are found on the board."""
        return f"cron:{self.task_id}"


@dataclass
class CronConnectorConfig(ConnectorConfig):
    """Configuration for cron connector."""

    schedules: list[CronSchedule] = field(default_factory=list)
    # Internal cron tasks are auto-approved by default
    auto_approve: bool = True
    # The config file to re-read for changed schedules; empty: read once at start.
    config_path: str = ""


def schedules_from(config: dict[str, Any]) -> tuple[list[CronSchedule], list[str]]:
    """The schedules of a `connectors.cron` section, and why any entry was left out."""
    found, problems = [], []
    for entry in config.get("schedules") or []:
        try:
            found.append(CronSchedule.from_dict(dict(entry)))
        except (TypeError, ValueError) as error:
            problems.append(str(error))
    return found, problems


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
        self._watcher: asyncio.Task[None] | None = None
        self._cron_iters: dict[str, Any] = {}
        self._seen: tuple[float | None, ...] = ()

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
            import croniter  # noqa: F401
        except ImportError as err:
            raise ImportError(
                "croniter required for the cron connector: install lrd[cron]"
            ) from err

        self._running = True
        self._start_schedules()
        if self._config.config_path:
            self._seen = self._mtime()
            self._watcher = asyncio.create_task(self._watch())

    def _start_schedules(self) -> None:
        from croniter import croniter

        for schedule in self._config.schedules:
            if not schedule.enabled:
                continue

            self._cron_iters[schedule.task_id] = croniter(schedule.schedule, schedule.now())
            task = asyncio.create_task(self._run_schedule(schedule))
            self._tasks.append(task)
            zone = f" ({schedule.timezone})" if schedule.timezone else ""
            print(f"Cron schedule '{schedule.task_id}' started: {schedule.schedule}{zone}")

    async def _stop_schedules(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._cron_iters.clear()

    async def stop(self) -> None:
        """Stop all cron schedules."""
        self._running = False
        if self._watcher is not None:
            self._watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watcher
            self._watcher = None
        await self._stop_schedules()

    # --- reload ------------------------------------------------------------

    def _mtime(self) -> tuple[float | None, ...]:
        """When `config.yaml` and its `config.local.yaml` overlay last changed."""
        from lrd.core.config import local_path

        path = Path(self._config.config_path)
        stamps: list[float | None] = []
        for file in (path, local_path(path)):
            try:
                stamps.append(file.stat().st_mtime)
            except OSError:
                stamps.append(None)
        return tuple(stamps)

    async def _watch(self) -> None:
        """Re-read the schedules when the config changes, without a daemon restart."""
        while self._running:
            await asyncio.sleep(RELOAD_EVERY)
            seen = self._mtime()
            if seen == self._seen:
                continue
            self._seen = seen
            await self.reload()

    async def reload(self) -> bool:
        """Read the schedules again, as the daemon read them; restart them if they changed."""
        import yaml

        from lrd.core.config import get_nested, load_config

        try:
            raw = load_config(self._config.config_path)
            section = get_nested(raw, "daemon", "connectors", "cron", default=None) or {}
        except (OSError, yaml.YAMLError, AttributeError) as error:
            print(f"Cron: config not re-read ({error}); schedules kept")
            return False
        schedules, problems = schedules_from(section)
        for problem in problems:
            print(f"Cron: {problem}; that schedule is left out")
        if [asdict(s) for s in schedules] == [asdict(s) for s in self._config.schedules]:
            return False
        await self._stop_schedules()
        self._config.schedules = schedules
        if self._running:
            self._start_schedules()
        print(f"Cron: schedules reloaded ({len(schedules)})")
        return True

    # --- firing ------------------------------------------------------------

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
            now = schedule.now()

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
            self.fire(schedule, next_time)

    def fire(self, schedule: CronSchedule, scheduled_time: datetime) -> Task | None:
        """One firing: submit the schedule's task unless a guard says skip.

        Returns:
            The task submitted, or None when skipped or refused.
        """
        skip = self._skip_reason(schedule)
        if skip:
            print(f"Cron '{schedule.task_id}' skipped: {skip}")
            self._log("cron_skipped", schedule, reason=skip)
            return None

        facts = {
            "task_id": schedule.task_id,
            "schedule": schedule.schedule,
            "scheduled_time": scheduled_time.isoformat(),
            "triggered_at": schedule.now().isoformat(),
            "metadata": schedule.metadata,
        }
        if schedule.timezone:
            facts["timezone"] = schedule.timezone
        task = self.submit_to_bbs(
            goal=schedule.goal,
            context=_context(schedule.context, facts),
            priority=schedule.priority,
            submitter_id=schedule.submitter,
            submitter_fingerprint=self._generate_fingerprint(schedule.task_id),
            verifier=schedule.verifier,
            executor=schedule.executor,
            kind=schedule.kind,
        )
        if task is None:
            print(f"Cron '{schedule.task_id}' failed to create task")
            return None
        print(f"Cron '{schedule.task_id}' triggered: {task.task_id}")

        # If auto-approve is enabled, approve the task immediately
        if self._config.auto_approve:
            approved = self.bbs.approve_task(task.task_id, approved_by="cron")
            if approved.success:
                print(f"  Auto-approved: {task.task_id}")
        return task

    def _skip_reason(self, schedule: CronSchedule) -> str:
        """Why this firing should not submit, or "" to go ahead."""
        if schedule.overlap != "skip" and not schedule.max_per_day:
            return ""
        runs = [t for t in self.bbs.get_all_tasks() if t.submitter_id == schedule.submitter]
        if schedule.overlap == "skip":
            going = sorted((t for t in runs if not t.state.ended), key=lambda t: t.created_at)
            if going:
                return f"its last run {going[-1].task_id} is still {going[-1].state.value}"
        if schedule.max_per_day:
            today = schedule.now().date()
            zone = schedule.zone()
            done = sum(1 for t in runs if _day(t.created_at, zone) == today)
            if done >= schedule.max_per_day:
                return f"max_per_day {schedule.max_per_day} reached for {today.isoformat()}"
        return ""

    def _log(self, event: str, schedule: CronSchedule, **fields: Any) -> None:
        from lrd.core import runlog

        runlog.append(self.bbs.data_path, event, schedule=schedule.task_id, **fields)


def _context(given: dict[str, Any] | str | None, facts: dict[str, Any]) -> str:
    """The task's context: the scheduler's facts alone, or the caller's with them under `cron`."""
    if given is None:
        return json.dumps(facts)
    if isinstance(given, dict):
        return json.dumps({**given, "cron": facts})
    return f"{given}\n\ncron: {json.dumps(facts)}"


def _day(created_at: str, zone: tzinfo | None) -> date | None:
    """The calendar day a task was created on, in the schedule's zone."""
    try:
        when = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(zone).date()


__all__ = ["CronConnector", "CronConnectorConfig", "CronSchedule", "schedules_from"]
