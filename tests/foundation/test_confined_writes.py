"""A confined run writes files and its own branch; the daemon does the rest.

The sandbox denies memory and every git directory the daemon trusts
(`engine/sandbox.py`), because the daemon runs git unconfined in each of them.
So a confined `lrd memory add` is a request the daemon records, a dream's
worktree is committed by the daemon before admission, a task's objects are
taken in by the daemon and checked, and the daemon's git is pinned to the
repositories it trusts, so a `.git` a confined run rewrote is refused rather
than followed.
"""

import subprocess
from pathlib import Path

import pytest

from lrd.capabilities import memory
from lrd.capabilities.maintenance import merge_memory_job, start_memory_job
from lrd.core import git, instance_repo


def _log(repo: Path, fmt: str = "%s") -> list[str]:
    out = subprocess.run(
        ["git", "log", f"--format={fmt}"], cwd=repo, capture_output=True, text=True, check=True
    )
    return out.stdout.splitlines()


@pytest.fixture
def data(lrd_workspace: Path) -> Path:
    data = lrd_workspace / "data"
    memory.add_entry(data, "Deploys need the VPN up first", file="procedures/deploy", source="a")
    return data


class TestMemoryUnderConfinement:
    def test_a_confined_add_is_recorded_by_the_daemon(
        self, data: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: `lrd memory add` failing inside the sandbox (memory is
        not writable there), or its lesson never reaching memory."""
        before = len(_log(data / "memory"))
        monkeypatch.setenv("LRD_CONFINED", "1")

        added = memory.add_entry(
            data, "Staging lives on db-2", file="world/staging", source="task:t"
        )

        assert added.success, added.error
        assert added.value is not None and added.value.meta.get("spooled")
        assert not (data / "memory" / "world" / "staging.md").exists()  # asked, not written

        monkeypatch.delenv("LRD_CONFINED")
        committed = memory.commit_pending(data)

        assert committed.success
        assert len(_log(data / "memory")) == before + 1
        assert "db-2" in (data / "memory" / "world" / "staging.md").read_text()
        assert "[source: task:t;" in (data / "memory" / "world" / "staging.md").read_text()
        assert not any(memory.spool_dir(data).iterdir())
        assert memory.commit_pending(data).value == ""  # nothing left

    def test_a_request_gets_the_checks_a_typed_one_does(
        self, data: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: the spool as a way past `add_entry`: a file outside memory's
        areas, a duplicate, or something that is not a request at all."""
        monkeypatch.setenv("LRD_CONFINED", "1")
        assert memory.add_entry(data, "Deploys need the VPN up first!", "procedures/deploy").success
        monkeypatch.delenv("LRD_CONFINED")
        spool = memory.spool_dir(data)
        (spool / "planted.json").write_text('{"text": "x", "file": "../../agent"}')
        (spool / "junk.json").write_text("not json")
        (spool / "list.json").write_text("[1]")

        assert memory.apply_spool(data) == 1  # the duplicate, as `seen: 2`
        assert not any(spool.iterdir())
        assert (data / "memory" / "procedures" / "deploy.md").read_text().count("VPN") == 1

    def test_a_confined_run_cannot_remove(
        self, data: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LRD_CONFINED", "1")

        assert not memory.remove_entry(data, "procedures/deploy", "VPN", "no").success

    def test_a_confined_executor_is_told(self) -> None:
        from lrd.engine.base import CONFINED
        from lrd.engine.executors.command import CommandExecutor

        executor = CommandExecutor(command=["true"])
        assert CONFINED not in executor.subprocess_env()
        executor.sandbox = ["srt", "--settings", "x", "--"]
        assert executor.subprocess_env()[CONFINED] == "1"

    def test_a_request_names_a_memory_file_and_nothing_else(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: the daemon appending, unconfined, wherever a request's
        `file` points: a prompt override past the evolution gate, or a shell
        rc file through a planted link."""
        rc = tmp_path / "rc"
        rc.write_text("# rc\n")
        (data / "workspace" / "rc.md").symlink_to(rc)
        spool = memory.spool_dir(data)
        spool.mkdir(parents=True, exist_ok=True)
        for i, file in enumerate(
            (
                "procedures/../../prompts/evaluation",
                "procedures/../../workspace/rc",
                "/etc/x",
                "world/./x",
            )
        ):
            (spool / f"{i}.json").write_text(f'{{"text": "$(touch x)", "file": "{file}"}}')

        assert memory.apply_spool(data) == 0
        assert not (data / "prompts" / "evaluation.md").exists()
        assert rc.read_text() == "# rc\n"

    def test_a_link_inside_memory_is_not_written_through(self, data: Path, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (data / "memory" / "world").symlink_to(elsewhere)

        assert not memory.add_entry(data, "A fact", file="world/x").success
        assert not any(elsewhere.iterdir())

    def test_a_request_s_source_is_a_task_s(self, data: Path) -> None:
        spool = memory.spool_dir(data)
        spool.mkdir(parents=True, exist_ok=True)
        (spool / "a.json").write_text(
            '{"text": "Builds run on ci-3", "file": "world/ci", "source": "operator"}'
        )

        assert memory.apply_spool(data) == 1
        assert "[source: task:unknown;" in (data / "memory" / "world" / "ci.md").read_text()

    def test_a_spool_turned_into_a_link_deletes_nothing(self, data: Path, tmp_path: Path) -> None:
        """Catches: the daemon unlinking every file in whatever directory the
        spool was pointed at (the identity keys, in the review)."""
        keys = tmp_path / "keys"
        keys.mkdir()
        (keys / "id_ed25519").write_text("secret")
        spool = memory.spool_dir(data)
        if spool.exists():
            spool.rmdir()
        spool.symlink_to(keys)

        assert memory.apply_spool(data) == 0
        assert (keys / "id_ed25519").read_text() == "secret"
        assert not spool.exists()

    def test_a_fifo_in_the_spool_does_not_hang_the_daemon(self, data: Path) -> None:
        import os

        spool = memory.spool_dir(data)
        spool.mkdir(parents=True, exist_ok=True)
        os.mkfifo(spool / "a.json")
        (spool / "b").mkdir()
        (data / "kept").write_text('{"text": "x"}')
        (spool / "c.json").symlink_to(data / "kept")

        assert memory.apply_spool(data) == 0
        assert not any(spool.iterdir())
        assert (data / "kept").exists()


class TestDreamsDoNotCommit:
    def test_the_daemon_commits_a_dream_with_its_report(self, data: Path) -> None:
        job = start_memory_job(data, "dream").value
        assert job is not None
        path = job.worktree / "procedures" / "deploy.md"
        path.write_text(
            path.read_text()
            + "- Roll back with the previous image tag [source: task:c; added: 2026-10-06]\n"
        )
        report = "task:c | rolled back | helped\n\ndream: add the rollback lesson\n+1 -0"

        merged = merge_memory_job(data, job, trigger="task:d", report=report)

        assert merged.success, merged.error
        assert "image tag" in (data / "memory" / "procedures" / "deploy.md").read_text()
        bodies = "\n".join(_log(data / "memory", "%B"))
        assert "dream: add the rollback lesson" in bodies
        assert "task:c | rolled back | helped" in bodies

    def test_a_dream_that_relinked_its_worktree_runs_nothing(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a dream pointing its `.git` at a repository whose config
        runs code (`core.fsmonitor`) when the daemon next runs git there."""
        instance_repo.trust_instance(data)
        job = start_memory_job(data, "dream").value
        assert job is not None
        fired = _trap(tmp_path)
        (job.worktree / ".git").write_text(f"gitdir: {tmp_path / 'trap' / '.git'}\n")
        (job.worktree / "world").mkdir(exist_ok=True)
        (job.worktree / "world" / "x.md").write_text(
            "- a fact [source: task:e; added: 2026-10-06]\n"
        )

        merged = merge_memory_job(data, job, trigger="task:e")

        assert not merged.success
        assert not fired.exists()
        assert "a fact" not in (data / "memory" / "MEMORY.md").read_text()


class TestATaskBranchIsTakenInChecked:
    """A confined task writes objects to a directory of its own; the daemon
    takes them in by content (`git.adopt_objects`)."""

    def _task(self, data: Path, tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
        from lrd.engine import sandbox

        target = tmp_path / "target"
        subprocess.run(["git", "init", "-q", "-b", "main", str(target)], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=a@b",
                "-c",
                "user.name=a",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "genesis",
            ],
            cwd=target,
            check=True,
        )
        instance_repo.trust_instance(data, target)
        work = data / "workspace" / "tasks" / "t-1"
        work.parent.mkdir(parents=True, exist_ok=True)
        assert git.worktree_add(work, "lrd/t-1", cwd=target, new_branch=True)
        sandbox.git_grants(data, work)
        return target, work, sandbox.task_env(data, work)

    def _commit(self, work: Path, env: dict[str, str], text: str) -> str:
        import os

        (work / "f").write_text(text)
        run_env = {**os.environ, **env}
        for args in (["add", "f"], ["commit", "-qm", "f"]):
            subprocess.run(
                ["git", "-c", "user.email=a@b", "-c", "user.name=a", *args],
                cwd=work,
                env=run_env,
                check=True,
            )
        return subprocess.run(
            ["git", "rev-parse", "HEAD:f"], cwd=work, env=run_env, capture_output=True, text=True
        ).stdout.strip()

    def test_its_commit_lands_on_its_branch(self, data: Path, tmp_path: Path) -> None:
        from lrd.engine import sandbox

        target, work, env = self._task(data, tmp_path)
        self._commit(work, env, "hello\n")
        import os

        subprocess.run(
            ["git", "checkout", "-q", "--detach"], cwd=work, env={**os.environ, **env}, check=True
        )

        assert sandbox.adopt(data, work) == ""
        assert git.get_current_branch(cwd=work) == "lrd/t-1"
        shown = subprocess.run(
            ["git", "show", "lrd/t-1:f"], cwd=target, capture_output=True, text=True
        )
        assert shown.stdout == "hello\n"

    def test_an_object_under_another_name_replaces_nothing(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: objects copied in by file name, so a task stores any
        content under the name of an object `main` uses."""
        import zlib

        from lrd.engine import sandbox

        _, work, env = self._task(data, tmp_path)
        blob = self._commit(work, env, "hello\n")
        loose = Path(env["GIT_OBJECT_DIRECTORY"]) / blob[:2] / blob[2:]
        loose.chmod(0o644)
        loose.write_bytes(zlib.compress(b"blob 6\0evil!\n"))

        assert sandbox.adopt(data, work) != ""
        stored = subprocess.run(
            ["git", "cat-file", "-p", blob], cwd=work, capture_output=True, text=True
        )
        assert "evil" not in stored.stdout


def _trap(tmp_path: Path) -> Path:
    """A repository whose config runs a command on `git status`; returns the
    file that command creates."""
    trap = tmp_path / "trap"
    subprocess.run(["git", "init", "-q", str(trap)], check=True)
    fired = tmp_path / "fired"
    subprocess.run(
        ["git", "config", "core.fsmonitor", f"touch {fired}; false"], cwd=trap, check=True
    )
    return fired


class TestPinnedGit:
    """Once a process trusts its repositories, git never goes where a
    `.git` file, a `commondir` or a nested repository points."""

    def _worktree(self, data: Path, tmp_path: Path) -> tuple[Path, Path]:
        instance_repo.trust_instance(data)
        worktree = tmp_path / "wt"
        assert git.worktree_add(worktree, "side", cwd=memory.root(data), new_branch=True)
        gitdir = instance_repo.gitdir(worktree)
        assert gitdir is not None
        return worktree, gitdir

    def test_a_rewritten_link_is_refused(self, data: Path, tmp_path: Path) -> None:
        worktree, _ = self._worktree(data, tmp_path)
        fired = _trap(tmp_path)
        (worktree / ".git").write_text(f"gitdir: {tmp_path / 'trap' / '.git'}\n")

        status = git._run_git("status", cwd=worktree, check=False)

        assert status.returncode != 0 and "refused" in status.stderr
        assert not fired.exists()

    def test_a_rewritten_commondir_is_refused(self, data: Path, tmp_path: Path) -> None:
        """Catches: git taking the common directory, config and all, from
        the worktree's `commondir` file whatever the environment says."""
        worktree, gitdir = self._worktree(data, tmp_path)
        fired = _trap(tmp_path)
        (gitdir / "commondir").write_text(f"{tmp_path / 'trap' / '.git'}\n")

        status = git._run_git("status", cwd=worktree, check=False)

        assert status.returncode != 0 and "refused" in status.stderr
        assert not fired.exists()

    def test_a_second_worktree_claiming_the_same_place_is_refused(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a writable gitdir naming another worktree back, so the
        daemon's commits in that worktree land on the impostor's branch."""
        worktree, _ = self._worktree(data, tmp_path)
        other = tmp_path / "other"
        assert git.worktree_add(other, "other", cwd=memory.root(data), new_branch=True)
        other_gitdir = instance_repo.gitdir(other)
        assert other_gitdir is not None
        (other_gitdir / "gitdir").write_text(f"{worktree / '.git'}\n")

        assert git._run_git("status", cwd=worktree, check=False).returncode != 0

    def test_a_nested_repository_is_never_committed_or_entered(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: `add -A` staging a nested repo as a submodule, and a later
        `git status` recursing into it with its own config."""
        instance_repo.trust_instance(data)
        nested = data / "memory" / "world" / "nested"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        (nested / "x").write_text("x")
        subprocess.run(
            ["git", "-c", "user.email=a@b", "-c", "user.name=a", "add", "x"], cwd=nested, check=True
        )
        subprocess.run(
            ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"],
            cwd=nested,
            check=True,
        )
        fired = tmp_path / "fired"
        subprocess.run(
            ["git", "config", "core.fsmonitor", f"touch {fired}; false"], cwd=nested, check=True
        )

        memory.commit_pending(data)
        git._run_git("status", cwd=data / "memory", check=False)

        tree = git._run_git("ls-tree", "-r", "HEAD", cwd=data / "memory").stdout
        assert "160000" not in tree
        assert not fired.exists()

    def test_a_repository_nobody_trusted_is_refused(self, data: Path, tmp_path: Path) -> None:
        instance_repo.trust_instance(data)
        stranger = tmp_path / "stranger"
        subprocess.run(["git", "init", "-q", str(stranger)], check=True)

        assert git._run_git("status", cwd=stranger, check=False).returncode != 0
        assert git.get_current_branch(cwd=stranger) == ""

    def test_a_deleted_link_is_refused_not_resolved_upwards(
        self, data: Path, tmp_path: Path
    ) -> None:
        """Catches: a worktree whose `.git` was removed being taken for the
        repository above it, so the daemon's commit there lands on `main`."""
        worktree, _ = self._worktree(data, tmp_path)
        (worktree / ".git").unlink()
        (worktree / "x").write_text("x")

        assert git._run_git("status", cwd=worktree, check=False).returncode != 0
        with pytest.raises(subprocess.CalledProcessError):
            git.commit("x", cwd=worktree)

    def test_a_planted_data_git_is_not_the_instance(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / "data").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        subprocess.run(["git", "init", "-q", str(home / "data")], check=True)

        assert instance_repo.enclosing(home / "data") == home.resolve()


class TestWhatARunWroteRunsConfined:
    def test_a_prompt_override_reaches_no_python(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catches: an experiment's prompt override reaching Python through
        an attribute, rendered in the daemon's process."""
        from jinja2.exceptions import SecurityError

        from lrd.templates import load_prompt

        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "evaluation.md").write_text("{{ ''.__class__.__mro__[1].__subclasses__() }}")

        with pytest.raises(SecurityError):
            load_prompt("evaluation", tmp_path, goal="g")

    def test_triage_runs_a_reproduction_in_the_wrapper(self, tmp_path: Path) -> None:
        """Catches: the reproduction a judge wrote, after reading a run's
        transcript, run by the daemon unconfined."""
        from lrd.runtime.verifier import reproduces

        probe = 'test -z "$LRD_PROBE"'

        assert reproduces(probe, tmp_path)[0] is False
        assert reproduces(probe, tmp_path, wrapper=["env", "LRD_PROBE=1"])[0] is True
