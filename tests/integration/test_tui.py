"""The TUI, driven headlessly.

Split the way the code is: `lrd.tui.data` is tested as plain functions,
because it imports no textual and reading a board should not need a terminal.
The screens are driven through textual's own pilot, which runs the real app
without one.

Skipped whole when textual is absent — it is an optional extra, and a test
suite that fails without it would make the extra mandatory in practice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lrd.tui.data import (
    STATE_ORDER,
    ago,
    daemon_holds_lock,
    load_board,
    load_steps,
    summarise,
    task_ids_with_transcripts,
)

textual = pytest.importorskip("textual", reason="lrd[tui] not installed")


def make_board(root: Path, tasks: list[dict]) -> Path:
    """Write tasks into the folder layout the board reads."""
    for task in tasks:
        folder = root / ".bbs" / "tasks" / task["state"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{task['task_id']}.json").write_text(json.dumps(task))
    return root


def task(task_id: str, state: str, **extra) -> dict:
    base = {
        "task_id": task_id,
        "state": state,
        "goal": f"goal for {task_id}",
        "submitter_id": "me",
        "source": "agent",
        "created_at": "2026-09-20T00:00:00+00:00",
    }
    base.update(extra)
    return base


class TestBoardData:
    """Reading the board, with no terminal involved."""

    def test_an_absent_instance_is_an_empty_board(self, tmp_path: Path) -> None:
        board = load_board(tmp_path / "nothing")
        assert board.tasks == [] and board.counts == {}

    def test_tasks_are_grouped_and_counted(self, tmp_path: Path) -> None:
        make_board(
            tmp_path,
            [
                task("task-a", "completed"),
                task("task-b", "running"),
                task("task-c", "running"),
                task("task-d", "pending"),
            ],
        )
        board = load_board(tmp_path)
        assert board.counts == {"completed": 1, "running": 2, "pending": 1}
        assert len(board.by_state("running")) == 2

    def test_live_work_sorts_above_finished(self, tmp_path: Path) -> None:
        """What is moving is what is being watched."""
        make_board(
            tmp_path,
            [
                task("task-done", "completed"),
                task("task-run", "running"),
                task("task-wait", "awaiting_peer"),
                task("task-pend", "pending"),
            ],
        )
        order = [t.state for t in load_board(tmp_path).tasks]
        assert order.index("running") < order.index("awaiting_peer") < order.index("pending")
        assert order.index("pending") < order.index("completed")

    def test_newest_first_within_a_state(self, tmp_path: Path) -> None:
        make_board(
            tmp_path,
            [
                task("task-old", "completed", created_at="2026-09-01T00:00:00+00:00"),
                task("task-new", "completed", created_at="2026-09-20T00:00:00+00:00"),
            ],
        )
        assert [t.task_id for t in load_board(tmp_path).tasks] == ["task-new", "task-old"]

    def test_a_half_written_record_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        """The daemon writes these while the board reads them."""
        make_board(tmp_path, [task("task-ok", "pending")])
        broken = tmp_path / ".bbs" / "tasks" / "pending" / "task-torn.json"
        broken.write_text('{"task_id": "task-torn", "sta')

        board = load_board(tmp_path)
        assert [t.task_id for t in board.tasks] == ["task-ok"]

    def test_in_flight_excludes_parked_work(self, tmp_path: Path) -> None:
        """A parked task holds no slot — that is why the state exists."""
        make_board(
            tmp_path,
            [
                task("task-run", "running"),
                task("task-wait", "awaiting_peer"),
            ],
        )
        assert load_board(tmp_path).in_flight == 1

    def test_delegation_is_visible(self, tmp_path: Path) -> None:
        make_board(
            tmp_path,
            [
                task("task-plain", "completed"),
                task("task-peer", "completed", peer_result="a peer answered"),
                task("task-park", "awaiting_peer"),
            ],
        )
        by_id = {t.task_id: t for t in load_board(tmp_path).tasks}
        assert not by_id["task-plain"].delegated
        assert by_id["task-peer"].delegated
        assert by_id["task-park"].delegated

    def test_a_closed_row_carries_what_came_of_it(self, tmp_path: Path) -> None:
        # The goal is the one thing the reader already knew — they wrote it.
        make_board(tmp_path, [task("task-a", "completed", headline="Pool raised to 400")])
        assert load_board(tmp_path).tasks[0].headline == "Pool raised to 400"

    def test_a_row_written_before_the_field_existed_still_loads(self, tmp_path: Path) -> None:
        make_board(tmp_path, [task("task-old", "completed")])
        assert load_board(tmp_path).tasks[0].headline == ""

    def test_every_state_the_queue_uses_has_a_sort_position(self) -> None:
        """A state missing from STATE_ORDER sorts last and reads as a bug."""
        from lrd.federation.queue import TaskState

        assert {s.value for s in TaskState} <= set(STATE_ORDER)


class TestDaemonLock:
    """The lock FILE outlives the process; the lock itself does not."""

    def test_no_lock_file_is_not_running(self, tmp_path: Path) -> None:
        assert not daemon_holds_lock(tmp_path)

    def test_a_stale_lock_is_not_running(self, tmp_path: Path) -> None:
        """A daemon that exited leaves the file behind, pid and all."""
        lock = tmp_path / "workspace" / "daemon.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("4242\n")
        assert not daemon_holds_lock(tmp_path)

    def test_a_held_lock_is_running(self, tmp_path: Path) -> None:
        import fcntl

        lock = tmp_path / "workspace" / "daemon.lock"
        lock.parent.mkdir(parents=True)
        handle = lock.open("w")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert daemon_holds_lock(tmp_path)
        finally:
            handle.close()

    def test_reading_the_lock_does_not_truncate_it(self, tmp_path: Path) -> None:
        """A viewer must not corrupt the pid of a daemon that IS running."""
        lock = tmp_path / "workspace" / "daemon.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("4242\n")
        daemon_holds_lock(tmp_path)
        assert lock.read_text() == "4242\n"


class TestSteps:
    """Turning a transcript into something navigable."""

    def test_no_transcript_is_no_steps(self, tmp_path: Path) -> None:
        assert load_steps(tmp_path, "task-absent") == []

    def test_steps_are_numbered_from_one(self, tmp_path: Path) -> None:
        self._write(
            tmp_path,
            "task-x",
            [
                {"kind": "message", "text": "hello"},
                {"kind": "tool_call", "tool": "bash", "text": '{"command": "ls"}'},
            ],
        )
        steps = load_steps(tmp_path, "task-x")
        assert [s.index for s in steps] == [1, 2]
        assert steps[1].tool == "bash"

    def test_a_json_tool_call_is_pretty_printed(self, tmp_path: Path) -> None:
        """The single most useful thing the browser does."""
        self._write(
            tmp_path,
            "task-x",
            [
                {"kind": "tool_call", "tool": "edit", "text": '{"path":"a.py","content":"x = 1"}'},
            ],
        )
        detail = load_steps(tmp_path, "task-x")[0].detail
        assert "\n" in detail, "a one-line JSON blob was left as a wall"
        assert '"path": "a.py"' in detail

    def test_plain_text_is_left_alone(self, tmp_path: Path) -> None:
        self._write(tmp_path, "task-x", [{"kind": "message", "text": "just words"}])
        assert load_steps(tmp_path, "task-x")[0].detail == "just words"

    def test_the_label_is_one_line(self, tmp_path: Path) -> None:
        self._write(
            tmp_path,
            "task-x",
            [
                {"kind": "message", "text": "a\nb\nc" + "x" * 200},
            ],
        )
        label = load_steps(tmp_path, "task-x")[0].label
        assert "\n" not in label and len(label) <= 89

    def test_transcripts_are_listed_newest_first(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace" / "transcripts"
        root.mkdir(parents=True)
        for name in ("task-20260101-a", "task-20260920-b"):
            (root / f"{name}.jsonl").write_text("")
        assert task_ids_with_transcripts(tmp_path) == ["task-20260920-b", "task-20260101-a"]

    @staticmethod
    def _write(root: Path, task_id: str, events: list[dict]) -> None:
        folder = root / "workspace" / "transcripts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{task_id}.jsonl").write_text("\n".join(json.dumps(e) for e in events))


class TestHelpers:
    def test_ago_picks_the_largest_unit_that_fits(self) -> None:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        assert ago((now - timedelta(seconds=30)).isoformat()).endswith("s")
        assert ago((now - timedelta(minutes=5)).isoformat()) == "5m"
        assert ago((now - timedelta(hours=3)).isoformat()) == "3h"
        assert ago((now - timedelta(days=2)).isoformat()) == "2d"

    def test_ago_survives_nonsense(self) -> None:
        assert ago("") == "" and ago("not a date") == ""

    def test_summarise_collapses_and_clips(self) -> None:
        assert summarise("a\n\n  b   c") == "a b c"
        assert len(summarise("x" * 500, width=20)) == 20


@pytest.mark.asyncio
class TestScreens:
    """The real app, driven by textual's pilot — no terminal."""

    @staticmethod
    def _app(root: Path):
        from lrd.tui.app import LrdApp

        return LrdApp(root, interval=3600.0)

    async def test_the_board_lists_every_task(self, tmp_path: Path) -> None:
        make_board(tmp_path, [task(f"task-{i}", "completed") for i in range(7)])
        async with self._app(tmp_path).run_test() as pilot:
            await pilot.pause()
            assert pilot.app.screen.query_one("#board").row_count == 7

    async def test_the_filter_cycles_and_returns(self, tmp_path: Path) -> None:
        make_board(
            tmp_path,
            [
                task("task-run", "running"),
                task("task-done", "completed"),
                task("task-bad", "failed"),
            ],
        )
        async with self._app(tmp_path).run_test() as pilot:
            await pilot.pause()
            table = pilot.app.screen.query_one("#board")
            assert table.row_count == 3
            await pilot.press("f")  # live
            await pilot.pause()
            assert table.row_count == 1
            await pilot.press("f")  # failed
            await pilot.pause()
            assert table.row_count == 1
            await pilot.press("f")  # all
            await pilot.pause()
            assert table.row_count == 3

    async def test_enter_opens_the_transcript_and_escape_returns(self, tmp_path: Path) -> None:
        make_board(tmp_path, [task("task-x", "completed")])
        TestSteps._write(
            tmp_path,
            "task-x",
            [
                {"kind": "message", "text": "hello"},
                {"kind": "tool_call", "tool": "bash", "text": '{"command": "ls"}'},
            ],
        )
        async with self._app(tmp_path).run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert type(pilot.app.screen).__name__ == "TranscriptScreen"
            await pilot.press("escape")
            await pilot.pause()
            assert type(pilot.app.screen).__name__ == "BoardScreen"

    async def test_tools_only_filters_the_step_list(self, tmp_path: Path) -> None:
        from lrd.tui.app import TranscriptScreen

        TestSteps._write(
            tmp_path,
            "task-x",
            [
                {"kind": "message", "text": "thinking out loud"},
                {"kind": "tool_call", "tool": "bash", "text": "{}"},
                {"kind": "tool_call", "tool": "read", "text": "{}"},
            ],
        )
        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-x"))
            await pilot.pause()
            listing = pilot.app.screen.query_one("ListView")
            assert len(listing.children) == 3
            await pilot.press("t")
            await pilot.pause()
            assert len(listing.children) == 2

    async def test_a_task_with_no_transcript_says_so(self, tmp_path: Path) -> None:
        from lrd.tui.app import TranscriptScreen

        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-absent"))
            await pilot.pause()
            body = pilot.app.screen.query_one("TextArea")
            assert "No transcript" in body.text

    async def test_opening_straight_into_a_transcript(self, tmp_path: Path) -> None:
        """`lrd tui <task-id>` — board underneath, so escape still works."""
        from lrd.tui.app import LrdApp

        make_board(tmp_path, [task("task-x", "completed")])
        TestSteps._write(tmp_path, "task-x", [{"kind": "message", "text": "hi"}])
        async with LrdApp(tmp_path, interval=3600.0, task_id="task-x").run_test() as pilot:
            await pilot.pause()
            assert type(pilot.app.screen).__name__ == "TranscriptScreen"
            await pilot.press("escape")
            await pilot.pause()
            assert type(pilot.app.screen).__name__ == "BoardScreen"


