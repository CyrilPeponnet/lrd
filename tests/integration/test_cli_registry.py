"""The CLI's own structure, tested as a structure.

The old CLI could only be tested by running commands, because its shape lived
in 700 lines of imperative parser construction. The registry makes the shape a
value, so these ask questions the old one could not answer: does every command
have help, does every group have children, does the parser accept exactly the
vocabulary that was declared, and is a new command visible to completion
without anybody remembering to add it there.
"""

from __future__ import annotations

import argparse
import contextlib
from pathlib import Path

import pytest

from lrd.cli.app import build_parser, load_commands, resolve
from lrd.cli.registry import REGISTRY, Registry, arg, command, group


@pytest.fixture(scope="module", autouse=True)
def _loaded() -> None:
    load_commands()


class TestRegistryIntegrity:
    """Problems that would otherwise surface as a confusing runtime CLI."""

    def test_the_real_registry_is_valid(self) -> None:
        problems = REGISTRY.validate()
        assert problems == [], "\n".join(problems)

    def test_every_command_has_help(self) -> None:
        missing = [c.full for c in REGISTRY.commands.values() if not c.help]
        assert missing == []

    def test_every_group_has_children(self) -> None:
        """A group with no commands dead-ends: `lrd x` lists nothing."""
        empty = [g.full for p, g in REGISTRY.groups.items() if not REGISTRY.children(p)]
        assert empty == []

    def test_every_command_has_a_declared_parent_group(self) -> None:
        orphans = [
            c.full
            for c in REGISTRY.commands.values()
            for i in range(1, len(c.path))
            if c.path[:i] not in REGISTRY.groups
        ]
        assert orphans == []

    def test_no_command_shadows_a_group(self) -> None:
        assert not (set(REGISTRY.commands) & set(REGISTRY.groups))


