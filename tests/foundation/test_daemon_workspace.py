"""Tests for per-task workspaces (target repo worktrees) and follow-up depth."""

import subprocess
from pathlib import Path

from lrd.core import git
from lrd.federation.bbs import Task
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


def _task(task_id: str = "task-ws-1", source: str = "agent") -> Task:
    return Task(
        task_id=task_id,
        submitter_id="test",
        submitter_fingerprint="SHA256:x",
        goal="do something",
        source=source,
    )


def _target_repo(temp_dir: Path) -> Path:
    repo = temp_dir / "foo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@lrd"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)
    (repo / "README.md").write_text("# foo\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True, check=True)
    return repo


class TestTaskWorkspace:
    def test_scratch_dir_without_target_repo(self, temp_dir: Path) -> None:
        daemon = AgentDaemon(temp_dir / "data", DaemonConfig())
        work_dir, branch, base_sha = daemon._task_workspace(_task())
        assert work_dir.exists()
        assert branch == ""
        assert base_sha == ""
        assert not (work_dir / ".git").exists()

    def test_worktree_on_task_branch_with_target_repo(self, temp_dir: Path) -> None:
        repo = _target_repo(temp_dir)
        daemon = AgentDaemon(temp_dir / "data", DaemonConfig(target_repo=str(repo)))

        work_dir, branch, base_sha = daemon._task_workspace(_task("task-ws-2"))

        assert branch == "lrd/task-ws-2"
        assert git.get_current_branch(cwd=work_dir) == "lrd/task-ws-2"
        assert (work_dir / "README.md").exists()  # repo content checked out
        # base_sha anchors the deliverable check: HEAD hasn't moved yet
        assert base_sha == git.head(work_dir)
        # Target repo's own checkout is untouched
        assert git.get_current_branch(cwd=repo) != "lrd/task-ws-2"

    def test_rerun_supersedes_stale_worktree(self, temp_dir: Path) -> None:
        repo = _target_repo(temp_dir)
        daemon = AgentDaemon(temp_dir / "data", DaemonConfig(target_repo=str(repo)))

        first, _, _ = daemon._task_workspace(_task("task-ws-3"))
        (first / "leftover.txt").write_text("stale")
        second, branch, _ = daemon._task_workspace(_task("task-ws-3"))

        assert branch == "lrd/task-ws-3"
        assert not (second / "leftover.txt").exists()

    def test_invalid_target_repo_falls_back_to_scratch(self, temp_dir: Path) -> None:
        daemon = AgentDaemon(
            temp_dir / "data", DaemonConfig(target_repo=str(temp_dir / "not-a-repo"))
        )
        work_dir, branch, base_sha = daemon._task_workspace(_task("task-ws-4"))
        assert work_dir.exists()
        assert branch == ""
        assert base_sha == ""

    def test_committed_worktree_moves_head_past_base(self, temp_dir: Path) -> None:
        repo = _target_repo(temp_dir)
        daemon = AgentDaemon(temp_dir / "data", DaemonConfig(target_repo=str(repo)))

        work_dir, _, base_sha = daemon._task_workspace(_task("task-ws-5"))
        # No commit yet → deliverable check would flag it
        assert git.head(work_dir) == base_sha
        (work_dir / "feature.txt").write_text("done")
        git.commit("add feature", cwd=work_dir)
        assert git.head(work_dir) != base_sha


class TestFollowupDepth:
    def test_depth_parsing(self) -> None:
        assert AgentDaemon._followup_depth("agent") == 0
        assert AgentDaemon._followup_depth("webhook") == 0
        assert AgentDaemon._followup_depth("followup:1") == 1
        assert AgentDaemon._followup_depth("followup:3") == 3
        assert AgentDaemon._followup_depth("followup:junk") == 0


class TestConfigFromDict:
    """Every daemon config knob must reach DaemonConfig — no silent drops."""

    def test_all_knobs_land(self) -> None:
        from lrd.runtime.daemon import config_from_dict

        cfg = config_from_dict(
            {
                "executor": "pi",
                "executor_config": {"model": "haiku"},
                "max_concurrent": 2,
                "dream_every": 3,
                "forget_after": 7,
                "evolution_every": 4,
                "evolution_traffic_every": 2,
                "target_repo": "/tmp/foo",
                "max_followup_depth": 2,
                "enable_maintenance": False,
                "unknown_future_key": "ignored",
            }
        )
        assert cfg.executor == "pi"
        assert cfg.dream_every == 3
        assert cfg.forget_after == 7
        assert cfg.evolution_traffic_every == 2
        assert cfg.target_repo == "/tmp/foo"
        assert cfg.max_followup_depth == 2
        assert cfg.enable_maintenance is False

    def test_empty_dict_gives_defaults(self) -> None:
        from lrd.runtime.daemon import config_from_dict

        cfg = config_from_dict({})
        assert cfg.executor == "claude_code"
        assert cfg.dream_every == 0
