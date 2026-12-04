"""Shell completion: live values from the instance at --data-path."""

from argparse import Namespace
from pathlib import Path

from lrd.cli._complete import experiment_names as complete_experiments
from lrd.cli._complete import pending_task_ids as complete_pending_task_ids
from lrd.cli._complete import skill_names as complete_skills
from lrd.cli._complete import task_ids as complete_task_ids
from lrd.completion import SHELLS


def _args(data_path: Path) -> Namespace:
    return Namespace(data_path=str(data_path))


class TestTaskCompletion:
    def _board(self, data_path: Path) -> str:
        from lrd.federation.bbs import BBS

        bbs = BBS(data_path, "agent", "SHA256:abc")
        first = bbs.publish_task(goal="a", submitter_id="agent", submitter_fingerprint="SHA256:abc")
        second = bbs.publish_task(
            goal="b", submitter_id="agent", submitter_fingerprint="SHA256:abc"
        )
        assert first.value is not None and second.value is not None
        bbs.approve_task(second.value.task_id, approved_by="human")
        return first.value.task_id

    def test_completes_all_states(self, temp_dir: Path) -> None:
        pending_id = self._board(temp_dir)
        completions = complete_task_ids("", _args(temp_dir))
        assert len(completions) == 2  # pending + approved
        assert pending_id in completions

    def test_completes_only_pending_for_approve(self, temp_dir: Path) -> None:
        pending_id = self._board(temp_dir)
        assert complete_pending_task_ids("", _args(temp_dir)) == [pending_id]

    def test_respects_prefix(self, temp_dir: Path) -> None:
        self._board(temp_dir)
        assert complete_task_ids("task-", _args(temp_dir))
        assert complete_task_ids("zzz", _args(temp_dir)) == []

    def test_missing_board_is_empty(self, temp_dir: Path) -> None:
        assert complete_task_ids("", _args(temp_dir / "nowhere")) == []


class TestMemoryAndSkillCompletion:
    def test_memory_files(self, lrd_workspace: Path) -> None:
        from lrd.capabilities.memory import add_entry
        from lrd.cli._complete import memory_files

        data_path = lrd_workspace / "data"
        add_entry(data_path, "Redis is the cache", file="world/redis")
        add_entry(data_path, "Back off on retry", file="procedures/retry")

        assert memory_files("world/", _args(data_path)) == ["world/redis"]
        assert "procedures/retry" in memory_files("", _args(data_path))
        assert "MEMORY" in memory_files("", _args(data_path))

    def test_skills(self, lrd_workspace: Path) -> None:
        data_path = lrd_workspace / "data"
        (data_path / "skills" / "core" / "memory").mkdir(parents=True, exist_ok=True)
        (data_path / "skills" / "core" / "memory" / "SKILL.md").write_text(
            "---\nname: memory\n---\n"
        )

        assert complete_skills("mem", _args(data_path)) == ["memory"]
        assert complete_skills("zzz", _args(data_path)) == []


class TestExperimentCompletion:
    def test_no_instance_is_empty(self, temp_dir: Path) -> None:
        assert complete_experiments("", _args(temp_dir)) == []


class TestCompletionCommand:
    def test_prints_self_contained_shell_code(self, capsys) -> None:
        """The snippet must not depend on register-python-argcomplete being on PATH."""
        from lrd.cli.commands.core import cmd_completion

        for shell in SHELLS:
            assert cmd_completion(Namespace(shell=shell)) == 0
            out = capsys.readouterr().out
            assert "lrd" in out
            assert "_ARGCOMPLETE" in out  # the real registration machinery
            assert "register-python-argcomplete" not in out

    def test_unknown_shell(self) -> None:
        from lrd.cli.commands.core import cmd_completion

        assert cmd_completion(Namespace(shell="tcsh")) == 1

    def test_zsh_code_guards_compinit(self) -> None:
        """`eval` must work in shells where the completion system isn't loaded."""
        from lrd.completion import shellcode

        code = shellcode("zsh")
        assert code.splitlines()[0].startswith("#compdef")  # fpath users need this first
        assert "compinit" in code.splitlines()[1]
        assert "compinit" not in shellcode("bash")

    def test_unsupported_shell_raises(self) -> None:
        import pytest as _pytest

        from lrd.completion import shellcode

        with _pytest.raises(ValueError, match="unsupported shell"):
            shellcode("tcsh")


