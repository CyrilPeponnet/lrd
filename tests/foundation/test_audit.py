"""Audit trail: run log and normalized transcripts."""

from argparse import Namespace
from pathlib import Path

from lrd.engine.base import TranscriptEvent
from lrd.runtime.audit import (
    AuditLog,
    read_task_events,
    read_transcript_events,
    write_transcript_events,
)


class TestAuditLog:
    def test_log_and_read_by_task(self, temp_dir: Path) -> None:
        log = AuditLog(temp_dir)
        log.log("task_start", "task-1", goal="g")
        log.log("gate_failed", "task-1-r1", attempt=1)  # retry ids share the prefix
        log.log("task_start", "task-2", goal="other")
        log.log("outcome", "task-1", outcome="success")

        events = read_task_events(temp_dir, "task-1")
        assert [e["event"] for e in events] == ["task_start", "gate_failed", "outcome"]
        assert events[0]["goal"] == "g"
        assert all("ts" in e for e in events)

    def test_missing_log_is_empty(self, temp_dir: Path) -> None:
        assert read_task_events(temp_dir, "task-x") == []


class TestTranscriptEvents:
    def test_roundtrip(self, temp_dir: Path) -> None:
        events = [
            TranscriptEvent("tool_call", "assistant", '{"cmd": "ls"}', tool="Bash"),
            TranscriptEvent("result", "assistant", "done", meta={"cost_usd": 0.1}),
        ]
        path = write_transcript_events(temp_dir, "task-9", events)
        assert path.exists()
        assert read_transcript_events(temp_dir, "task-9") == events

    def test_missing_transcript_is_empty(self, temp_dir: Path) -> None:
        assert read_transcript_events(temp_dir, "nope") == []