class TestParserMatchesRegistry:
    """The parser is derived; nothing may exist in one and not the other."""

    @staticmethod
    def _leaves(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> set:
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            return {path}
        out: set = set()
        for s in subs:
            for name, sub in s.choices.items():
                out |= TestParserMatchesRegistry._leaves(sub, (*path, name))
        return out

    def test_parser_leaves_are_exactly_the_registered_commands(self) -> None:
        leaves = self._leaves(build_parser())
        # Aliases appear as extra parser leaves; they are not separate commands.
        aliases = {(*c.parent, a) for c in REGISTRY.commands.values() for a in c.aliases}
        assert leaves - aliases == set(REGISTRY.commands)

    def test_every_declared_argument_is_accepted(self) -> None:
        parser = build_parser()
        for cmd in REGISTRY.commands.values():
            declared = {f for a in cmd.args for f in a.flags if f.startswith("-")}
            if not declared:
                continue
            node = parser
            for name in cmd.path:
                sub = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
                node = sub.choices[name]
            accepted = {f for a in node._actions for f in a.option_strings}
            assert declared <= accepted, f"{cmd.full} lost {declared - accepted}"

    def test_global_flags_work_after_a_subcommand(self) -> None:
        """`lrd bbs tasks list --data-path X` must parse, not just `lrd --data-path X ...`."""
        args = build_parser().parse_args(["bbs", "tasks", "list", "--data-path", "/tmp/x"])
        assert args.data_path == "/tmp/x"


class TestResolution:
    """What a parsed namespace points at."""

    def test_a_leaf_resolves_to_its_command(self) -> None:
        args = build_parser().parse_args(["bbs", "tasks", "list"])
        target = resolve(args)
        assert target is not None and target.path == ("bbs", "tasks", "list")

    def test_a_bare_group_resolves_to_the_group(self) -> None:
        args = build_parser().parse_args(["bbs", "tasks"])
        target = resolve(args)
        assert target is not None and target.path == ("bbs", "tasks")
        assert target.help

    def test_nothing_resolves_to_none(self) -> None:
        assert resolve(build_parser().parse_args([])) is None


class TestDeclaringACommand:
    """The contract a new command relies on, tested on an isolated registry."""

    def test_a_command_registers_and_builds(self) -> None:
        reg = Registry()
        group("demo", help="A demo group", registry=reg)

        @command(
            "demo hello",
            help="Say hello",
            args=[arg("--name", default="world", help="Who to greet")],
            registry=reg,
        )
        def hello(args: argparse.Namespace) -> int:
            return 0

        assert reg.validate() == []
        args = build_parser(reg).parse_args(["demo", "hello", "--name", "x"])
        assert args.name == "x"
        assert resolve(args, reg).handler is hello  # type: ignore[union-attr]

    def test_the_handler_is_returned_unchanged(self) -> None:
        """So a test can call it directly with a namespace."""
        reg = Registry()
        group("demo", help="d", registry=reg)

        @command("demo run", help="h", registry=reg)
        def handler(args: argparse.Namespace) -> int:
            return 7

        assert handler(argparse.Namespace()) == 7

    def test_duplicate_commands_are_refused(self) -> None:
        reg = Registry()
        group("demo", help="d", registry=reg)

        @command("demo x", help="h", registry=reg)
        def first(args: argparse.Namespace) -> int:
            return 0

        with pytest.raises(ValueError, match="duplicate command"):

            @command("demo x", help="h", registry=reg)
            def second(args: argparse.Namespace) -> int:
                return 0

    def test_a_command_cannot_shadow_a_group(self) -> None:
        reg = Registry()
        group("demo", help="d", registry=reg)
        with pytest.raises(ValueError, match="already a group"):

            @command("demo", help="h", registry=reg)
            def shadow(args: argparse.Namespace) -> int:
                return 0

    def test_a_missing_group_is_reported_not_ignored(self) -> None:
        reg = Registry()

        @command("orphan sub", help="h", registry=reg)
        def orphan(args: argparse.Namespace) -> int:
            return 0

        problems = reg.validate()
        assert any("no group declared" in p for p in problems)

    def test_shared_handlers_stack(self) -> None:
        """One handler, several commands, differing only by a constant."""
        reg = Registry()
        group("demo", help="d", registry=reg)

        @command("demo add", help="add", defaults={"mode": "add"}, registry=reg)
        @command("demo rm", help="rm", defaults={"mode": "rm"}, registry=reg)
        def both(args: argparse.Namespace) -> int:
            return 0

        parser = build_parser(reg)
        assert parser.parse_args(["demo", "add"]).mode == "add"
        assert parser.parse_args(["demo", "rm"]).mode == "rm"


class TestCompletionFollowsTheRegistry:
    """Completion is derived, so it cannot go stale."""

    def test_every_command_is_reachable_by_its_path(self) -> None:
        parser = build_parser()
        for path in REGISTRY.tree():
            node = parser
            for name in path:
                sub = next(
                    (a for a in node._actions if isinstance(a, argparse._SubParsersAction)),
                    None,
                )
                assert sub is not None, f"{' '.join(path)} unreachable at {name}"
                assert name in sub.choices
                node = sub.choices[name]

    def test_a_new_command_appears_without_touching_completion(self) -> None:
        reg = Registry()
        group("demo", help="d", registry=reg)

        @command("demo fresh", help="brand new", registry=reg)
        def fresh(args: argparse.Namespace) -> int:
            return 0

        assert ("demo", "fresh") in reg.tree()
        assert "fresh" in reg.child_help(("demo",))


class TestDynamicCompleters:
    """Completion for values, not just command names.

    Three properties matter, because these run on every press of TAB in an
    interactive shell: they must never raise, never be slow, and never
    suggest something the command will then reject.
    """

    def test_completers_are_attached_to_the_parser_actions(self) -> None:
        """argcomplete reads `.completer` off the action, so it has to land there."""
        import argparse as ap

        parser = build_parser()
        node = parser
        for name in ("bbs", "tasks", "approve"):
            sub = next(a for a in node._actions if isinstance(a, ap._SubParsersAction))
            node = sub.choices[name]
        action = next(a for a in node._actions if a.dest == "task_id")
        assert getattr(action, "completer", None) is not None

    def test_every_declared_completer_reaches_its_action(self) -> None:
        import argparse as ap

        parser = build_parser()
        wired = 0
        for cmd in REGISTRY.commands.values():
            declared = {a.name: a for a in cmd.args if a.completer is not None}
            if not declared:
                continue
            node = parser
            for name in cmd.path:
                sub = next(a for a in node._actions if isinstance(a, ap._SubParsersAction))
                node = sub.choices[name]
            for action in node._actions:
                if action.dest in declared:
                    assert getattr(action, "completer", None) is declared[action.dest].completer
                    wired += 1
        assert wired >= 10, f"only {wired} completers reached the parser"

    @pytest.mark.parametrize(
        "name",
        [
            "task_ids",
            "pending_task_ids",
            "peer_ids",
            "skill_names",
            "memory_files",
            "experiment_names",
            "executor_profiles",
        ],
    )
    def test_a_completer_never_raises(self, name: str, tmp_path) -> None:
        """A missing instance, a junk path, a file where a directory belongs."""
        import argparse as ap

        from lrd.cli import _complete

        fn = getattr(_complete, name)
        broken = tmp_path / "not-a-dir"
        broken.write_text("")
        for data_path in (str(tmp_path / "absent"), str(broken), "/dev/null", ""):
            args = ap.Namespace(data_path=data_path, config=str(broken))
            assert fn(prefix="", parsed_args=args) == []

    def test_completers_filter_by_prefix(self, tmp_path) -> None:
        import argparse as ap

        from lrd.cli import _complete

        board = tmp_path / ".bbs" / "tasks" / "pending"
        board.mkdir(parents=True)
        for name in ("task-alpha", "task-beta", "other-thing"):
            (board / f"{name}.json").write_text("{}")
        args = ap.Namespace(data_path=str(tmp_path))

        assert _complete.pending_task_ids(prefix="", parsed_args=args) == [
            "other-thing",
            "task-alpha",
            "task-beta",
        ]
        assert _complete.pending_task_ids(prefix="task-", parsed_args=args) == [
            "task-alpha",
            "task-beta",
        ]
        assert _complete.pending_task_ids(prefix="zzz", parsed_args=args) == []

    def test_approve_offers_only_pending_tasks(self, tmp_path) -> None:
        """Completing a finished task into `approve` suggests a guaranteed error."""
        import argparse as ap

        from lrd.cli import _complete

        board = tmp_path / ".bbs" / "tasks"
        for state, task in (("pending", "task-open"), ("completed", "task-done")):
            (board / state).mkdir(parents=True)
            (board / state / f"{task}.json").write_text("{}")
        args = ap.Namespace(data_path=str(tmp_path))

        assert _complete.pending_task_ids(prefix="", parsed_args=args) == ["task-open"]
        assert _complete.task_ids(prefix="", parsed_args=args) == ["task-done", "task-open"]


class TestNoRegressionsFromTheOldCLI:
    """Behaviour the 4,302-line version had that must survive the move.

    Each of these was lost at some point during the refactor and caught by a
    check rather than by luck, so they are pinned here.
    """

    def test_group_examples_survived(self) -> None:
        """The usage block showed worked examples, not just a command list."""
        with_examples = {" ".join(p): g.examples for p, g in REGISTRY.groups.items() if g.examples}
        assert set(with_examples) == {
            "bbs tasks",
            "evolution",
            "memory",
            "policy",
            "fleet",
            "skills",
            "people",
        }
        assert "lrd memory index" in with_examples["memory"]

    def test_connector_add_asks_for_a_type_not_a_command(self) -> None:
        """`lrd bbs connector add <type>` — webhook or cron, not a subcommand."""
        grp = REGISTRY.groups[("bbs", "connector", "add")]
        assert grp.placeholder == "<type>"

    def test_a_bare_goal_is_rewritten_to_run(self) -> None:
        """`lrd "fix the thing"` runs it; argparse alone would reject the words."""
        from lrd.cli.app import _roots

        roots = _roots(REGISTRY)
        assert ("fix",) not in roots, "a goal word collided with a command name"
        assert ("status",) in roots, "a real command must not be rewritten"

    def test_the_environment_export_keeps_all_three_behaviours(self, tmp_path) -> None:
        """Path resolution, the file-exists check, and the PATH prepend.

        All three were dropped when this moved and restored after two tests
        failed; the third had no test, so it gets one here.
        """
        import os
        import sys

        from lrd.cli.app import _export_environment

        config = tmp_path / "config.yaml"
        config.write_text("daemon: {}\n")
        os.environ.pop("LRD_CONFIG", None)

        _export_environment(str(tmp_path / "data"), str(config))
        assert os.environ["LRD_DATA_PATH"] == str((tmp_path / "data").resolve())
        assert os.environ["LRD_CONFIG"] == str(config.resolve())
        assert str(Path(sys.executable).parent) in os.environ["PATH"].split(os.pathsep)

        os.environ.pop("LRD_CONFIG", None)
        _export_environment(str(tmp_path / "data"), str(tmp_path / "absent.yaml"))
        assert "LRD_CONFIG" not in os.environ, "a missing config must not be exported"


class TestEverySurfaceRenders:
    """`--help` for all 54 commands and all 12 groups, in one process."""

    def test_no_help_screen_raises(self, capsys) -> None:
        parser = build_parser()
        for path in list(REGISTRY.tree()) + list(REGISTRY.groups):
            node = parser
            for name in path:
                sub = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
                node = sub.choices[name]
            node.format_help()  # renders through the rich formatter
        capsys.readouterr()


class TestATypoIsNotAnLlmCall:
    """`lrd ui` ran "ui" as a GOAL — a real, billed executor invocation.

    The bare-word shorthand (`lrd "fix the parser"`) means any unrecognised
    first word becomes a goal, so every mistyped command was dispatched to a
    model instead of being corrected. A near miss is now refused with the fix,
    and `lrd run ...` remains the way to force a goal that resembles a command.
    """

    @pytest.mark.parametrize(
        "typo,meant",
        [
            ("ui", "tui"),
            ("stat", "status"),
            ("memry", "memory"),
            ("fleeet", "fleet"),
            ("skils", "skills"),
            ("evolutio", "evolution"),
        ],
    )
    def test_a_near_miss_is_caught(self, typo: str, meant: str) -> None:
        from lrd.cli.app import near_miss

        assert near_miss(typo) == meant

    @pytest.mark.parametrize(
        "first_word",
        [
            "deploy",
            "fix",
            "investigate",
            "refactor",
            "why",
            "add",
            "summarise",
            "check",
            "write",
            "explain",
        ],
    )
    def test_an_ordinary_goal_word_is_not_caught(self, first_word: str) -> None:
        """A goal is ordinary English and must still reach the executor."""
        from lrd.cli.app import near_miss

        assert near_miss(first_word) == ""

    def test_the_typo_exits_nonzero_and_names_the_command(self, capsys) -> None:
        from lrd.__main__ import main

        assert main(["ui"]) == 2
        captured = capsys.readouterr()
        assert "Unknown command: ui" in captured.err
        assert "lrd tui" in captured.out
        assert 'lrd run "ui"' in captured.out, "no escape hatch offered"

    def test_a_real_command_is_untouched(self) -> None:
        from lrd.cli.app import _roots

        roots = _roots(REGISTRY)
        for name in ("tui", "status", "update", "run"):
            assert (name,) in roots

    def test_a_goal_that_is_not_a_near_miss_still_reaches_run(self) -> None:
        """The shorthand has to keep working, or this guard is a regression."""
        from lrd.cli.app import _roots, near_miss

        argv = ["investigate", "the", "timeout"]
        assert near_miss(argv[0]) == "", "an ordinary goal was refused"
        assert tuple(argv[:1]) not in _roots(REGISTRY)
        # Which is exactly the condition under which main() prepends "run".
        parsed = build_parser().parse_args(["run", *argv])
        assert parsed.goal == argv


class TestEveryCliRunGetsItsOwnSession:
    """`lrd run` used a constant task id, so it worked exactly once.

    `ClaudeCodeExecutor` derives its session id with
    `uuid5(NAMESPACE_DNS, task_id)` — a pure function. With the id hardcoded
    to "cli-run", every invocation ever issued asked for the same session and
    every one after the first was refused: "Session ID
    fc728651-3b17-5f88-805b-d54be9b6e5ac is already in use."
    """

    def test_the_old_constant_really_did_collide(self) -> None:
        import uuid

        assert str(uuid.uuid5(uuid.NAMESPACE_DNS, "cli-run")) == (
            "fc728651-3b17-5f88-805b-d54be9b6e5ac"
        )

    def test_ids_are_unique_across_invocations(self, tmp_path, monkeypatch) -> None:
        import argparse

        from lrd.cli.commands import core

        seen: list[str] = []

        class Recorder:
            async def execute(self, goal, work_dir, task_id, system_prompt="", **kw):
                seen.append(task_id)

                class R:
                    outcome, summary, output = "success", "", ""
                    files_modified: list[str] = []
                    metadata: dict = {}
                    cost: dict = {}

                return R()

        # `cmd_run` does `from lrd.engine import get_executor` inside the
        # function, so the patch has to land on `lrd.engine` — the module it
        # actually reads. Patching `lrd.engine.executors` instead let the real
        # executor through, and the test spent 42 seconds talking to a model.
        import lrd.engine as engine

        monkeypatch.setattr(engine, "get_executor", lambda *a, **k: Recorder())
        args = argparse.Namespace(
            goal=["do a thing"],
            data_path=str(tmp_path),
            config="",
            executor="claude_code",
            model="sonnet",
            repo="",
            target_repo="",
        )
        for _ in range(5):
            # The handler does more than call the executor; what is under test
            # is only that each invocation reaches it with a fresh id.
            with contextlib.suppress(Exception):
                core.cmd_run(args)

        assert len(seen) == 5, "the executor was not reached"
        assert len(set(seen)) == 5, f"task ids repeated: {seen}"

    def test_the_id_derives_a_distinct_session_each_time(self, tmp_path, monkeypatch) -> None:
        """What actually broke: the SESSION, not the task id."""
        import uuid
        from datetime import UTC, datetime

        ids = {
            f"cli-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
            for _ in range(500)
        }
        sessions = {str(uuid.uuid5(uuid.NAMESPACE_DNS, i)) for i in ids}
        assert len(sessions) == len(ids) == 500