class TestTheCommandDegradesWithoutTextual:
    """An instance without the extra loses one command, not the CLI."""

    def test_the_command_is_registered(self) -> None:
        from lrd.cli.app import load_commands
        from lrd.cli.registry import REGISTRY

        load_commands()
        assert ("tui",) in REGISTRY.commands

    def test_a_missing_instance_is_reported_not_raised(self, tmp_path, capsys) -> None:
        import argparse

        from lrd.cli.commands.tui import cmd_tui

        code = cmd_tui(
            argparse.Namespace(data_path=str(tmp_path / "nowhere"), task_id=None, interval=2.0)
        )
        assert code == 1
        assert "No instance" in capsys.readouterr().err

    def test_textual_is_only_imported_by_the_tui_package(self) -> None:
        """So the rest of the CLI works without the extra installed."""
        import ast

        offenders = []
        for path in Path("lrd").rglob("*.py"):
            if path.parts[1] == "tui":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                if any(n.split(".")[0] == "textual" for n in names):
                    offenders.append(str(path))
        assert offenders == [], f"textual imported outside lrd/tui: {offenders}"


@pytest.mark.asyncio
class TestContentIsRenderedNotParsed:
    """Text somebody else wrote must never be read as markup.

    Found by opening a real transcript: one tool result began `[== DIFF ===`
    and took the whole screen down with a MarkupError. `rich.markup.escape`
    is not sufficient either — `[{"type": ...` survives it and textual's
    stricter parser still rejects it — so these cells are `rich.text.Text`,
    which is rendered rather than parsed.
    """

    HOSTILE = [
        "[== DIFF ===\ndiff --git a/data/policies/policy.py",
        '{"content": [{"type": "text", "text": "x"}]}',
        "[unclosed",
        "[/]",
        "[bold]not actually bold[/bold]",
        "[#000000 on #ffffff]",
    ]

    @staticmethod
    def _app(root: Path):
        from lrd.tui.app import LrdApp

        return LrdApp(root, interval=3600.0)

    @pytest.mark.parametrize("hostile", HOSTILE)
    async def test_a_goal_full_of_brackets_does_not_crash_the_board(
        self, tmp_path: Path, hostile: str
    ) -> None:
        make_board(tmp_path, [task("task-x", "running", goal=hostile)])
        async with self._app(tmp_path).run_test() as pilot:
            await pilot.pause()
            assert pilot.app.screen.query_one("#board").row_count == 1

    @pytest.mark.parametrize("hostile", HOSTILE)
    async def test_a_step_full_of_brackets_does_not_crash_the_browser(
        self, tmp_path: Path, hostile: str
    ) -> None:
        from lrd.tui.app import TranscriptScreen

        TestSteps._write(
            tmp_path,
            "task-x",
            [
                {"kind": "tool_result", "tool": "read", "text": hostile},
            ],
        )
        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-x"))
            await pilot.pause()
            assert len(pilot.app.screen.query_one("ListView").children) == 1

    async def test_a_task_id_with_markup_does_not_crash_the_header(self, tmp_path: Path) -> None:
        from lrd.tui.app import TranscriptScreen

        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-[bold]-x"))
            await pilot.pause()
            assert type(pilot.app.screen).__name__ == "TranscriptScreen"

    async def test_an_executor_name_with_markup_is_safe(self, tmp_path: Path) -> None:
        make_board(tmp_path, [task("task-x", "running", executor="[fast]")])
        async with self._app(tmp_path).run_test() as pilot:
            await pilot.pause()
            assert pilot.app.screen.query_one("#board").row_count == 1


