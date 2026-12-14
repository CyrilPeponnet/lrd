"""Scheduled tasks: carried like a gateway task, guarded against overlap and floods.

The defects: a schedule's `metadata` was dropped between config and task; a
task could not be given an executor, a verifier or a caller's context; a
slow run was joined by the next firing; and the day was always the host's.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from lrd.core import runlog
from lrd.federation.bbs import BBS, TaskState, TrustLevel
from lrd.federation.connectors.cron import (
    CronConnector,
    CronConnectorConfig,
    CronSchedule,
    _day,
    schedules_from,
)

SWEEP = {
    "schedule": "*/15 * * * *",
    "goal": "Run the sweep playbook",
    "task_id": "sweep",
    "executor": "pi-fast",
    "verifier": "python3 /srv/checks/report.py",
    "kind": "sweep",
    "context": {"kind": "sweep", "scope": "all"},
    "metadata": {"trait": "sweeper"},
    "overlap": "skip",
    "max_per_day": 3,
    "timezone": "UTC",
}


def _connector(tmp_path: Path, *entries: dict) -> CronConnector:
    schedules, problems = schedules_from({"schedules": list(entries)})
    assert problems == []
    return CronConnector(_board(tmp_path), CronConnectorConfig(schedules=schedules))


def _board(tmp_path: Path) -> BBS:
    """A board with the `cron:*` delegation `lrd create` grants."""
    bbs = BBS(tmp_path, "a-01", "SHA256:a01")
    bbs.set_trust(
        agent_id="cron:*",
        fingerprint="internal:cron",
        level=TrustLevel.DELEGATED,
        granted_by="genesis",
    )
    return bbs


def _fire(connector: CronConnector, index: int = 0):
    schedule = connector._config.schedules[index]
    return connector.fire(schedule, schedule.now())


class TestAScheduleCarriesWhatAGatewayTaskDoes:
    def test_executor_verifier_kind_context_and_metadata_reach_the_task(
        self, tmp_path: Path
    ) -> None:
        connector = _connector(tmp_path, SWEEP)
        task = _fire(connector)

        board = connector.bbs.get_task(task.task_id).value
        assert (board.executor, board.verifier, board.kind) == (
            "pi-fast",
            "python3 /srv/checks/report.py",
            "sweep",
        )
        context = json.loads(board.context)
        assert context["kind"] == "sweep" and context["scope"] == "all"
        assert context["cron"]["metadata"] == {"trait": "sweeper"}
        assert context["cron"]["task_id"] == "sweep" and context["cron"]["timezone"] == "UTC"
        assert board.state is TaskState.APPROVED  # auto-approved, as before
        assert board.submitter_id == "cron:sweep"

    def test_a_schedule_with_none_of_it_reads_as_it_always_did(self, tmp_path: Path) -> None:
        connector = _connector(tmp_path, {"schedule": "0 * * * *", "goal": "hourly"})
        board = connector.bbs.get_task(_fire(connector).task_id).value
        assert set(json.loads(board.context)) == {
            "task_id",
            "schedule",
            "scheduled_time",
            "triggered_at",
            "metadata",
        }
        assert (board.executor, board.verifier) == ("", "")

    def test_a_string_context_keeps_its_text(self, tmp_path: Path) -> None:
        connector = _connector(tmp_path, {"goal": "g", "context": "Check the queue."})
        context = connector.bbs.get_task(_fire(connector).task_id).value.context
        assert context.startswith("Check the queue.\n\ncron: {")

    def test_the_daemon_passes_every_field_through(self, tmp_path: Path) -> None:
        """The dropped-`metadata` defect: the daemon built schedules from four keys."""
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir()
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        daemon = AgentDaemon(data, DaemonConfig(connectors={"cron": {"schedules": [SWEEP]}}))
        daemon._init_bbs()  # builds the connectors too

        (cron,) = [c for c in daemon._connectors if isinstance(c, CronConnector)]
        (schedule,) = cron._config.schedules
        assert schedule.metadata == {"trait": "sweeper"} and schedule.executor == "pi-fast"
        assert schedule.overlap == "skip" and schedule.max_per_day == 3


class TestGuards:
    def test_overlap_skip_waits_for_the_last_run_to_end(self, tmp_path: Path) -> None:
        connector = _connector(tmp_path, {**SWEEP, "max_per_day": 0})
        first = _fire(connector)
        assert _fire(connector) is None  # the first is approved, not finished
        assert connector.bbs.claim_task(first.task_id).success
        assert _fire(connector) is None  # running

        connector.bbs.complete_task(first.task_id, outcome="failure", summary="x")
        assert _fire(connector) is not None  # failed is over too

        (skip, *_) = runlog.read(connector.bbs.data_path, "cron_skipped")
        assert skip["schedule"] == "sweep" and first.task_id in skip["reason"]

    def test_overlap_allow_fires_regardless(self, tmp_path: Path) -> None:
        connector = _connector(tmp_path, {"goal": "g"})
        assert _fire(connector) is not None and _fire(connector) is not None

    def test_skip_if_running_means_overlap_skip(self) -> None:
        schedule = CronSchedule.from_dict({"goal": "g", "skip_if_running": True})
        assert schedule.overlap == "skip"

    def test_max_per_day_caps_the_day(self, tmp_path: Path) -> None:
        connector = _connector(tmp_path, {**SWEEP, "overlap": "allow", "max_per_day": 2})
        assert _fire(connector) is not None and _fire(connector) is not None
        assert _fire(connector) is None
        (skip,) = runlog.read(connector.bbs.data_path, "cron_skipped")
        assert "max_per_day 2 reached" in skip["reason"]

    def test_the_day_is_the_schedules_day(self) -> None:
        late_utc = "2026-12-14T23:30:00+00:00"
        assert (
            _day(
                late_utc, CronSchedule(schedule="* * * * *", goal="g", timezone="UTC").zone()
            ).isoformat()
            == "2026-12-14"
        )
        tokyo = CronSchedule(schedule="* * * * *", goal="g", timezone="Asia/Tokyo").zone()
        assert _day(late_utc, tokyo).isoformat() == "2026-12-15"


class TestTimezone:
    def test_times_are_in_the_schedules_zone(self) -> None:
        schedule = CronSchedule(schedule="0 9 * * *", goal="g", timezone="UTC")
        assert schedule.now().utcoffset().total_seconds() == 0

    def test_the_cron_expression_is_read_in_that_zone(self) -> None:
        from croniter import croniter

        schedule = CronSchedule(schedule="0 9 * * *", goal="g", timezone="Asia/Tokyo")
        start = datetime(2026, 12, 14, 0, 0, tzinfo=UTC).astimezone(schedule.zone())
        nxt = croniter(schedule.schedule, start).get_next(datetime)
        assert (nxt.hour, nxt.utcoffset().total_seconds()) == (9, 9 * 3600)

    def test_no_zone_is_local_time_as_before(self) -> None:
        assert CronSchedule(schedule="* * * * *", goal="g").now().tzinfo is None


class TestRefusals:
    @pytest.mark.parametrize(
        "entry, says",
        [
            ({"goal": "g", "overlap": "queue"}, "overlap is allow or skip"),
            ({"goal": "g", "timezone": "Mars/Base"}, "unknown timezone"),
            ({"goal": "g", "max_per_day": -1}, "max_per_day"),
            ({"goal": "g", "verfier": "true"}, "unknown keys verfier"),
            ({"goal": "g", "context": ["a"]}, "context is a mapping or a string"),
        ],
    )
    def test_a_bad_entry_is_left_out_and_said(self, entry: dict, says: str) -> None:
        good, problems = schedules_from({"schedules": [entry, {"goal": "fine"}]})
        assert [s.goal for s in good] == ["fine"]
        assert len(problems) == 1 and says in problems[0]


class TestReload:
    def _config(self, path: Path, *entries: dict) -> None:
        path.write_text(
            yaml.safe_dump({"daemon": {"connectors": {"cron": {"schedules": list(entries)}}}})
        )

    def test_a_changed_config_replaces_the_schedules(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        self._config(config, {"goal": "a", "task_id": "a"})
        schedules, _ = schedules_from({"schedules": [{"goal": "a", "task_id": "a"}]})
        connector = CronConnector(
            _board(tmp_path),
            CronConnectorConfig(schedules=schedules, config_path=str(config)),
        )

        assert asyncio.run(connector.reload()) is False  # unchanged
        self._config(config, {"goal": "a", "task_id": "a"}, {**SWEEP})
        assert asyncio.run(connector.reload()) is True
        assert [s.task_id for s in connector._config.schedules] == ["a", "sweep"]

    def test_an_unreadable_config_keeps_the_schedules(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text("daemon: [unclosed")
        connector = _connector(tmp_path, {"goal": "keep"})
        connector._config.config_path = str(config)
        assert asyncio.run(connector.reload()) is False
        assert [s.goal for s in connector._config.schedules] == ["keep"]


class TestReloadReadsWhatTheDaemonRead:
    """Reload read `config.yaml` alone: schedules kept in `config.local.yaml`
    were never reloaded, and touching `config.yaml` replaced them with none."""

    def _watching(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps) -> list[str]:
        from lrd.core.config import load_config
        from lrd.federation.connectors import cron

        monkeypatch.setattr(cron, "RELOAD_EVERY", 0.01)
        config = tmp_path / "config.yaml"
        local = tmp_path / "config.local.yaml"
        config.write_text("daemon: {max_concurrent: 1}\n")
        local.write_text(
            yaml.safe_dump(
                {
                    "daemon": {
                        "connectors": {"cron": {"schedules": [{"goal": "kev", "task_id": "kev"}]}}
                    }
                }
            )
        )
        section = load_config(config)["daemon"]["connectors"]["cron"]  # as the daemon builds it
        schedules, _ = schedules_from(section)
        connector = CronConnector(
            _board(tmp_path), CronConnectorConfig(schedules=schedules, config_path=str(config))
        )

        async def run() -> list[str]:
            await connector.start()
            for n, step in enumerate(steps, start=1):
                step(config, local)
                os.utime(local if step.__name__.endswith("local") else config, (1e9 + n, 1e9 + n))
                await asyncio.sleep(0.1)
            ids = [s.task_id for s in connector._config.schedules]
            await connector.stop()
            return ids

        return asyncio.run(run())

    def test_touching_config_yaml_keeps_the_local_schedules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def touch_config(config: Path, local: Path) -> None:
            config.write_text("daemon: {max_concurrent: 2}\n")

        assert self._watching(tmp_path, monkeypatch, [touch_config]) == ["kev"]

    def test_an_edit_to_config_local_yaml_reloads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def edit_local(config: Path, local: Path) -> None:
            entries = [{"goal": "kev", "task_id": "kev"}, {"goal": "more", "task_id": "more"}]
            local.write_text(
                yaml.safe_dump({"daemon": {"connectors": {"cron": {"schedules": entries}}}})
            )

        assert self._watching(tmp_path, monkeypatch, [edit_local]) == ["kev", "more"]


class TestCronTrust:
    def test_the_genesis_cron_trust_covers_every_schedule_and_nothing_else(
        self, tmp_path: Path
    ) -> None:
        """`lrd create` trusts `cron:*`; exact-id lookup left every cron task pending."""
        bbs = _board(tmp_path)
        assert bbs.get_trust("cron:nightly") is TrustLevel.DELEGATED
        assert bbs.get_trust("webhook:nightly") is TrustLevel.NONE
        assert bbs.get_trust("cronjob") is TrustLevel.NONE
