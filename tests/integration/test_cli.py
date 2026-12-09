"""Tests for CLI commands."""

import argparse
import os
import subprocess
from pathlib import Path

import pytest

from lrd.cli.commands.bbs import cmd_bbs_results, cmd_bbs_tasks_list
from lrd.cli.commands.daemon import select_connectors
from lrd.cli.commands.evolution import cmd_evolution_show
from lrd.cli.commands.memory import (
    cmd_memory_add,
    cmd_memory_check,
    cmd_memory_index,
    cmd_memory_search,
    cmd_memory_show,
)
from lrd.cli.commands.policy import cmd_policy_episodes
from lrd.cli.commands.skills import cmd_skills_list, cmd_skills_show


def _ns(data_path: Path, **kw: object) -> argparse.Namespace:
    return argparse.Namespace(data_path=str(data_path), **kw)


def _add(data_path: Path, text: str, file: str = "MEMORY.md", pin: bool = False) -> int:
    return cmd_memory_add(_ns(data_path, text=text, file=file, pin=pin, source=None, force=False))


class TestMemoryCommands:
    """`lrd memory` — add, search, show, index, check."""

    def test_search_no_results(self, lrd_workspace: Path) -> None:
        args = _ns(lrd_workspace / "data", query=["nonexistent"], limit=10, json=False)
        assert cmd_memory_search(args) == 0

    def test_add_then_search(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        data = lrd_workspace / "data"
        assert _add(data, "Redis client pinned to five", file="procedures/redis") == 0
        capsys.readouterr()
        assert cmd_memory_search(_ns(data, query=["redis"], limit=10, json=True)) == 0
        import json

        (hit,) = json.loads(capsys.readouterr().out)
        assert hit["file"] == "procedures/redis.md" and hit["sources"] == ["operator"]

    def test_add_takes_the_task_as_source(
        self, lrd_workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lrd.capabilities.memory import entries

        data = lrd_workspace / "data"
        monkeypatch.setenv("LRD_TASK_ID", "20261006-abcd")
        assert _add(data, "Always use bun", file="procedures/tooling", pin=True) == 0
        (entry,) = entries(data)
        assert entry.sources == ["task:20261006-abcd"] and entry.pinned

    def test_show(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        data = lrd_workspace / "data"
        _add(data, "Staging is db-2", file="world/staging")
        assert cmd_memory_show(_ns(data, file="world/staging")) == 0
        out = capsys.readouterr().out
        assert "Staging is db-2" in out and "MEMORY.md" in out  # linked from the index
        assert cmd_memory_show(_ns(data, file="world/nope")) == 1
        assert cmd_memory_show(_ns(data, file="../../agent")) == 1

    def test_index_and_check(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        data = lrd_workspace / "data"
        _add(data, "Every run needs this")
        capsys.readouterr()
        assert cmd_memory_index(_ns(data, json=False)) == 0
        assert "Every run needs this" in capsys.readouterr().out
        assert cmd_memory_check(_ns(data, json=False)) == 0
        (data / "memory" / "world").mkdir()
        (data / "memory" / "world" / "loose.md").write_text("- unsourced\n")
        assert cmd_memory_check(_ns(data, json=False)) == 1


class TestSkillsCommands:
    """Tests for skills CLI commands."""

    def test_skills_list_empty(self, lrd_workspace: Path) -> None:
        """Test skills list with no skills."""
        args = argparse.Namespace(
            data_path=str(lrd_workspace / "data"),
            category=None,
        )
        result = cmd_skills_list(args)
        assert result == 0

    def test_skills_list_with_skills(self, lrd_workspace: Path) -> None:
        """Test skills list shows installed skills."""
        from lrd.capabilities.skills import install_core_skills

        data_path = lrd_workspace / "data"
        skills_path = data_path / "skills"

        # Install core skills
        install_core_skills(skills_path)

        args = argparse.Namespace(
            data_path=str(data_path),
            category=None,
        )
        result = cmd_skills_list(args)
        assert result == 0

    def test_skills_list_filter_category(self, lrd_workspace: Path) -> None:
        """Test skills list filters by category."""
        from lrd.capabilities.skills import install_core_skills

        data_path = lrd_workspace / "data"
        skills_path = data_path / "skills"

        install_core_skills(skills_path)

        args = argparse.Namespace(
            data_path=str(data_path),
            category="core",
        )
        result = cmd_skills_list(args)
        assert result == 0

    def test_skills_show_not_found(self, lrd_workspace: Path) -> None:
        """Test skills show with nonexistent skill."""
        args = argparse.Namespace(
            data_path=str(lrd_workspace / "data"),
            skill_name="nonexistent-skill",
        )
        result = cmd_skills_show(args)
        assert result == 1  # Not found

    def test_skills_show_found(self, lrd_workspace: Path) -> None:
        """Test skills show displays existing skill."""
        from lrd.capabilities.skills import install_core_skills

        data_path = lrd_workspace / "data"
        skills_path = data_path / "skills"

        install_core_skills(skills_path)

        args = argparse.Namespace(
            data_path=str(data_path),
            skill_name="memory",
        )
        result = cmd_skills_show(args)
        assert result == 0


class TestEvolutionCommands:
    """Tests for evolution CLI commands."""

    @pytest.fixture
    def instance(self, temp_dir: Path) -> Path:
        """A minimal instance repo: harness tracked at root, nested memory repo."""
        root = temp_dir / "instance"
        data = root / "data"
        (data / "skills" / "core" / "hello").mkdir(parents=True)
        (data / "skills" / "core" / "hello" / "SKILL.md").write_text(
            "---\nname: hello\ndescription: says hello\n---\nSay hello."
        )
        (data / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")
        (data / ".gitignore").write_text("memory/\nworkspace/\n")
        (root / "config.yaml").write_text("agent:\n  name: test-agent\n")

        def _git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)

        _git("init")
        _git("config", "user.email", "t@lrd")
        _git("config", "user.name", "T")
        _git("add", "-A")
        _git("commit", "-m", "genesis")

        memory = data / "memory"
        (memory / "events").mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=memory, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "t@lrd"], cwd=memory, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=memory, capture_output=True)

        return data

    def test_evolution_show_not_found(self, instance: Path) -> None:
        """Test evolution show with an unknown experiment name."""
        args = argparse.Namespace(data_path=str(instance), name="nonexistent")
        result = cmd_evolution_show(args)
        assert result == 1

    def test_evolution_show_found(self, instance: Path, capsys: pytest.CaptureFixture) -> None:
        """Test evolution show prints hypothesis, stats, and diff for an active experiment."""
        from lrd.capabilities.evolution import propose_experiment

        exp = propose_experiment(instance, "sharper-persona", "persona should emphasize X").value
        assert exp is not None

        # Give the branch a change so the diff isn't empty.
        skill_path = Path(exp.worktree) / "data" / "skills" / "core" / "hello" / "SKILL.md"
        skill_path.write_text(
            "---\nname: hello\ndescription: says hello better\n---\nSay hello warmly."
        )
        subprocess.run(["git", "add", "-A"], cwd=exp.worktree, capture_output=True, check=True)
        subprocess.run(
            ["git", "commit", "-m", "evolve: warmer hello"],
            cwd=exp.worktree,
            capture_output=True,
            check=True,
        )

        args = argparse.Namespace(data_path=str(instance), name="sharper-persona")
        result = cmd_evolution_show(args)
        assert result == 0

        captured = capsys.readouterr()
        assert "sharper-persona" in captured.out
        assert "persona should emphasize X" in captured.out
        assert "Diff vs base" in captured.out
        assert "warmly" in captured.out


class TestCliHelp:
    """Tests for CLI help handlers."""

    def test_memory_help_message(self, capsys: pytest.CaptureFixture) -> None:
        """Test memory command without subcommand shows help."""
        import sys

        from lrd.__main__ import main

        # Simulate running "lrd memory"
        old_argv = sys.argv
        sys.argv = ["lrd", "memory"]

        try:
            result = main()
        finally:
            sys.argv = old_argv

        assert result == 1  # Returns 1 when showing help
        captured = capsys.readouterr()
        assert "Usage: lrd memory <command>" in captured.out
        assert "search" in captured.out
        assert "show" in captured.out
        assert "add" in captured.out

    def test_skills_help_message(self, capsys: pytest.CaptureFixture) -> None:
        """Test skills command without subcommand shows help."""
        import sys

        from lrd.__main__ import main

        old_argv = sys.argv
        sys.argv = ["lrd", "skills"]

        try:
            result = main()
        finally:
            sys.argv = old_argv

        assert result == 1
        captured = capsys.readouterr()
        assert "Usage: lrd skills <command>" in captured.out
        assert "list" in captured.out
        assert "show" in captured.out


class TestBbsTasksCommands:
    """Tests for `lrd bbs tasks list`."""

    def _init_agent(self, data_path: Path) -> None:
        (data_path / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")

    def test_tasks_list_json(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        """--json prints tasks as a JSON array with the expected fields."""
        import json

        from lrd.federation.bbs import BBS

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)

        bbs = BBS(data_path, "test-agent", "SHA256:abc")
        bbs.publish_task(
            goal="Fix the bug",
            submitter_id="webhook:github",
            submitter_fingerprint="SHA256:abc",
            source="webhook",
        )

        args = argparse.Namespace(data_path=str(data_path), state=None, json=True)
        result = cmd_bbs_tasks_list(args)
        assert result == 0

        captured = capsys.readouterr()
        tasks = json.loads(captured.out)
        assert isinstance(tasks, list)
        assert len(tasks) == 1
        task = tasks[0]
        assert set(task.keys()) == {
            "task_id",
            "state",
            "goal",
            "source",
            "submitter_id",
            "kind",
            "needs",
            "verifier",
            "peer_result",
            "executor",
            "compete",
            # What came of it, so a consumer need not fetch every result
            "headline",
            # Why it ended that way, when a person ended it (a rejection)
            "reason",
            "created_at",
            "meta",
            "depth",
        }
        assert task["goal"] == "Fix the bug"
        assert task["state"] == "pending"
        assert task["source"] == "webhook"

    def test_listings_are_oldest_first(
        self,
        lrd_workspace: Path,
        capsys: pytest.CaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`tasks list` and `results list` sort by created_at, oldest first.

        Both used to print in whatever order `glob` returned the board's files,
        which on APFS is no order anybody could read. The board is patched to
        hand rows back shuffled, so the test does not depend on the filesystem
        happening to agree.
        """
        import json

        from lrd.federation.bbs import BBS
        from lrd.federation.queue import Task, TaskResult

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        stamps = {
            "t-mid": "2026-02-01T00:00:00",
            "t-new": "2026-03-01T00:00:00",
            "t-old": "2026-01-01T00:00:00",
        }
        shuffled = ["t-mid", "t-new", "t-old"]

        tasks = [
            Task(
                task_id=i, goal=i, submitter_id="me", submitter_fingerprint="", created_at=stamps[i]
            )
            for i in shuffled
        ]
        monkeypatch.setattr(BBS, "get_all_tasks", lambda self: list(tasks))
        cmd_bbs_tasks_list(argparse.Namespace(data_path=str(data_path), state=None, json=True))
        listed = [t["task_id"] for t in json.loads(capsys.readouterr().out)]
        assert listed == ["t-old", "t-mid", "t-new"]
        cmd_bbs_tasks_list(
            argparse.Namespace(data_path=str(data_path), state=None, json=True, last=2)
        )
        assert [t["task_id"] for t in json.loads(capsys.readouterr().out)] == ["t-mid", "t-new"]
        bad = argparse.Namespace(data_path=str(data_path), state=None, json=True, last=-1)
        assert cmd_bbs_tasks_list(bad) == 1
        capsys.readouterr()

        results = [
            TaskResult(
                result_id=f"r-{i}",
                task_id=i,
                executor_id="me",
                outcome="success",
                summary=i,
                created_at=stamps[i],
            )
            for i in shuffled
        ]
        monkeypatch.setattr(BBS, "get_all_results", lambda self: list(results))
        cmd_bbs_results(argparse.Namespace(data_path=str(data_path)))
        out = capsys.readouterr().out
        assert out.index("t-old") < out.index("t-mid") < out.index("t-new")

    def test_tasks_list_json_reads_back_what_was_submitted(
        self, lrd_workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """`kind`, `needs` and `verifier` survive the round trip.

        They are submit-time fields with no other reader: `kind` is what groups
        delivery rates for a conditional policy and what the fleet ledger counts
        against, so a listing that drops it cannot answer "how am I doing at
        this sort of work?" from outside the daemon.
        """
        import json

        from lrd.federation.bbs import BBS

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)

        bbs = BBS(data_path, "test-agent", "SHA256:abc")
        bbs.publish_task(
            goal="Roll out v2",
            submitter_id="webhook:github",
            submitter_fingerprint="SHA256:abc",
            kind="deploy",
            needs=["cmd:kubectl"],
            verifier="pytest -q",
        )

        args = argparse.Namespace(data_path=str(data_path), state=None, json=True)
        assert cmd_bbs_tasks_list(args) == 0

        (task,) = json.loads(capsys.readouterr().out)
        assert task["kind"] == "deploy"
        assert task["needs"] == ["cmd:kubectl"]
        assert task["verifier"] == "pytest -q"

    def test_the_listing_says_who_asked(
        self, lrd_workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """`submitter_id` is how "what has that peer sent me?" gets answered.

        The connector records it for every imported task, and the projection
        dropped it — so the one field identifying the sender was unreadable
        from outside the daemon.
        """
        import json

        from lrd.federation.bbs import BBS

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        bbs = BBS(data_path, "test-agent", "SHA256:abc")
        bbs.publish_task(
            goal="Audit the deps",
            submitter_id="b-01",
            submitter_fingerprint="SHA256:bbb",
            source="fleet",
        )

        args = argparse.Namespace(data_path=str(data_path), state=None, json=True)
        assert cmd_bbs_tasks_list(args) == 0

        (task,) = json.loads(capsys.readouterr().out)
        assert task["submitter_id"] == "b-01"
        assert task["source"] == "fleet"

    def _three_origins(self, data_path: Path) -> None:
        from lrd.federation.bbs import BBS

        bbs = BBS(data_path, "test-agent", "SHA256:abc")
        for goal, submitter, source in (
            ("from a peer", "b-01", "fleet"),
            ("from another peer", "c-01", "fleet"),
            ("from a webhook", "webhook:github", "webhook"),
            ("my own follow-up", "test-agent", "followup:2"),
        ):
            bbs.publish_task(
                goal=goal,
                submitter_id=submitter,
                submitter_fingerprint="SHA256:x",
                source=source,
            )

    def test_filtering_by_origin_channel(
        self, lrd_workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        import json

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        self._three_origins(data_path)

        args = argparse.Namespace(
            data_path=str(data_path), state=None, json=True, source="fleet", sender=None
        )
        assert cmd_bbs_tasks_list(args) == 0

        tasks = json.loads(capsys.readouterr().out)
        assert sorted(t["submitter_id"] for t in tasks) == ["b-01", "c-01"]

    def test_filtering_by_origin_matches_the_prefix(
        self, lrd_workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """`--source followup` catches every depth, not just `followup:1`."""
        import json

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        self._three_origins(data_path)

        args = argparse.Namespace(
            data_path=str(data_path), state=None, json=True, source="followup", sender=None
        )
        assert cmd_bbs_tasks_list(args) == 0

        (task,) = json.loads(capsys.readouterr().out)
        assert task["source"] == "followup:2"

    def test_filtering_by_sender(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        """The question a fleet operator actually asks: what did b-01 send?"""
        import json

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        self._three_origins(data_path)

        args = argparse.Namespace(
            data_path=str(data_path), state=None, json=True, source=None, sender="b-01"
        )
        assert cmd_bbs_tasks_list(args) == 0

        (task,) = json.loads(capsys.readouterr().out)
        assert task["goal"] == "from a peer"

    def test_filters_compose(self, lrd_workspace: Path, capsys: pytest.CaptureFixture) -> None:
        import json

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)
        self._three_origins(data_path)

        args = argparse.Namespace(
            data_path=str(data_path), state=None, json=True, source="webhook", sender="b-01"
        )
        assert cmd_bbs_tasks_list(args) == 0

        assert json.loads(capsys.readouterr().out) == []

    def test_tasks_list_json_empty(
        self, lrd_workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--json prints an empty JSON array when there are no tasks."""
        import json

        data_path = lrd_workspace / "data"
        self._init_agent(data_path)

        args = argparse.Namespace(data_path=str(data_path), state=None, json=True)
        result = cmd_bbs_tasks_list(args)
        assert result == 0

        captured = capsys.readouterr()
        assert json.loads(captured.out) == []


class TestReplayHistoryFlag:
    """The point being judged and the point that recorded it are different."""

    def _tape(self, data_path: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(data_path)
        for i in range(5):
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={"goal": "g", "default_profile": "fast", "requested": ["fast", "deep"]},
                choice=["fast", "deep"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {"profile": "fast", "outcome": "failure", "usage": {"cost_usd": 0.01}},
                    {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.05}},
                ],
            )

    def test_a_tournament_can_score_a_plan_that_never_ran(self, temp_dir: Path) -> None:
        """Off-policy evaluation: the record has every profile's outcome."""
        from lrd.runtime import replay
        from lrd.runtime.policy import Policy

        self._tape(temp_dir)
        recorded = replay.episodes(temp_dir, "competitors")
        assert recorded, "the tournament should be readable"

        class Escalate(Policy):
            def attempts(self, context: dict) -> list:
                return ["fast", "deep"]

        scored = replay.score(Escalate(), recorded, "attempts")
        assert scored.scored == 5
        assert scored.delivered == 5  # the plan escalates past the failure

    def test_reading_the_wrong_point_finds_nothing(self, temp_dir: Path) -> None:
        """Which is why the flag exists — the default would have said 'no episodes'."""
        from lrd.runtime import replay

        self._tape(temp_dir)
        assert replay.episodes(temp_dir, "attempts") == []


class TestPolicyEpisodes:
    """The per-episode view: the aggregates say which, this says where."""

    def _tape(self, data_path: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(data_path)
        for i, (fast_ok, secs) in enumerate([(True, 30.0), (False, 145.0)]):
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={
                    "goal": f"make tests/test_thing{i}.py pass",
                    "default_profile": "fast",
                    "requested": ["fast", "deep"],
                },
                choice=["fast", "deep"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {
                        "profile": "fast",
                        "outcome": "success" if fast_ok else "failure",
                        "usage": {"cost_usd": 0.01, "duration_ms": secs * 1000},
                    },
                    {
                        "profile": "deep",
                        "outcome": "success",
                        "usage": {"cost_usd": 0.05, "duration_ms": 50_000},
                    },
                ],
            )

    def test_it_names_the_gate_each_goal_was_judged_by(
        self, temp_dir: Path, capsys: pytest.CaptureFixture
    ) -> None:
        self._tape(temp_dir)
        args = argparse.Namespace(data_path=str(temp_dir), point="competitors", history="")
        assert cmd_policy_episodes(args) == 0
        out = capsys.readouterr().out

        assert "thing0" in out and "thing1" in out
        assert "FAIL" in out  # the one that did not deliver
        assert "145s" in out  # and how long it took to not deliver

    def test_nothing_recorded_says_so_rather_than_printing_a_header(
        self, temp_dir: Path, capsys: pytest.CaptureFixture
    ) -> None:
        args = argparse.Namespace(data_path=str(temp_dir), point="competitors", history="")
        assert cmd_policy_episodes(args) == 0
        assert "No scorable episodes" in capsys.readouterr().out


class TestCliPricesMatchTheDaemon:
    """The CLI must answer with the gate's prices, not with zero.

    `lrd evolution show` recomputes the replay verdict so an operator can see
    it before it fires. It did so with the default weights while the daemon
    gated with the instance's configuration, so a branch about to be killed
    for costing an hour of wall-clock was displayed as passing.
    """

    def _args(self, tmp: Path, **over: object) -> object:
        from types import SimpleNamespace

        (tmp / "config.yaml").write_text(
            "daemon:\n  delivery_value: 2.0\n  hour_value: 5.0\n  token_price: 0.5\n"
        )
        base = {
            "config": str(tmp / "config.yaml"),
            "delivery_value": None,
            "hour_value": None,
            "token_price": None,
        }
        return SimpleNamespace(**{**base, **over})

    def test_it_reads_the_instance_prices(self, temp_dir: Path) -> None:
        from lrd.cli.commands.policy import _instance_weights

        weights = _instance_weights(self._args(temp_dir))

        assert (weights.delivery_value, weights.hour_value, weights.token_price) == (2.0, 5.0, 0.5)

    def test_an_explicit_flag_still_wins(self, temp_dir: Path) -> None:
        from lrd.cli.commands.policy import _instance_weights

        weights = _instance_weights(self._args(temp_dir, hour_value=40.0))

        assert weights.hour_value == 40.0
        assert weights.delivery_value == 2.0  # the rest still come from config

    def test_an_explicit_zero_is_not_mistaken_for_absence(self, temp_dir: Path) -> None:
        """Which is why the flags default to None rather than 0."""
        from lrd.cli.commands.policy import _instance_weights

        assert _instance_weights(self._args(temp_dir, hour_value=0.0)).hour_value == 0.0

    def test_a_missing_config_falls_back_to_defaults(self, temp_dir: Path) -> None:
        from types import SimpleNamespace

        from lrd.cli.commands.policy import _instance_weights

        weights = _instance_weights(
            SimpleNamespace(
                config=str(temp_dir / "nope.yaml"),
                delivery_value=None,
                hour_value=None,
                token_price=None,
            )
        )

        assert weights.delivery_value == 1.0 and weights.hour_value == 0.0


class TestSelectConnectors:
    """`--connectors` selects; it must never silently describe.

    The flag used to reset the connector map and recognise two names, so any
    other name was dropped without a word and the daemon fell through to the
    webhook default — running a connector nobody asked for, and looking
    healthy while doing it.
    """

    def test_configured_connector_keeps_its_settings(self) -> None:
        configured = {"fleet": {"remote": "/srv/fleet.git", "poll": 10.0}}

        selected, unknown = select_connectors("fleet", configured)

        assert unknown == []
        assert selected == {"fleet": {"remote": "/srv/fleet.git", "poll": 10.0}}

    def test_standalone_connectors_need_no_config(self) -> None:
        selected, unknown = select_connectors("webhook,cron", {})

        assert unknown == []
        assert set(selected) == {"webhook", "cron"}

    def test_unknown_name_is_reported_not_dropped(self) -> None:
        selected, unknown = select_connectors("fleet", {})

        assert unknown == ["fleet"]
        assert selected == {}

    def test_selection_narrows_what_is_configured(self) -> None:
        configured = {"fleet": {"remote": "/srv/f.git"}, "cron": {"schedules": ["x"]}}

        selected, _ = select_connectors("cron", configured)

        assert set(selected) == {"cron"}
        assert selected["cron"] == {"schedules": ["x"]}

    def test_a_standalone_default_is_never_shared(self) -> None:
        """Two daemons must not mutate one another's connector config."""
        first, _ = select_connectors("webhook", {})
        second, _ = select_connectors("webhook", {})
        first["webhook"]["port"] = 9999

        assert second["webhook"]["port"] == 8080

    def test_blank_entries_are_ignored(self) -> None:
        selected, unknown = select_connectors(" cron , ,", {})

        assert unknown == []
        assert set(selected) == {"cron"}


class TestConfigTravelsToSubprocesses:
    """A task's `lrd ...` must see what the daemon was configured with.

    Skills tell the agent to run plain `lrd fleet peers`. `--config` defaults
    to a relative `config.yaml`, which is not in a task work dir, so anything
    living in config rather than the data directory — the fleet remote above
    all — was invisible from inside a task. An agent asked to find a peer got
    "No fleet remote configured" and could not tell it was federated.
    """

    def test_config_is_exported_when_it_exists(self, tmp_path: Path) -> None:
        from lrd.cli.app import _export_environment

        cfg = tmp_path / "config.yaml"
        cfg.write_text("agent: {name: a}\n")
        _export_environment(str(tmp_path / "data"), str(cfg))

        assert os.environ["LRD_CONFIG"] == str(cfg.resolve())

    def test_a_missing_config_is_not_exported(self, tmp_path: Path) -> None:
        """The default is a relative path that usually does not exist."""
        from lrd.cli.app import _export_environment

        os.environ.pop("LRD_CONFIG", None)
        _export_environment(str(tmp_path / "data"), str(tmp_path / "absent.yaml"))

        assert "LRD_CONFIG" not in os.environ

    def test_the_data_path_still_travels(self, tmp_path: Path) -> None:
        from lrd.cli.app import _export_environment

        _export_environment(str(tmp_path / "data"))

        assert os.environ["LRD_DATA_PATH"] == str((tmp_path / "data").resolve())


class TestTheDocumentedBootstrap:
    """The Quick Start has to work on a fresh clone.

    It did not. `lrd bbs init` was the first command and it exits 1 with "No
    agent.md found. Run 'lrd create' first" — a clone is the framework, and an
    INSTANCE is the agent: its identity, signing key, memory repo and board.
    Found by cloning into a new directory and following the README literally.
    """

    @staticmethod
    def _quickstart_commands() -> list[list[str]]:
        """Every `lrd ...` call in the Quick Start's shell blocks, as words after `lrd`."""
        import re
        import shlex

        readme = Path(__file__).resolve().parents[2] / "README.md"
        section = re.search(r"(?ims)^## Quick start\n(.*?)(?=^## )", readme.read_text())
        assert section, "the Quick Start section moved or vanished"
        commands = []
        for block in re.findall(r"```bash\n(.*?)```", section.group(1), re.S):
            for line in block.splitlines():
                line = line.split("#", 1)[0].strip()
                for prefix in ("python -m lrd ", "lrd "):
                    if line.startswith(prefix):
                        commands.append(shlex.split(line[len(prefix) :]))
        return commands

    def test_create_comes_before_anything_that_needs_an_agent(self) -> None:
        commands = self._quickstart_commands()
        assert commands, "no lrd commands in the Quick Start"
        assert commands[0][0] == "create", f"first command is lrd {commands[0]!r}, not create"

    def test_every_quickstart_command_is_a_real_command(self) -> None:
        """A README naming a command that does not exist is worse than none."""
        from lrd.cli.app import load_commands
        from lrd.cli.registry import REGISTRY

        load_commands()
        for words in self._quickstart_commands():
            path: tuple[str, ...] = ()
            for word in words:
                names = {child.name for child in REGISTRY.children(path)}
                if word not in names:
                    break
                path = (*path, word)
            assert path, f"README documents `lrd {words[0]}`, which does not exist"
            assert (
                path in REGISTRY.commands
            ), f"README documents `lrd {' '.join(words)}`, but `lrd {' '.join(path)}` is a group"

    def test_bbs_init_alone_on_a_fresh_tree_is_refused(self, temp_dir: Path) -> None:
        """The exact failure the old Quick Start walked into."""
        from lrd.__main__ import main

        assert main(["bbs", "init", "--data-path", str(temp_dir / "data")]) == 1