class TestTasksShowCommand:
    """`lrd bbs tasks show` stitches record, result, run log and transcript."""

    def _completed_task(self, data_path: Path) -> str:
        from lrd.federation.bbs import BBS

        bbs = BBS(data_path, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="do it", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        bbs.complete_task(task.task_id, outcome="success", summary="all good", output="raw")
        AuditLog(data_path).log("task_start", task.task_id, goal="do it")
        AuditLog(data_path).log("outcome", task.task_id, outcome="success")
        write_transcript_events(
            data_path, task.task_id, [TranscriptEvent("result", "assistant", "all good")]
        )
        return task.task_id

    def test_show_renders_everything(self, lrd_workspace: Path, capsys) -> None:
        from lrd.cli.commands.bbs import cmd_bbs_tasks_show

        data_path = lrd_workspace / "data"
        task_id = self._completed_task(data_path)

        rc = cmd_bbs_tasks_show(
            Namespace(data_path=str(data_path), task_id=task_id, transcript=True, full=True)
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert task_id in out
        assert "all good" in out
        assert "Timeline" in out
        assert "Transcript" in out

    def test_show_unknown_task(self, lrd_workspace: Path) -> None:
        from lrd.cli.commands.bbs import cmd_bbs_tasks_show

        rc = cmd_bbs_tasks_show(
            Namespace(
                data_path=str(lrd_workspace / "data"),
                task_id="task-nope",
                transcript=False,
                full=False,
            )
        )
        assert rc == 1

    def test_show_reports_delegation_state(self, lrd_workspace: Path, capsys) -> None:
        """A parked task says it is waiting on a peer; a resumed one shows the answer."""
        from lrd.cli.commands.bbs import cmd_bbs_tasks_show
        from lrd.federation.bbs import BBS

        data_path = lrd_workspace / "data"
        bbs = BBS(data_path, "agent", "SHA256:abc")
        task = bbs.publish_task(
            goal="do it", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        ).value
        assert task is not None
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        AuditLog(data_path).log(
            "delegated", task.task_id, to="b-01", needs=["cmd:gh"], missing=["cmd:gh"]
        )
        assert bbs.park_for_peer(task.task_id).success

        rc = cmd_bbs_tasks_show(
            Namespace(
                data_path=str(data_path),
                task_id=task.task_id,
                transcript=False,
                full=False,
                config=None,
            )
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "waiting on a peer" in out
        assert "b-01" in out  # the run log's delegated event named the peer

        # The peer's answer brings the task back, carrying the answer with it.
        bbs.record_peer_answer(task.task_id, task.task_id, "b-01", "answered", "the answer from b-01")
        assert bbs.settle(task.task_id, {task.task_id: "delegate"}).success
        rc = cmd_bbs_tasks_show(
            Namespace(
                data_path=str(data_path),
                task_id=task.task_id,
                transcript=False,
                full=True,
                config=None,
            )
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Peer answer" in out
        assert "the answer from b-01" in out
        assert "b-01" in out


class TestUsageStats:
    def test_stats_aggregates_per_executor(self, temp_dir: Path, capsys) -> None:
        from lrd.cli.commands.bbs import cmd_bbs_tasks_stats

        log = AuditLog(temp_dir)
        log.log(
            "outcome",
            "t1",
            outcome="success",
            executor="Pi(haiku)",
            usage={"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.01, "tool_calls": 3},
        )
        log.log(
            "outcome",
            "t2",
            outcome="failure",
            executor="Pi(haiku)",
            usage={"input_tokens": 50, "output_tokens": 5, "cost_usd": 0.005, "tool_calls": 1},
        )
        log.log(
            "outcome",
            "t3",
            outcome="success",
            executor="ClaudeCode(sonnet)",
            usage={"input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.5, "tool_calls": 12},
        )

        rc = cmd_bbs_tasks_stats(Namespace(data_path=str(temp_dir)))
        out = capsys.readouterr().out
        flat = "".join(out.split())  # table cells fold at narrow widths
        assert rc == 0
        assert "Pi(haiku)" in flat  # short enough to stay on one line
        assert "150" in flat  # pi tokens in, summed across its two tasks
        assert "1,150" in flat and "$0.515" in flat and "67%" in flat  # total row
        assert "total" in flat


class TestCostHonesty:
    """Cost is executor-reported — never invented, never assumed."""

    def test_compact_usage_distinguishes_zero_from_unreported(self) -> None:
        from lrd.cli._format import _compact_usage

        assert "cost n/a" in _compact_usage({"input_tokens": 10, "output_tokens": 5})
        assert "$0" in _compact_usage({"cost_usd": 0})  # local model: reported, but zero
        assert "$0.0479" in _compact_usage({"cost_usd": 0.0479})
        assert _compact_usage({}) == "[dim]—[/dim]"

    def test_money_keeps_two_decimals_and_extends_only_when_needed(self) -> None:
        from lrd.cli._format import _money

        assert _money(0) == "$0.00"
        assert _money(0.5) == "$0.50"
        assert _money(12.4) == "$12.40"
        assert _money(0.515) == "$0.515"
        assert _money(0.0049) == "$0.0049"
        assert _money(0.000001) == "<$0.0001"  # real spend never prints as free

    def test_stats_flags_partly_priced_and_unpriced_executors(self, temp_dir: Path, capsys) -> None:
        from lrd.cli.commands.bbs import cmd_bbs_tasks_stats

        log = AuditLog(temp_dir)
        # A local executor that reports no cost at all
        log.log(
            "outcome",
            "t1",
            outcome="success",
            executor="local(llama)",
            usage={"input_tokens": 100, "output_tokens": 20},
        )
        # A hosted one where only one of two runs priced itself
        log.log(
            "outcome",
            "t2",
            outcome="success",
            executor="hosted(x)",
            usage={"input_tokens": 50, "output_tokens": 5, "cost_usd": 0.02},
        )
        log.log(
            "outcome",
            "t3",
            outcome="success",
            executor="hosted(x)",
            usage={"input_tokens": 50, "output_tokens": 5},
        )

        assert cmd_bbs_tasks_stats(Namespace(data_path=str(temp_dir))) == 0
        flat = "".join(capsys.readouterr().out.split())
        assert "n/a" in flat  # the local executor's cost is not shown as $0.00
        # Partial pricing is disclosed (cells wrap, so the parts are separate)
        assert "$0.02" in flat and "(1/2)" in flat
        assert "(1/3)" in flat  # and the total says so too
        assert "$0.00" not in flat  # unpriced runs never masquerade as free

    def test_stats_counts_every_tournament_run_not_just_the_winner(
        self, temp_dir: Path, capsys
    ) -> None:
        """A race spends on all candidates; the totals must say so."""
        from lrd.cli.commands.bbs import cmd_bbs_tasks_stats

        log = AuditLog(temp_dir)
        log.log(
            "tournament",
            "t1",
            winner="deep",
            candidates=[
                {
                    "profile": "deep",
                    "executor": "ClaudeCode(sonnet)",
                    "outcome": "success",
                    "usage": {"output_tokens": 2000, "cost_usd": 0.05},
                },
                {
                    "profile": "fast",
                    "executor": "Pi(haiku)",
                    "outcome": "success",
                    "usage": {"output_tokens": 200, "cost_usd": 0.005},
                },
            ],
            total_cost_usd=0.055,
        )
        # The winner also logs a normal outcome event — it must not double-count
        log.log(
            "outcome",
            "t1",
            outcome="success",
            executor="ClaudeCode(sonnet)",
            usage={"output_tokens": 2000, "cost_usd": 0.05},
        )

        assert cmd_bbs_tasks_stats(Namespace(data_path=str(temp_dir))) == 0
        flat = "".join(capsys.readouterr().out.split())
        assert "Pi(haiku)" in flat  # the loser's spend is visible
        assert "$0.055" in flat  # total is both candidates, counted once each

    def test_small_costs_are_not_rounded_to_zero(self, temp_dir: Path, capsys) -> None:
        from lrd.cli.commands.bbs import cmd_bbs_tasks_stats

        AuditLog(temp_dir).log(
            "outcome",
            "t1",
            outcome="success",
            executor="Pi(haiku)",
            usage={"output_tokens": 222, "cost_usd": 0.0049},
        )
        assert cmd_bbs_tasks_stats(Namespace(data_path=str(temp_dir))) == 0
        flat = "".join(capsys.readouterr().out.split())
        assert "$0.0049" in flat and "$0.00 " not in flat

    def test_task_list_bills_a_race_for_every_candidate(self, lrd_workspace: Path, capsys) -> None:
        """The winner's own usage understates what the task actually spent."""
        from lrd.cli.commands.bbs import cmd_bbs_tasks_list

        data_path = lrd_workspace / "data"
        (data_path / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")
        task_id = TestTasksShowCommand()._completed_task(data_path)
        AuditLog(data_path).log(
            "tournament",
            task_id,
            winner="fast",
            candidates=[
                {
                    "profile": "fast",
                    "executor": "Pi(haiku)",
                    "outcome": "success",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.005},
                },
                {
                    "profile": "deep",
                    "executor": "ClaudeCode(haiku)",
                    "outcome": "success",
                    "usage": {"input_tokens": 50, "output_tokens": 300, "cost_usd": 0.048},
                },
            ],
        )

        assert cmd_bbs_tasks_list(Namespace(data_path=str(data_path), state=None, json=False)) == 0
        flat = "".join(capsys.readouterr().out.split())
        assert "won2-way" in flat  # the race is visible, not just its winner
        assert "$0.053" in flat  # both candidates' spend, not the winner's $0.005

    def test_summed_usage_hides_cost_when_a_run_did_not_price_itself(self) -> None:
        from lrd.cli._format import _sum_usage

        mixed = _sum_usage([{"output_tokens": 5, "cost_usd": 0.01}, {"output_tokens": 7}])
        assert mixed["output_tokens"] == 12
        assert "cost_usd" not in mixed  # a partial total would read as the whole