class TestUsageBlocks:
    """Command groups invoked bare print styled usage, not a traceback."""

    def test_every_group_has_usage(self, capsys) -> None:
        """Every group, not just the ones somebody remembered to list.

        This used to walk a hand-maintained `COMMAND_GROUPS` table, so a new
        group was covered only if its author also edited the table. It now
        walks the registry, which is the same thing the parser is built from —
        a group cannot exist without being checked here.
        """
        from lrd.__main__ import main
        from lrd.cli.app import load_commands
        from lrd.cli.registry import REGISTRY

        load_commands()
        assert REGISTRY.groups, "no groups registered"

        for path, grp in sorted(REGISTRY.groups.items()):
            assert main(list(path)) == 1, f"{grp.full} should exit 1"
            out = "".join(capsys.readouterr().out.split())
            for name in REGISTRY.child_help(path):
                assert name in out, f"{grp.full} usage missing '{name}'"


class TestExecutableResolution:
    """Completions come from the `lrd` on PATH — warn when that isn't this one."""

    def test_missing_from_path(self, monkeypatch) -> None:
        from lrd import completion

        monkeypatch.setattr(completion.shutil, "which", lambda _: None)
        resolved, problem = completion.resolve_executable()
        assert resolved is None
        assert problem is not None and "not on PATH" in problem

    def test_mismatch_warns(self, monkeypatch, temp_dir: Path) -> None:
        from lrd import completion

        # An `lrd` on PATH that isn't the one beside the running interpreter
        interpreter_dir = temp_dir / "venv" / "bin"
        interpreter_dir.mkdir(parents=True)
        (interpreter_dir / "lrd").write_text("#!/bin/sh\n")
        other = temp_dir / "elsewhere" / "lrd"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\n")

        monkeypatch.setattr(completion.sys, "executable", str(interpreter_dir / "python"))
        monkeypatch.setattr(completion.shutil, "which", lambda _: str(other))

        resolved, problem = completion.resolve_executable()
        assert resolved == str(other)
        assert problem is not None and "pip install -e ." in problem

    def test_match_is_silent(self, monkeypatch, temp_dir: Path) -> None:
        from lrd import completion

        bin_dir = temp_dir / "venv" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "lrd").write_text("#!/bin/sh\n")

        monkeypatch.setattr(completion.sys, "executable", str(bin_dir / "python"))
        monkeypatch.setattr(completion.shutil, "which", lambda _: str(bin_dir / "lrd"))

        resolved, problem = completion.resolve_executable()
        assert resolved is not None
        assert problem is None

    def test_probe_answers_for_this_interpreter(self, monkeypatch) -> None:
        """The probe must succeed against a working lrd (uses the file transport)."""
        import shutil as _shutil
        import sys as _sys
        from pathlib import Path as _Path

        from lrd import completion

        candidate = _Path(_sys.executable).parent / "lrd"
        if not candidate.exists():
            import pytest as _pytest

            _pytest.skip("no lrd console script for this interpreter")

        monkeypatch.setattr(completion.shutil, "which", lambda _: str(candidate))
        assert _shutil  # keep the import meaningful for readers
        responded, detail = completion.probe()
        assert responded, detail
        assert "candidates" in detail

    def test_probe_without_executable(self, monkeypatch) -> None:
        from lrd import completion

        monkeypatch.setattr(completion.shutil, "which", lambda _: None)
        responded, detail = completion.probe()
        assert not responded
        assert "not on PATH" in detail
