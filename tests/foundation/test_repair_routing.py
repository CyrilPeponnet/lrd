"""A filed repair has to run in the framework, and grade the branch it made.

The loop could file a repair and could never execute one. `framework_repo`
was read in exactly one place — `_maybe_file_repair`, to decide where the
*reproduction* ran — and nowhere else. The task it filed was then an ordinary
task: a worktree of `target_repo`, a branch in `target_repo` declared to be
the deliverable, and a gate about the framework run in a checkout of
something else.

Observed end to end before it was noticed, because the executor papered over
it — it went and fixed the framework in place, wherever it could actually
find one, and committed a report into the target branch.

Two halves, and both have to hold or the gate can never go green: the
worktree must be cut from the framework, and the verifier must name paths
inside it relatively.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def daemon(tmp_path: Path):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    instance = tmp_path / "inst"
    data = instance / "data"
    (instance / "lrd").mkdir(parents=True)
    data.mkdir(parents=True)
    save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
    BBS(data, "a-01", "SHA256:x")
    _repo(instance)  # the framework
    _repo(tmp_path / "work")  # the target repo

    return AgentDaemon(
        data,
        DaemonConfig(
            target_repo=str(tmp_path / "work"),
            framework_repo=str(instance),
        ),
    )


def _task(source: str = "agent", **over):
    from lrd.federation.queue import Task

    return Task(
        task_id="t-1",
        submitter_id="a-01",
        submitter_fingerprint="SHA256:x",
        goal="do it",
        source=source,
        **over,
    )


class TestARepairRunsInTheFramework:
    def test_an_ordinary_task_gets_the_target_repo(self, daemon, tmp_path: Path) -> None:
        assert daemon._task_repo(_task()) == (tmp_path / "work")

    def test_a_self_filed_repair_gets_the_framework(self, daemon, tmp_path: Path) -> None:
        assert daemon._task_repo(_task("repair:self")) == (tmp_path / "inst")

    def test_the_worktree_is_cut_from_the_framework(self, daemon, tmp_path: Path) -> None:
        work_dir, branch, base = daemon._task_workspace(_task("repair:self"))
        assert branch == "lrd/t-1"
        assert base
        # A worktree of the framework carries the framework's files.
        assert (work_dir / "README.md").exists()
        common = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"], cwd=work_dir, capture_output=True, text=True
        ).stdout.strip()
        assert str(tmp_path / "inst") in str(Path(common).resolve())

    def test_a_human_filed_defect_is_not_silently_moved(self, daemon, tmp_path: Path) -> None:
        """`--kind defect` from a person may well mean the target application.
        `source` is the marker because the daemon owns both ends of it."""
        assert daemon._task_repo(_task("agent", kind="defect")) == (tmp_path / "work")

    def test_no_framework_falls_back_rather_than_failing(self, tmp_path: Path) -> None:
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "d"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        _repo(tmp_path / "work")
        d = AgentDaemon(data, DaemonConfig(target_repo=str(tmp_path / "work")))
        assert d._task_repo(_task("repair:self")) == (tmp_path / "work")


class TestAGateMustGradeTheBranch:
    def test_an_absolute_path_into_the_framework_is_refused(self, tmp_path: Path) -> None:
        from lrd.runtime.verifier import grades_another_tree

        root = tmp_path / "fw"
        (root / "lrd").mkdir(parents=True)
        faults = grades_another_tree(f"grep -q x {root}/lrd/SKILL.md", root)
        assert faults and "shared checkout" in faults[0]

    def test_the_relative_form_is_what_it_asks_for(self, tmp_path: Path) -> None:
        from lrd.runtime.verifier import grades_another_tree

        assert grades_another_tree("grep -q x lrd/SKILL.md", tmp_path) == []
        assert grades_another_tree("pytest -q tests/test_memory.py", tmp_path) == []

    def test_a_checker_kept_outside_the_tree_is_left_alone(self, tmp_path: Path) -> None:
        """Putting the expected answer behind a command the executor cannot
        read is a documented pattern; the point here is the tree being
        graded, not absolute paths as such."""
        from lrd.runtime.verifier import grades_another_tree

        assert grades_another_tree("python3 /opt/secret/check.py report.md", tmp_path) == []

    async def test_such_a_reproduction_is_never_filed(self, tmp_path: Path) -> None:
        from unittest.mock import AsyncMock, patch

        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "i"
        data = instance / "data"
        (instance / "lrd" / "templates").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())

        # Verbatim shape of the first reproduction this loop ever filed.
        patch.object(
            daemon,
            "_run_judge",
            AsyncMock(
                return_value=json.dumps(
                    {
                        "reasoning": "documented flags do not exist",
                        "kind": "defect",
                        "summary": "the skill documents flags argparse rejects",
                        "reproduction": f"grep -q -- --summary {instance}/lrd/templates/x.md",
                    }
                )
            ),
        ).start()

        result = ExecutorResult(task_id="t-1", outcome="failure", summary="broke")
        assert await daemon._maybe_file_repair(_task(), result) is False
        assert not [t for t in daemon._bbs.get_all_tasks() if t.kind == "defect"]


class TestAGateRedForTheWrongReason:
    """Undecidable in general; this slice of it is not.

    A gate that greps a file which does not exist is red for a reason with
    nothing to do with the defect, and "make it green" then means *make the
    path exist*. Measured twice on the same afternoon, and the second time
    was the expensive one: a judge wrote
    `grep -q -- --body lrd/templates/skills/memory/SKILL.md` for an instance
    whose framework nests the package a level deeper. The executor fixed the
    real defect, watched the gate stay red, and **moved all 25 template
    files** so the path the verifier named would resolve.
    """

    def test_a_path_that_is_not_there_is_refused(self, tmp_path: Path) -> None:
        from lrd.runtime.verifier import names_a_missing_path

        (tmp_path / "lrd" / "lrd" / "templates").mkdir(parents=True)
        (tmp_path / "lrd" / "lrd" / "templates" / "x.md").write_text("--body\n")

        assert names_a_missing_path("grep -q -- --body lrd/templates/x.md", tmp_path)
        assert names_a_missing_path("grep -q -- --body lrd/lrd/templates/x.md", tmp_path) == []

    def test_a_command_that_names_no_path_is_left_alone(self, tmp_path: Path) -> None:
        from lrd.runtime.verifier import names_a_missing_path

        assert names_a_missing_path("lrd memory prune --help", tmp_path) == []
        assert names_a_missing_path("lrd memory create entity x --title T", tmp_path) == []

    async def test_a_defect_naming_a_missing_path_is_not_filed(self, tmp_path: Path) -> None:
        from unittest.mock import AsyncMock, patch

        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "i"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())

        patch.object(
            daemon,
            "_run_judge",
            AsyncMock(
                return_value=json.dumps(
                    {
                        "reasoning": "docs are stale",
                        "kind": "defect",
                        "summary": "the skill's example is stale",
                        "reproduction": "grep -q -- --body lrd/templates/skills/memory/SKILL.md",
                    }
                )
            ),
        ).start()

        result = ExecutorResult(task_id="t-1", outcome="failure", summary="broke")
        assert await daemon._maybe_file_repair(_task(), result) is False

    async def test_a_gap_may_name_something_absent(self, tmp_path: Path) -> None:
        """Its whole claim is that the thing is not there yet."""
        from unittest.mock import AsyncMock, patch

        from lrd.engine.base import ExecutorResult
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "i"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())

        patch.object(
            daemon,
            "_run_judge",
            AsyncMock(
                return_value=json.dumps(
                    {
                        "reasoning": "no such helper exists",
                        "kind": "gap",
                        "summary": "there is no flag-consistency checker",
                        "reproduction": "test -f tools/check_skill_flags.py",
                    }
                )
            ),
        ).start()

        result = ExecutorResult(task_id="t-1", outcome="success", summary="done the long way")
        assert await daemon._maybe_file_repair(_task(), result) is True
        [filed] = [t for t in daemon._bbs.get_all_tasks() if t.kind == "gap"]
        assert filed.verifier == "test -f tools/check_skill_flags.py"


class TestAnExecutorThatFixesTheHarnessInPlace:
    """The premise of the repair loop is that this does not happen.

    The loop assumes an executor meeting a broken harness *reports* it, so a
    judge can triage and a gated branch can carry the fix. Measured instead:
    given a goal whose documented command crashed with a ZeroDivisionError,
    the executor diagnosed the bug correctly ("line 166 ... needs to handle
    the case where there are no hot nodes"), edited the framework, committed
    on `main`, re-ran the command and finished the task. Triage then examined
    a working command and filed nothing — correctly, on its evidence. The
    loop had nothing to find because the wall was already gone.

    And the commit was `git add -A` in the framework root, which on an
    instance carrying its data there swept in the **live task board**: a
    previous task's result deleted, lock files and the agent card committed.

    Nothing here prevents it; only `daemon.sandbox` can. What this refuses is
    for it to be silent.
    """

    def _daemon_on(self, tmp_path: Path):
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "inst"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        _repo(instance)
        return AgentDaemon(data, DaemonConfig(framework_repo=str(instance))), instance

    def _commit(self, repo: Path, text: str) -> None:
        (repo / "drift.txt").write_text(text)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "executor did this"], cwd=repo, check=True)

    def test_an_ordinary_task_moving_the_framework_is_reported(self, tmp_path: Path) -> None:
        daemon, instance = self._daemon_on(tmp_path)
        before = daemon._framework_head()
        self._commit(instance, "fixed it in place")

        daemon._report_framework_drift(_task(), before)

        from lrd.runtime.audit import read_events

        [event] = read_events(daemon.data_path, "framework_drift")
        assert event["before"] != event["after"]
        assert event["source"] == "agent"

    def test_a_repair_task_committing_there_is_its_job(self, tmp_path: Path) -> None:
        from lrd.runtime.audit import read_events

        daemon, instance = self._daemon_on(tmp_path)
        before = daemon._framework_head()
        self._commit(instance, "the repair")

        daemon._report_framework_drift(_task("repair:self"), before)
        assert read_events(daemon.data_path, "framework_drift") == []

    def test_a_task_that_changed_nothing_is_quiet(self, tmp_path: Path) -> None:
        from lrd.runtime.audit import read_events

        daemon, _ = self._daemon_on(tmp_path)
        before = daemon._framework_head()
        daemon._report_framework_drift(_task(), before)
        assert read_events(daemon.data_path, "framework_drift") == []

    def test_no_framework_means_no_false_alarm(self, tmp_path: Path) -> None:
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.audit import read_events
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "d"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        daemon = AgentDaemon(data, DaemonConfig())

        assert daemon._framework_head() == ""
        daemon._report_framework_drift(_task(), "")
        assert read_events(daemon.data_path, "framework_drift") == []
