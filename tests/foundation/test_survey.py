"""The survey: where a window of runs spent its effort, by arithmetic alone."""

from __future__ import annotations

import json
from pathlib import Path

from lrd.runtime.survey import call_shape, command_shape, render, survey


class TestShapes:
    def test_a_service_tool_is_shaped_by_its_arguments(self) -> None:
        """Written for shells, the shape collapsed every custom-tool call to
        `{:` — 94.5% of all calls in one meaningless row."""
        a = call_shape(
            "get_busy", json.dumps({"task": "meet-1", "person": "Ana", "date": "2027-03-01"})
        )
        b = call_shape(
            "get_busy", json.dumps({"task": "meet-9", "person": "Bo", "date": "2027-03-02"})
        )
        assert a == b == "get_busy(date, person)"

    def test_a_shell_command_still_gets_its_skeleton(self) -> None:
        text = json.dumps({"command": "cd /tmp/x && pytest -q test_lib.py"})
        assert call_shape("bash", text) == command_shape(text)


def _transcript(data: Path, task_id: str, calls: list[tuple[str, dict]], source: str) -> None:
    from lrd.engine.base import TranscriptEvent
    from lrd.runtime.audit import AuditLog, write_transcript_events

    write_transcript_events(
        data,
        task_id,
        [TranscriptEvent(kind="tool_call", tool=t, text=json.dumps(a)) for t, a in calls],
    )
    AuditLog(data).log("task_start", task_id, goal="g", source=source)


class TestTheWindow:
    def test_it_counts_the_work_and_not_the_upkeep(self, tmp_path: Path) -> None:
        data = tmp_path / "data"
        (data / "workspace" / "transcripts").mkdir(parents=True)
        for i in range(4):
            _transcript(
                data,
                f"task-{i}",
                [("get_busy", {"person": "A", "date": "d"})] * 10
                + [("book", {"start": "s", "minutes": 30})],
                source="agent",
            )
        _transcript(
            data, "task-proposal", [("bash", {"command": "ls"})] * 40, source="evolution:auto-1"
        )

        out = survey(data)
        assert out["runs"] == 4
        assert "bash" not in out["by_tool"]
        top = out["repeated_across_runs"][0]
        assert top["shape"] == "get_busy(date, person)" and top["per_run"] == 10.0
        assert "10.0/run" in render(out)

    def test_runs_before_the_harness_changed_are_left_out(self, tmp_path: Path) -> None:
        """A proposer handed "get_busy_day called 0 times" — every one of those
        runs predating the merge that added it — proposed forcing batching the
        live harness was already doing."""
        from lrd.runtime.audit import read_events

        data = tmp_path / "data"
        (data / "workspace" / "transcripts").mkdir(parents=True)
        _transcript(data, "task-old", [("get_busy", {"person": "A", "date": "d"})] * 12, "agent")
        _transcript(data, "task-new", [("get_busy_day", {"date": "d"})] * 3, "agent")
        new_ts = [e["ts"] for e in read_events(data, "task_start") if e["task_id"] == "task-new"][0]

        out = survey(data, since=new_ts)
        assert out["runs"] == 1
        assert out["by_tool"] == {"get_busy_day": 3}
