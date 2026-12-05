"""Agent daemon for continuous operation - Three-Actor Architecture.

Architecture:
    ┌─────────────────┐
    │   Orchestrator   │  The brain. Decides what needs doing.
    │                  │  Memory, planning, scheduling, identity.
    │   (LRD core)    │
    └────────┬────────┘
             │  goal + context + skills (English)
             ▼
    ┌─────────────────┐
    │    Executor     │  The hands. Does the thing.
    │                  │  Claude Code, raw API, or self-built.
    │   (Swappable)   │  Black box. Commodity.
    └────────┬────────┘
             │  result
             ▼
    ┌─────────────────┐
    │   Evaluator     │  The critic. Was it good? What did we learn?
    │                  │  Generates new goals. Triggers evolution.
    │   (LLM call)    │
    └─────────────────┘

Key principles:
1. BBS is the single source of truth for all tasks
2. Connectors translate external protocols to BBS tasks
3. Executor is swappable (Claude Code, API, custom)
4. Evaluator extracts learnings and generates follow-up goals
5. Parallel execution via asyncio.Semaphore
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.engine.evaluator import Evaluator
    from lrd.federation.bbs import BBS, Task
    from lrd.federation.connectors import BBSConnector

from lrd.runtime.orchestration.competition import CompetitionMixin
from lrd.runtime.orchestration.config import DaemonConfig, config_from_dict
from lrd.runtime.orchestration.context import ContextMixin
from lrd.runtime.orchestration.evolution_loop import EVOLUTION_REVIEW_INTERVAL, EvolutionLoopMixin
from lrd.runtime.orchestration.executors import ExecutorsMixin
from lrd.runtime.orchestration.fleet import FleetMixin
from lrd.runtime.orchestration.persistence import PersistenceMixin
from lrd.runtime.orchestration.repair import RepairMixin
from lrd.runtime.orchestration.results import ResultsMixin
from lrd.runtime.orchestration.tasks import EXECUTOR_BACKOFF_BASE, EXECUTOR_BACKOFF_MAX, TasksMixin

__all__ = [
    "AgentDaemon",
    "DaemonConfig",
    "config_from_dict",
    "EVOLUTION_REVIEW_INTERVAL",
    "EXECUTOR_BACKOFF_BASE",
    "EXECUTOR_BACKOFF_MAX",
]

#: Seconds between deriving people's notifications from the board.
NOTIFY_INTERVAL = 5.0


class AgentDaemon(
    ExecutorsMixin,
    TasksMixin,
    CompetitionMixin,
    EvolutionLoopMixin,
    RepairMixin,
    FleetMixin,
    ContextMixin,
    ResultsMixin,
    PersistenceMixin,
):
    """Main daemon class for continuous agent operation.

    Three-Actor Architecture:
    - Orchestrator (this daemon): Manages tasks, builds context, routes results
    - Executor (swappable): Executes goals (Claude Code, API, custom)
    - Evaluator: Assesses results, extracts learnings

    Usage:
        config = DaemonConfig(
            executor="claude_code",
            max_concurrent=3,
            connectors={
                "webhook": {"port": 8080},
                "cron": {"schedules": [{"schedule": "0 * * * *", "goal": "hourly"}]},
            }
        )
        daemon = AgentDaemon(data_path, config)
        await daemon.run()
    """

    def __init__(
        self,
        data_path: str | Path,
        config: DaemonConfig,
    ):
        """Initialize daemon.

        Args:
            data_path: Base data directory.
            config: Daemon configuration.
        """
        # Resolve to absolute: worktree/branch git operations run with other
        # cwds (target repo, memory repo) and would resolve a relative
        # data path against the wrong root.
        self.data_path = Path(data_path).resolve()
        self.config = config

        # Agent identity (loaded lazily)
        self._agent: Any = None

        # BBS instance (initialized lazily)
        self._bbs: BBS | None = None

        # BBS connectors
        self._connectors: list[BBSConnector] = []

        # Federation transport (optional)

        # Named executor profiles; the evaluator and judge draw from the same
        # pool, so a model is configured in exactly one place
        from lrd.engine.pool import ExecutorPool
        from lrd.engine.sandbox import wrapper_argv

        self._pool = ExecutorPool.from_config(
            config.executors, config.executor, config.executor_config
        )
        # Rendered after the pool, because what has to stay writable is a
        # property of the profiles: an executor that cannot write its own
        # config directory dies at startup producing nothing, which reads
        # exactly like a confined executor doing as it was told.
        self._pool.sandbox = wrapper_argv(
            config.sandbox, self.data_path, self._executor_writables()
        )
        # A second wrapper, for the one class of work that must write the
        # framework's `.git`: a repair task's worktree commits go there. An
        # ordinary task has no business in it, and the difference is not
        # theoretical — under a single wrapper the sandbox correctly refused
        # every edit to the framework's *files* (the executor tried `chmod`
        # and `xattr` and got nowhere) and then committed to its `main`
        # anyway, because `git commit` needs only the index.
        self._pool.sandbox_repair = wrapper_argv(
            config.sandbox,
            # Resolved: srt runs from the task's worktree, where a relative
            # path to its settings file names nothing
            self.data_path,
            self._executor_writables(for_repair=True),
            variant="repair",
        )
        # A third, for evolution proposals, whose worktree is the *instance*
        # repository's: `git commit` there writes the instance's `.git`. Under
        # the ordinary wrapper a confined proposer found the defect, edited
        # the tool, and then hit EPERM on the commit — and a proposal that
        # commits nothing is retired, so the diagnosis was thrown away.
        self._pool.sandbox_evolution = wrapper_argv(
            config.sandbox,
            self.data_path,
            self._executor_writables(for_evolution=True),
            variant="evolution",
        )
        self._evaluator: Evaluator | None = None

        # Parallel execution
        self._semaphore = asyncio.Semaphore(config.max_concurrent)
        self._active_tasks: dict[str, asyncio.Task[Any]] = {}

        # Single-writer main: memory commits are serialized so concurrent
        # tasks never race on the memory repo's git index. Task execution
        # stays parallel.
        self._memory_lock = asyncio.Lock()

        # Same discipline for the instance (harness) repo and the evolution
        # experiment registry.
        self._harness_lock = asyncio.Lock()

        # Structured run log (.bbs/runlog.jsonl) — the audit spine
        from lrd.runtime.audit import AuditLog

        self._audit = AuditLog(self.data_path)
        # Decisions the instance may evolve (data/policies/). The
        # default reproduces prior behaviour exactly, so the seam is inert
        # until someone writes a policy.
        from lrd.runtime.policy import PolicyRunner, load_policy

        policy, source = load_policy(self.data_path)
        from lrd.runtime.rego import Bundle

        bundle = Bundle(self.data_path / "policies")
        self._policy = PolicyRunner(
            policy=policy,
            source=source,
            audit=self._audit,
            guard=bundle if bundle.usable else None,
        )

        # Shutdown handling
        self._shutdown_requested = False
        self._shutdown_event = asyncio.Event()

        # Goal execution tracking
        self._goals_processed = 0
        # Which goal count last produced a proposal. The cadence is a gap, not
        # a multiple: `processed % every == 0` is only ever *observed* when the
        # counter passes through the multiple, and with concurrent goals it
        # does not. Two results processed before either increments both see the
        # same value, the counter jumps 4 -> 6, and every=5 never fires. A live
        # run went twelve goals past its cadence without proposing anything.
        self._last_evolution_goal: int = 0
        # Set when an experiment ends, so the next proposal is not left
        # waiting for the cadence (see `_maybe_review_evolution`).
        self._slot_freed: bool = False
        self._warned_untracked: bool = False
        # The tick is a second long and a review costs git work and possibly a
        # judge call, so the idle path is paced. The post-task path is
        # unchanged and still fires the moment a goal completes; this only
        # catches the instance that has gone quiet.
        self._last_evolution_review = 0.0
        self._last_notify = 0.0
        self._last_state_snapshot: float = 0.0
        from lrd.core.instance_remote import Debounce

        self._push_debounce: Debounce = Debounce()
        self._push_refused: bool = False
        self._superseded: bool = False
        self._last_push_error: str = ""
        # An executor that cannot start drains the queue at seconds a task:
        # measured, 54 tasks and a dozen evolution proposals spent in two
        # minutes on a missing API key, every one recorded as a failure.
        self._never_ran_streak = 0
        self._claims_paused_until = 0.0
        # Same story for canary routing: `processed % every == every - 1` is
        # only true if the counter is *observed* at that value, and concurrent
        # goals step over it. Branches were starved of the very traffic the
        # judge needs — 24 baseline goals against 10 on the branches where the
        # split should have been even, so every review said "not enough
        # evidence" about evidence the routing had declined to collect.
        self._last_routed_goal: int = 0
        # This instance's fleet view, set when the fleet connector starts.
        # None means no fleet, and delegation is not a question that arises.
        self._fleet: Any = None
        # Decisions made, which is what exploration rotates on. Counting
        # *completed* goals cannot work: every task in a batch is decided
        # before any of them finishes, so the counter is identical for all of
        # them and the same pair races forever.
        self._decided: int = 0

        # Initialize components
        self._init_bbs()
        self._init_connectors()

    def _init_bbs(self) -> None:
        """Initialize BBS for task polling."""
        from lrd.core.console import warn
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import load_agent
        from lrd.identity.signing import signing_key as _signing_key

        agent_path = self.data_path / "agent.md"
        if not agent_path.exists():
            warn("No agent.md found, BBS polling disabled")
            return

        try:
            self._agent = load_agent(agent_path)
            self._bbs = BBS(self.data_path, self._agent.name, self._agent.fingerprint)
            # Here, and not in __init__ next to the pool: the identity is not
            # loaded until this point, so the obvious placement set the key
            # from an agent that was still None and silently signed nothing.
            self._pool.signing_key = str(_signing_key(self.data_path, self._agent.name) or "")
        except Exception as e:
            # Diagnostics go to stderr: stdout may be piped or read as JSON
            warn(f"Could not initialize BBS: {e}")

    def _init_connectors(self) -> None:
        """Initialize BBS connectors from config."""
        if self._bbs is None:
            return

        from lrd.core.console import warn
        from lrd.federation.connectors import (
            CronConnector,
            CronConnectorConfig,
            CronSchedule,
            FleetConnector,
            FleetConnectorConfig,
            WebhookConnector,
            WebhookConnectorConfig,
        )

        connector: BBSConnector
        for name, conn_config in self.config.connectors.items():
            try:
                if name == "webhook":
                    connector = WebhookConnector(
                        self._bbs,
                        WebhookConnectorConfig(
                            host=conn_config.get("host", "0.0.0.0"),
                            port=conn_config.get("port", 8080),
                            path=conn_config.get("path", "/webhook"),
                            secret=conn_config.get("secret"),
                            name=conn_config.get("name", "default"),
                        ),
                    )
                    self._connectors.append(connector)

                elif name == "fleet":
                    fleet = self.fleet(conn_config)
                    if fleet is None:
                        continue
                    # Kept so the execution path can ask whether work belongs
                    # here at all; the connector owns the polling, not the view.
                    self._fleet = fleet

                    def build_card(view: Any = fleet) -> dict[str, Any]:
                        """Rebuilt every cycle: capability drifts, cards must follow."""
                        return self.fleet_card(view)

                    connector = FleetConnector(
                        self._bbs,
                        fleet,
                        FleetConnectorConfig(poll=float(conn_config.get("poll", 30.0))),
                        card=build_card,
                        reroute=functools.partial(self._reroute, fleet),
                        procedures=self.shared_procedures,
                        ledger=self.fleet_ledger,
                    )
                    self._connectors.append(connector)

                elif name == "cron":
                    schedules = [
                        CronSchedule(
                            schedule=s.get("schedule", "0 * * * *"),
                            goal=s.get("goal", "scheduled task"),
                            task_id=s.get("task_id", ""),
                            priority=s.get("priority", "normal"),
                        )
                        for s in conn_config.get("schedules", [])
                    ]
                    connector = CronConnector(
                        self._bbs,
                        CronConnectorConfig(schedules=schedules),
                    )
                    self._connectors.append(connector)

            except ImportError as e:
                warn(f"Missing dependency for connector '{name}': {e}")
            except Exception as e:
                warn(f"Could not create connector '{name}': {e}")

    async def run(self) -> None:
        """Main daemon loop."""
        if not self._bbs:
            print("Error: BBS not initialized. Cannot run daemon.")
            return

        if problem := self._sandbox_refuses():
            print(problem)
            return

        lock = self._claim_data_path()
        if lock is None:
            print(
                f"Error: another daemon is already running against {self.data_path}. "
                "Two daemons share one queue: both claim tasks, both write the run "
                "log, and the decision record ends up with races neither of them ran."
            )
            return

        # Before anything is re-queued or migrated: a copy the instance has
        # moved on from must not touch its board at all.
        if problem := await asyncio.to_thread(self._refuses_stale_start):
            print(problem)
            lock.close()
            return

        from lrd.core.console import info

        info(
            f"Daemon started [dim](executor={self.config.executor}, "
            f"connectors={[c.name for c in self._connectors]}, "
            f"max_concurrent={self.config.max_concurrent})[/dim]"
        )

        # Tasks left 'running' by a dead daemon would otherwise be stuck forever
        stale = self._bbs.requeue_running_tasks()
        if stale:
            from lrd.core.console import warn

            warn(f"Re-queued {len(stale)} task(s) orphaned in 'running' by a previous daemon")

        # Memory and state as branches of the instance repo. An instance made
        # before that is migrated here, while this daemon holds it: standalone
        # repos join with their history, and state left in the workspace (the
        # run log, the experiment registry, probation, a dream's trial) moves
        # onto the state branch.
        from lrd.capabilities.memory import ensure_repo
        from lrd.core import staterepo

        ensure_repo(self.data_path, migrate=True)
        staterepo.ensure(self.data_path, migrate=True)
        from lrd.core import instance_repo

        if home := instance_repo.root(self.data_path):
            instance_repo.exclude_host_files(home)

        # The commit index, rebuilt on startup exactly as its module says it
        # is. It never was: nothing called `rebuild_index`, so `index.json`
        # was never written and `lrd status` reported "Index: 0 entries"
        # forever, against 966 real memory commits. Measured at 55ms for 500,
        # and off the loop because it is git plus parsing.
        try:
            from lrd.capabilities.index import rebuild_index

            entries = await asyncio.to_thread(rebuild_index, self.data_path)
            if entries:
                info(f"Index rebuilt [dim]({len(entries)} entries from git history)[/dim]")
        except Exception as error:  # an index is a convenience, never a blocker
            from lrd.core.console import warn

            warn(f"Could not rebuild the commit index: {error}")

        self._setup_signal_handlers()

        # Start all connectors
        for connector in self._connectors:
            try:
                await connector.start()
            except Exception as e:
                print(f"Warning: Connector {connector.name} failed to start: {e}")

        in_flight: set[asyncio.Task[None]] = set()
        try:
            while not self._shutdown_requested or in_flight:
                # Every tick, not once per batch. Work the agent queues *for
                # itself* — an evolution proposal, a follow-up — is approved
                # and started as soon as a slot frees, which is the whole
                # point of giving it a priority. Approving only between
                # batches meant a proposal generated at goal 6 of 20 waited
                # for the batch it was born in: up to `max_concurrent` ×
                # `task_timeout`, half an hour in a normal configuration, and
                # the loop is slow enough already.
                if not self._shutdown_requested:
                    await self._guarded("auto-approve", self._auto_approve)

                # People hear about the board from `.bbs/inbox/notifications`,
                # derived here (and by the gateway); idempotent, so the two
                # never repeat an entry. Nothing to do on an instance with
                # nobody to tell.
                if (
                    time.monotonic() - self._last_notify >= NOTIFY_INTERVAL
                    and (self.data_path / ".bbs" / "people.json").exists()
                ):
                    self._last_notify = time.monotonic()
                    await self._guarded("notifications", self._notify)

                await self._guarded("state snapshot", self._maybe_snapshot_state)
                await self._guarded("instance push", self._maybe_push_instance)

                # Ripe experiments are reviewed on the tick, not only when a
                # task finishes. Reviewing from `_process_result` alone meant
                # an instance that emptied its queue never judged anything: the
                # branch sat reviewable, kept taking canary traffic it no
                # longer needed, and aged toward an expiry that *is* on a
                # timer — so it could expire without ever being judged. Most
                # instances work in bursts and then idle, which is exactly the
                # shape that never reviewed.
                if not self._shutdown_requested and (
                    time.monotonic() - self._last_evolution_review >= EVOLUTION_REVIEW_INTERVAL
                ):
                    self._last_evolution_review = time.monotonic()
                    await self._guarded("evolution review", self._maybe_review_evolution)

                # Top the pool up to the concurrency limit rather than
                # claiming a batch. A claimed task is marked `running`, so
                # claiming ahead both orphans work if the daemon dies and
                # freezes the order — the queue is re-read every tick so a
                # `critical` task that arrives late still goes next.
                while (
                    not self._shutdown_requested
                    and len(in_flight) < self.config.max_concurrent
                    and time.monotonic() >= self._claims_paused_until
                    and not self._superseded
                ):
                    try:
                        task = await asyncio.to_thread(self._next_claimable, len(in_flight))
                    except Exception as error:  # the board, not the work: retry next tick
                        self._tick_failed("claim", error)
                        break
                    if task is None:
                        break
                    in_flight.add(asyncio.create_task(self._run_claimed(task)))

                if in_flight:
                    _, in_flight = await asyncio.wait(
                        in_flight,
                        timeout=self.config.bbs_poll_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._shutdown_event.wait(),
                            timeout=self.config.bbs_poll_interval,
                        )

                if (
                    self.config.max_goals_per_run
                    and self._goals_processed >= self.config.max_goals_per_run
                    and not self._shutdown_requested
                ):
                    print(f"Reached max goals ({self.config.max_goals_per_run})")
                    self._shutdown_requested = True

        finally:
            await self._shutdown()

    async def _notify(self) -> None:
        from lrd.federation import notify

        await asyncio.to_thread(notify.sync, self.data_path)

    async def _auto_approve(self) -> None:
        """Release queued work this instance may run without a human."""
        approved_now = await asyncio.to_thread(self._bbs.auto_approve_tasks)  # type: ignore[union-attr]
        for approved in approved_now:
            print(f"Auto-approved task from {approved.submitter_id}: {approved.task_id}")

    async def _guarded(self, what: str, step: Any) -> None:
        """Run one piece of per-tick housekeeping; a failure costs the tick, not the daemon.

        The loop is unattended. An exception in approval or review used to
        propagate out of `run`, so one transient error — a board file being
        rewritten, a git lock — stopped the instance until somebody noticed.
        """
        try:
            await step()
        except Exception as error:
            self._tick_failed(what, error)

    def _tick_failed(self, what: str, error: Exception) -> None:
        self._degraded(f"{what} (retrying next tick)", error, event="tick_failed", step=what)

    def _degraded(
        self,
        what: str,
        error: Exception,
        task_id: str = "",
        event: str = "degraded",
        **fields: Any,
    ) -> None:
        """Carry on after a failure — but on the record, not just on stdout.

        The daemon degrades rather than stops in many places, on purpose. It
        used to do it silently or with a print nobody reads, which is how a
        broken persona after a merge, or an experiment losing its evidence,
        looked exactly like everything working. Never raises.
        """
        import traceback

        from lrd.core.console import warn

        message = f"{type(error).__name__}: {error}"
        with contextlib.suppress(Exception):
            warn(f"could not {what}: {message}")
            self._audit.log(
                event,
                task_id,
                what=what,
                error=message,
                traceback=traceback.format_exc()[-4000:],
                **fields,
            )

    async def _run_claimed(self, task: Any) -> None:
        """Execute a claimed task; if the daemon itself fails, the task fails visibly.

        `asyncio.wait` hands back finished tasks and the loop never looked at
        them, so an exception inside `_execute_task` was dropped — the error
        printed nowhere useful, and the task stayed `running` on the board
        until the next restart re-queued it. Now it is completed as a failure
        naming the error, with the traceback in the run log.
        """
        try:
            await self._execute_task(task)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            import traceback

            self._audit.log(
                "task_crashed",
                task.task_id,
                error=f"{type(error).__name__}: {error}",
                traceback=traceback.format_exc()[-4000:],
            )
            self._fail_task(
                task, f"the daemon failed running this task: {type(error).__name__}: {error}"
            )

    def _claim_data_path(self) -> Any | None:
        """Take an exclusive lock on this data directory, or return None.

        Shutdown is graceful: the loop keeps running until work in flight
        finishes, which can take as long as `task_timeout`. So `pkill` followed
        by a fresh start — the obvious way to restart a daemon — leaves two of
        them sharing one queue for minutes. They both claim tasks and both
        append to the run log, and the decision record then contains episodes
        whose decision came from one daemon and whose race came from the other.
        That is unrecoverable: the evidence looks fine and is wrong.

        `flock` is held by the open file description, so the kernel drops it
        when the process dies however it dies. There is no stale lock to clean
        up, which is the property a pid file does not have.

        Returns:
            The open handle to keep for the process's lifetime, or None when
            another daemon holds it.
        """
        import fcntl

        from lrd.core.process import daemon_lock

        path = daemon_lock(self.data_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Append mode, truncated only once the lock is ours: opening with "w"
        # emptied the running daemon's pid before failing to take the lock,
        # and `lrd daemon --stop` reads that pid.
        handle = path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return None
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        return handle

    def _next_claimable(self, pending: int) -> Task | None:
        """The next approved task this daemon may start, or None.

        Args:
            pending: How many of this run's goals are already in flight, so
                the cap counts work started rather than work finished.

        Returns:
            A task now marked `running`, or None when the queue is empty or
            the goal cap is reached.
        """
        if self._bbs is None:
            return None
        if self.config.max_goals_per_run and (
            self._goals_processed + pending >= self.config.max_goals_per_run
        ):
            return None
        approved: list[Task] = self._bbs.get_approved_tasks()
        for task in approved:
            if self._bbs.claim_task(task.task_id).success:
                return task
        return None

    def _reload_agent(self) -> None:
        """Refresh the cached agent identity after a harness merge."""
        try:
            from lrd.identity.agent import load_agent

            self._agent = load_agent(self.data_path / "agent.md")
        except Exception as error:  # keep the previous identity, on the record
            self._degraded("reload the persona after a merge; keeping the previous one", error)

    def _setup_signal_handlers(self) -> None:
        """Set up signal handlers for graceful shutdown and reload."""
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_shutdown_signal)
        loop.add_signal_handler(signal.SIGHUP, self._handle_reload_signal)

    def _handle_shutdown_signal(self) -> None:
        """Handle shutdown signal."""
        print("\nShutdown signal received...")
        self._shutdown_requested = True
        self._shutdown_event.set()

    def _handle_reload_signal(self) -> None:
        """Handle reload signal (SIGHUP)."""
        print("\nReload signal received, refreshing identity...")
        self._reload_agent()

    async def _shutdown(self) -> None:
        """Shutdown the daemon."""
        print("Shutting down daemon...")

        # Stop all connectors
        for connector in self._connectors:
            try:
                await connector.stop()
            except Exception as e:
                print(f"Warning: Error stopping connector {connector.name}: {e}")

        # The last word on the board: whatever the final tasks wrote.
        await self._guarded(
            "state snapshot", functools.partial(self._maybe_snapshot_state, force=True)
        )
        # And a copy of it elsewhere, so the next host starts from here.
        await self._guarded(
            "instance push", functools.partial(self._maybe_push_instance, force=True)
        )

        print(f"Daemon stopped. Goals processed: {self._goals_processed}")


async def run_daemon(
    data_path: str | Path,
    connectors: dict[str, dict[str, Any]] | None = None,
    executor: str = "claude_code",
    executor_config: dict[str, Any] | None = None,
    max_goals: int | None = None,
    max_concurrent: int = 3,
    enable_evaluation: bool = True,
    max_gate_retries: int = 2,
    enable_evolution: bool = True,
    evolution_every: int = 50,
    target_repo: str = "",
    max_followup_depth: int = 3,
) -> None:
    """Run the agent daemon.

    Args:
        data_path: Base data directory.
        connectors: BBS connector configurations.
        executor: Executor name (claude_code, api, local).
        executor_config: Executor-specific configuration.
        max_goals: Maximum goals to process (None = unlimited).
        max_concurrent: Maximum concurrent task executions.
        enable_evaluation: If True, run evaluator after execution.
        max_gate_retries: Re-executions allowed when a task's verifier fails.
        enable_evolution: If True, run harness evolution experiments.
        evolution_every: Queue an evolution proposal every N processed goals.
        target_repo: Managed repo — tasks run in per-task worktrees of it.
        max_followup_depth: Evaluator follow-up chain limit.
    """
    config = DaemonConfig(
        connectors=connectors or {},
        executor=executor,
        executor_config=executor_config or {},
        max_goals_per_run=max_goals,
        max_concurrent=max_concurrent,
        enable_evaluation=enable_evaluation,
        max_gate_retries=max_gate_retries,
        enable_evolution=enable_evolution,
        evolution_every=evolution_every,
        target_repo=target_repo,
        max_followup_depth=max_followup_depth,
    )

    daemon = AgentDaemon(data_path, config)
    await daemon.run()