class TestMarkdownRendering:
    """Prose is rendered; machine output is fenced.

    A transcript is two different things wearing one shape. `message`,
    `thinking` and `result` are prose the model wrote — already markdown,
    headings and lists and all — and flattening it throws that away. Tool
    calls and results are JSON and diffs, which a markdown parser mangles:
    `*` becomes emphasis and `#` a heading.
    """

    def test_prose_passes_through(self) -> None:
        from lrd.tui.data import Step

        step = Step(1, "message", "assistant", "", "# Plan\n\n- one\n- two")
        assert step.is_prose
        assert "# Plan" in step.markdown
        assert "```" not in step.markdown

    @pytest.mark.parametrize("kind", ["message", "thinking", "result"])
    def test_every_prose_kind_is_prose(self, kind: str) -> None:
        from lrd.tui.data import Step

        assert Step(1, kind, "assistant", "", "text").is_prose

    @pytest.mark.parametrize("kind", ["tool_call", "tool_result", "error"])
    def test_machine_output_is_fenced(self, kind: str) -> None:
        from lrd.tui.data import Step

        step = Step(1, kind, "tool", "bash", '{"command": "ls"}')
        assert not step.is_prose
        assert "```json" in step.markdown

    def test_a_diff_is_fenced_as_a_diff(self) -> None:
        from lrd.tui.data import Step

        step = Step(1, "tool_result", "tool", "bash", "diff --git a/x b/x\n-old\n+new")
        assert step.language == "diff"
        assert "```diff" in step.markdown

    def test_the_fence_outgrows_backticks_in_the_body(self) -> None:
        """A body containing ``` would otherwise close the block early.

        The rest of the output then spills into the document as markdown —
        which is how a diff full of backticks becomes headings and emphasis.
        """
        from lrd.tui.data import Step, fence

        assert fence("plain") == "```\nplain\n```"
        assert fence("has ``` inside").startswith("````")
        assert fence("has ````` inside").startswith("``````")

        step = Step(1, "tool_result", "tool", "bash", "text with ``` inside")
        opener = step.markdown.split("\n")[2]
        assert opener.startswith("````"), "the fence did not outgrow the content"

    def test_the_heading_names_the_step(self) -> None:
        from lrd.tui.data import Step

        markdown = Step(1, "tool_call", "assistant", "edit", "{}").markdown
        assert "**tool_call**" in markdown and "`edit`" in markdown

    def test_prose_containing_json_is_still_prose(self) -> None:
        """A model explaining a payload should not be shown as code."""
        from lrd.tui.data import Step

        step = Step(1, "message", "assistant", "", 'I will send {"a": 1} next.')
        assert step.is_prose and "```" not in step.markdown


@pytest.mark.asyncio
class TestKeysDoWhatTheyPromise:
    """The footer advertises these; each was reported or is easy to break."""

    @staticmethod
    def _app(root: Path):
        from lrd.tui.app import LrdApp

        return LrdApp(root, interval=3600.0)

    async def test_q_quits_the_board(self, tmp_path: Path) -> None:
        """Reported: `q` did nothing.

        The binding fired, but a bare action name resolves against the SCREEN
        and `Screen` has no `action_quit`. It needs the `app.` namespace.
        """
        make_board(tmp_path, [task("task-x", "running")])
        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    async def test_q_quits_the_transcript(self, tmp_path: Path) -> None:
        from lrd.tui.app import TranscriptScreen

        TestSteps._write(tmp_path, "task-x", [{"kind": "message", "text": "hi"}])
        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-x"))
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    async def test_every_advertised_binding_resolves(self, tmp_path: Path) -> None:
        """A binding whose action does not exist fires and does nothing.

        That is exactly how `q` was broken, and nothing complained — so this
        checks every key both screens advertise, not just the one reported.
        """
        from lrd.tui.app import BoardScreen, TranscriptScreen

        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            for screen_type in (BoardScreen, TranscriptScreen):
                for binding in screen_type.BINDINGS:
                    action = binding.action
                    if "." in action:
                        namespace, _, name = action.partition(".")
                        target = pilot.app if namespace == "app" else pilot.app.screen
                    else:
                        target, name = screen_type, action
                    assert hasattr(target, f"action_{name}"), (
                        f"{screen_type.__name__} binds {binding.key!r} to "
                        f"{action!r}, which resolves to nothing"
                    )

    async def test_m_toggles_between_rendered_and_raw(self, tmp_path: Path) -> None:
        from lrd.tui.app import TranscriptScreen

        TestSteps._write(
            tmp_path,
            "task-x",
            [
                {"kind": "tool_call", "tool": "edit", "text": '{"path": "a.py"}'},
            ],
        )
        app = self._app(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.push_screen(TranscriptScreen(tmp_path, "task-x"))
            await pilot.pause()
            switcher = pilot.app.screen.query_one("#detail")
            assert switcher.current == "rendered"
            await pilot.press("m")
            await pilot.pause()
            assert switcher.current == "raw"
            assert '"path": "a.py"' in pilot.app.screen.query_one("#raw").text
            await pilot.press("m")
            await pilot.pause()
            assert switcher.current == "rendered"
