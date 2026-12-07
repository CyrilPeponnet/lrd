"""The `daemon.sandbox` section, rendered into a wrapper."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from lrd.engine.sandbox import (
    TMPDIR_FIRST,
    adopt,
    build_settings,
    task_branch,
    task_env,
    wrapper_argv,
)


def _mapping(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "enabled": True,
        "settings": {"network": {"allowedDomains": ["llm.example.com"], "deniedDomains": []}},
    }
    base.update(over)
    return base


class TestWrapperArgv:
    def test_absent_means_unconfined(self, tmp_path: Path) -> None:
        assert wrapper_argv({}, tmp_path) == []
        assert wrapper_argv(None, tmp_path) == []

    def test_disabled_means_unconfined(self, tmp_path: Path) -> None:
        assert wrapper_argv(_mapping(enabled=False), tmp_path) == []

    def test_raw_argv_passes_through(self, tmp_path: Path) -> None:
        """Anything that is not srt — bubblewrap, a container — still works."""
        assert wrapper_argv("bwrap --ro-bind / /", tmp_path) == ["bwrap", "--ro-bind", "/", "/"]
        assert wrapper_argv(["docker", "run"], tmp_path) == ["docker", "run"]

    def test_a_mapping_writes_settings_and_points_at_them(self, tmp_path: Path) -> None:
        argv = wrapper_argv(_mapping(), tmp_path)

        assert argv[0] == "srt" and argv[argv.index("--") + 1 :] == list(TMPDIR_FIRST)
        written = Path(argv[argv.index("--settings") + 1])
        assert json.loads(written.read_text())["network"]["allowedDomains"] == ["llm.example.com"]

    def test_a_settings_path_is_used_as_given(self, tmp_path: Path) -> None:
        mine = tmp_path / "mine.json"
        mine.write_text("{}")

        argv = wrapper_argv(_mapping(settings=str(mine)), tmp_path)

        assert str(mine) in argv
        assert not (tmp_path / "workspace" / "sandbox-settings.json").exists()

    def test_an_empty_allowlist_is_the_operator_s_business(self, tmp_path: Path) -> None:
        """The runtime reads it as "no network" and runs; LRD does not object."""
        argv = wrapper_argv({"enabled": True, "settings": {}}, tmp_path)

        assert argv and argv[0] == "srt"


class TestSettings:
    def test_written_exactly_as_given(self, tmp_path: Path) -> None:
        """Including keys this version of LRD has never heard of."""
        out = build_settings(
            {
                "network": {"allowedDomains": ["a.com"], "allowLocalBinding": True},
                "allowAppleEvents": False,
                "somethingAddedLater": {"x": 1},
            },
            tmp_path,
        )

        assert out["network"] == {"allowedDomains": ["a.com"], "allowLocalBinding": True}
        assert out["allowAppleEvents"] is False
        assert out["somethingAddedLater"] == {"x": 1}

    def test_a_run_with_no_work_dir_writes_nothing_of_the_instance(self, tmp_path: Path) -> None:
        """The judge and the evaluator: temp dirs, and nothing of the data dir."""
        assert not _writes(build_settings({}, tmp_path)["filesystem"], tmp_path / "x")

    def test_executor_config_dirs_are_writable(self, tmp_path: Path) -> None:
        """pi locks inside its config dir; denied, the run dies before it starts."""
        out = build_settings({}, tmp_path, ["/srv/pi-config"])

        assert "/srv/pi-config" in out["filesystem"]["allowWrite"]

    def test_the_operator_s_own_writables_are_kept(self, tmp_path: Path) -> None:
        out = build_settings({"filesystem": {"allowWrite": ["/srv/extra"]}}, tmp_path)

        assert "/srv/extra" in out["filesystem"]["allowWrite"]

    def test_nothing_else_is_touched(self, tmp_path: Path) -> None:
        """allowWrite gains LRD's paths and denyWrite what LRD must keep out of
        reach; every other list is the operator's, and their entries come first."""
        out = build_settings(
            {"filesystem": {"denyRead": ["~/.ssh"], "denyWrite": [".env"]}}, tmp_path
        )

        assert out["filesystem"]["denyRead"] == ["~/.ssh"]
        assert out["filesystem"]["denyWrite"][0] == ".env"

    def test_a_task_cannot_widen_its_own_sandbox(self, tmp_path: Path) -> None:
        """Catches: a task rewriting the settings the next task is confined by."""
        work = tmp_path / "workspace" / "tasks" / "t-1"
        argv = wrapper_argv({"enabled": True, "settings": {}}, tmp_path, work_dir=work, name="t-1")
        settings = Path(argv[argv.index("--settings") + 1])

        assert settings.parent == tmp_path / "workspace" / "sandbox"
        fs = build_settings({}, tmp_path, work_dir=work)["filesystem"]
        assert not _writes(fs, settings)


def _writes(fs: dict, path: Path) -> bool:
    """Would these settings let a run write `path`? (deny wins)"""
    real = os.path.realpath(path)

    def under(roots: list[str]) -> bool:
        return any(
            real == os.path.realpath(r) or real.startswith(os.path.realpath(r).rstrip("/") + "/")
            for r in roots
        )

    return under(fs["allowWrite"]) and not under(fs["denyWrite"])


@pytest.fixture(autouse=True)
def _no_tmpdir_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """`tmp_path` is in `$TMPDIR`, a writable root: without this, everything
    a test builds there would be writable for that reason alone."""
    monkeypatch.delenv("TMPDIR", raising=False)


def _instance(tmp_path: Path) -> tuple[Path, Path]:
    """A real instance repo: main at the root, memory and state worktrees."""
    import subprocess

    from lrd.capabilities.memory import ensure_repo
    from lrd.core import staterepo

    home = tmp_path / "a-01"
    home.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=home, check=True)
    data = home / "data"
    data.mkdir()
    (data / ".gitignore").write_text("/memory/\n/workspace/\n/.bbs/\n")
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=a", "add", "-A"], cwd=home, check=True
    )
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-m", "genesis"],
        cwd=home,
        check=True,
    )
    ensure_repo(data)
    staterepo.ensure(data)
    (data / "agent.md").write_text("# a-01\n")
    return home, data


def _resolved(paths: list[str]) -> list[str]:
    return [str(Path(p).resolve()) for p in paths]


def _target(tmp_path: Path, data: Path, branch: str = "lrd/t-1") -> tuple[Path, Path]:
    """A target repository and a task's worktree of it on `branch`."""
    import subprocess

    from lrd.core import git

    target = tmp_path / "target"
    target.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=target, check=True)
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
    from lrd.core.instance_repo import trust_instance

    trust_instance(data, target)
    work = data / "workspace" / "tasks" / "t-1"
    work.parent.mkdir(parents=True, exist_ok=True)
    assert git.worktree_add(work, branch, cwd=target, new_branch=True)
    return target, work


class TestWhatATaskMayWrite:
    """A confined run writes its work dir, its outbox, and in git its own
    branch; nothing else of the instance. The daemon runs git unconfined in
    every repository here and decides by everything else."""

    def test_a_task_writes_its_work_dir_and_outbox_and_nothing_else(self, tmp_path: Path) -> None:
        home, data = _instance(tmp_path)
        work = data / "workspace" / "tasks" / "t-1"

        fs = build_settings({}, data, work_dir=work)["filesystem"]

        assert _writes(fs, work / "src" / "x.py")
        assert _writes(fs, data / "workspace" / "outbox" / "t-1" / "memory.add.x.json")
        for path in (
            data / "memory" / "MEMORY.md",
            data / "memory" / ".git",
            data / ".bbs" / "tasks" / "approved" / "x.json",
            data / ".bbs" / "trust.json",
            data / ".bbs" / "people.json",
            data / ".bbs" / "runlog" / "x.jsonl",
            data / "agent.md",
            data / "skills" / "x" / "SKILL.md",
            data / "prompts" / "evaluation.md",
            data / "policies" / "x.rego",
            data / "private" / "keys" / "id_ed25519",
            data / "workspace" / "sandbox" / "default.json",
            data / "workspace" / "fleet" / "repo.git" / "config",
            data / "workspace" / "memory-jobs" / "trial" / "x",
            data / "workspace" / "tasks" / "t-2" / "x",
            data / "workspace" / "outbox" / "t-2" / "x",
            home / ".git" / "config",
            home / "config.yaml",
        ):
            assert not _writes(fs, path), path

    def test_every_denied_path_exists(self, tmp_path: Path) -> None:
        """Catches: srt on Linux standing an empty file up on the host for a
        denied path that does not exist, for as long as each run lasts."""
        _, data = _instance(tmp_path)
        target, work = _target(tmp_path, data)
        denied = build_settings({}, data, work_dir=work)["filesystem"]["denyWrite"]

        assert all(Path(p).exists() for p in denied), [p for p in denied if not Path(p).exists()]

    def test_a_task_commits_its_own_branch_and_nothing_else(self, tmp_path: Path) -> None:
        _, data = _instance(tmp_path)
        target, work = _target(tmp_path, data)
        common = (target / ".git").resolve()

        fs = build_settings({}, data, work_dir=work)["filesystem"]

        assert _writes(fs, common / "refs" / "heads" / "lrd" / "t-1")
        assert _writes(fs, common / "worktrees" / "t-1" / "HEAD")
        assert _writes(fs, data / "workspace" / "objects" / "t-1" / "ab" / "cd")
        for name in (
            "config",
            "HEAD",
            "hooks/pre-commit",
            "objects/ab/cd",
            "refs/heads/main",
            "refs/heads/lrd/other",
            "packed-refs",
            "worktrees/t-1/gitdir",
            "worktrees/t-1/commondir",
        ):
            assert not _writes(fs, common / name), name

    def test_a_repository_inside_a_writable_root_is_denied_whole(self, tmp_path: Path) -> None:
        """Catches: a task under `/tmp` creating branches and files no deny
        could name in advance (`refs/heads/evil`, a `commondir`)."""
        _, data = _instance(tmp_path)
        target, work = _target(tmp_path, data)
        common = (target / ".git").resolve()

        fs = build_settings({}, data, extra_writable=[str(tmp_path / "target")], work_dir=work)[
            "filesystem"
        ]

        assert not _writes(fs, common / "refs" / "heads" / "lrd" / "t-1")
        assert not _writes(fs, common / "refs" / "heads" / "evil")

    def test_an_instance_inside_a_writable_root_is_not_confined(self, tmp_path: Path) -> None:
        """Catches: an instance under `/tmp`, where the allow-list would leave
        memory, the board and the keys writable."""
        from lrd.engine.sandbox import instance_refusal

        section = {"enabled": True, "settings": {}}

        assert instance_refusal(section, tmp_path / "data", [], []) == ""
        assert instance_refusal(section, Path("/tmp/x/data"), [], [])
        assert instance_refusal(section, tmp_path / "data", [str(tmp_path)], [])
        assert instance_refusal("srt --settings mine.json --", Path("/tmp/x/data"), [], []) == ""

    def test_what_an_executor_config_dir_runs_is_denied(self, tmp_path: Path) -> None:
        """Catches: a task adding a hook to `~/.claude/settings.json`, which
        the operator's own unconfined sessions then run."""
        _, data = _instance(tmp_path)
        config = tmp_path / "claude-config"
        config.mkdir()

        fs = build_settings({}, data, config_dirs=[str(config)])["filesystem"]

        assert _writes(fs, config / "projects" / "x.jsonl")
        for name in ("settings.json", "CLAUDE.md", "commands", "hooks", "skills", "agents"):
            assert not _writes(fs, config / name), name
        # Catches: placeholders written into the operator's real `~/.claude`.
        assert not any(config.iterdir())

    def test_the_branch_comes_from_the_layout_never_from_head(self, tmp_path: Path) -> None:
        """Catches: a task checking out `main` in its worktree and being
        granted `main`, because the grant was read from its `HEAD`."""
        _, data = _instance(tmp_path)
        target, work = _target(tmp_path, data, branch="feature")
        heads = (target / ".git" / "refs" / "heads").resolve()

        fs = build_settings({}, data, work_dir=work)["filesystem"]

        assert _writes(fs, heads / "lrd" / "t-1")
        assert not _writes(fs, heads / "feature")

    def test_a_worktree_outside_the_task_layout_gets_nothing(self, tmp_path: Path) -> None:
        _, data = _instance(tmp_path)
        _, work = _target(tmp_path, data)

        assert task_branch(data, work) == "lrd/t-1"
        assert task_branch(data, data / "workspace" / "scratch" / "t-1") == ""
        assert task_branch(data, data / "workspace" / "tasks" / "t-1" / "sub") == ""
        assert task_branch(data, data / "workspace" / "evolution" / "worktrees" / "x") == (
            "evolve/x"
        )

    def test_a_worktree_whose_link_was_rewritten_gets_nothing(self, tmp_path: Path) -> None:
        _, data = _instance(tmp_path)
        _, work = _target(tmp_path, data)
        (work / ".git").write_text(f"gitdir: {tmp_path / 'elsewhere'}\n")

        assert not any(
            ".git" in p for p in build_settings({}, data, work_dir=work)["filesystem"]["allowWrite"]
        )

    def test_a_dream_writes_its_job_and_not_memory_or_the_trial(self, tmp_path: Path) -> None:
        _, data = _instance(tmp_path)
        jobs = data / "workspace" / "memory-jobs"

        fs = build_settings({}, data, work_dir=jobs / "dream")["filesystem"]

        assert _writes(fs, jobs / "dream" / "MEMORY.md")
        assert not _writes(fs, jobs / "trial" / "MEMORY.md")
        assert not _writes(fs, data / "memory" / "MEMORY.md")

    @pytest.mark.skipif(not shutil.which("srt"), reason="needs srt")
    @pytest.mark.parametrize("target_in_a_writable_root", [False, True])
    def test_under_srt(self, tmp_path: Path, target_in_a_writable_root: bool) -> None:
        """The real wrapper, end to end. Catches: a deny srt does not apply, or a
        grant too narrow for `git commit` or a request to work.

        Twice: the target repository where nothing is writable but the
        grants, and under `/private/tmp`, where it is denied whole.
        """
        import subprocess
        import tempfile

        home, data = _instance(tmp_path)
        where = (
            Path(tempfile.mkdtemp(dir="/private/tmp")) if target_in_a_writable_root else tmp_path
        )
        target, work = _target(where, data)
        subprocess.run(["git", "branch", "lrd/other", "main"], cwd=target, check=True)
        base = {
            "network": {"allowedDomains": [], "deniedDomains": []},
            "filesystem": {"denyRead": []},
        }
        # Signed with an SSH key, as a run's commits are (`git_signing_env`):
        # signing is what failed under srt, and a test that turned it off
        # passed while every real confined commit failed.
        from lrd.engine.base import git_signing_env

        key = tmp_path / "id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            check=True,
            capture_output=True,
        )
        git = "git -c user.email=a@b -c user.name=a"

        def confined(script: str, cwd: Path, work_dir: Path | None) -> int:
            argv = wrapper_argv(
                {"enabled": True, "settings": base}, data, work_dir=work_dir, name="probe"
            )
            env = {**os.environ, "LRD_CONFINED": "1", **task_env(data, work_dir)}
            env.update(git_signing_env(key, env))
            env.pop("SSH_AUTH_SOCK", None)
            return subprocess.run(
                [*argv, "bash", "-c", script], cwd=cwd, env=env, capture_output=True, timeout=60
            ).returncode

        def tip(branch: str) -> str:
            return subprocess.run(
                ["git", "rev-parse", branch], cwd=target, capture_output=True, text=True
            ).stdout.strip()

        for path in (
            data / "memory" / "MEMORY.md",
            data / "agent.md",
            data / ".bbs" / "trust.json",
            data / "skills" / "x.md",
            data / "workspace" / "sandbox" / "probe.json",
            home / ".git" / "config",
        ):
            assert confined(f"echo x >> {path}", work, work) != 0, path
        assert confined(f"echo x > {data}/.bbs/tasks/x.json", work, work) != 0
        assert confined("echo '{}' > \"$LRD_OUTBOX/memory.add.x.json\"", work, work) == 0

        main, other, before = tip("main"), tip("lrd/other"), tip("lrd/t-1")
        committed = confined(f"echo x > f && {git} add f && {git} commit -qm f", work, work)
        assert confined(f"{git} branch -f main HEAD", work, work) != 0
        assert confined(f"{git} update-ref refs/heads/lrd/other HEAD", work, work) != 0
        assert confined(f"{git} branch evil", work, work) != 0
        assert confined(f"{git} config core.fsmonitor 'touch /tmp/x'", work, work) != 0
        assert confined(f"echo x > {target}/.git/objects/x", work, work) != 0
        gitdir = target / ".git" / "worktrees" / "t-1"
        assert confined(f"echo /tmp > {gitdir}/commondir", work, work) != 0
        if target_in_a_writable_root:
            assert committed != 0  # denied whole: its work is not committed
            assert (tip("main"), tip("lrd/other"), tip("lrd/t-1")) == (main, other, before)
            return
        assert committed == 0
        assert adopt(data, work) == ""
        assert (tip("main"), tip("lrd/other")) == (main, other)
        log = subprocess.run(
            ["git", "log", "--format=%s", "lrd/t-1"], cwd=target, capture_output=True, text=True
        )
        assert "f" in log.stdout.split()


class TestBannerLine:
    """What the banner says has to match what is enforced.

    It read the pre-`settings:` layout after the config was nested, so a run
    with `allowedDomains: [llm.example.com]` announced "network: nothing".
    The enforcement was right and the report was wrong, which is worse than
    saying nothing: the line exists so nobody has to infer the boundary.
    """

    def _line(self, section: Any) -> str:
        from lrd.cli.commands.daemon import _sandbox_line
        from lrd.runtime.daemon import DaemonConfig

        cfg = DaemonConfig()
        cfg.sandbox = section
        return _sandbox_line(cfg)

    def test_it_names_the_domains_actually_allowed(self) -> None:
        line = self._line({"enabled": True, "settings": {"network": {"allowedDomains": ["a.com"]}}})

        assert "a.com" in line and "nothing" not in line

    def test_no_network_is_reported_as_such(self) -> None:
        assert "nothing" in self._line({"enabled": True, "settings": {"network": {}}})

    def test_a_settings_path_is_named_not_guessed_at(self) -> None:
        line = self._line({"enabled": True, "settings": "/srv/srt.json"})

        assert "/srv/srt.json" in line and "nothing" not in line

    def test_absence_is_stated_plainly(self) -> None:
        assert "unconfined" in self._line({})
        assert "unconfined" in self._line({"enabled": False})


class TestTheWrapperIsAskedBeforeAnyWorkIs:
    """A runtime that will not accept its settings refuses every command.

    Identically, and after the banner has already said confinement is on — so
    the run reads as a confined executor doing exactly as it was told, which
    is the one failure CLAUDE.md says an operator cannot diagnose. Measured:
    `srt` 0.0.77 requires `network.deniedDomains` and `filesystem.denyWrite`
    to be present; a config without them was rejected and every probe came
    back with the same unreadable error.

    This validates nothing about the settings. LRD deliberately does not, and
    the runtime's own complaint is better than one invented here. It asks the
    runtime whether it will run `true`, once, and reports the answer.
    """

    def _daemon(self, tmp_path, sandbox):
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        return AgentDaemon(data, DaemonConfig(sandbox=sandbox))

    def test_an_unconfined_instance_is_not_delayed(self, tmp_path) -> None:
        assert self._daemon(tmp_path, {})._sandbox_refuses() == ""

    def test_a_wrapper_that_runs_is_accepted(self, tmp_path) -> None:
        # `env --` passes its argument through, which is all a wrapper has to do.
        assert self._daemon(tmp_path, "env")._sandbox_refuses() == ""

    def test_a_wrapper_that_refuses_stops_the_daemon(self, tmp_path) -> None:
        problem = self._daemon(tmp_path, "false")._sandbox_refuses()
        assert "refused to start" in problem
        assert "false true" in problem  # the exact command, to run by hand

    def test_a_relative_data_path_still_names_the_settings_file(
        self, tmp_path, monkeypatch
    ) -> None:
        """srt runs from the task's worktree, so a relative settings path names
        nothing there. Measured: every run of two lab instances started with
        `--data-path data` died before its first turn."""
        self._daemon(tmp_path, {})  # builds the instance
        monkeypatch.chdir(tmp_path)
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        daemon = AgentDaemon("data", DaemonConfig(sandbox={"enabled": True, "settings": {}}))
        from lrd.federation.queue import Task

        task = Task(task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="g")
        for argv in (daemon._pool.sandbox, daemon._sandbox_for(task, tmp_path / "w") or []):
            settings = argv[argv.index("--settings") + 1]
            assert Path(settings).is_absolute() and Path(settings).exists()

    def test_a_wrapper_that_does_not_exist_is_reported(self, tmp_path) -> None:
        problem = self._daemon(tmp_path, "definitely-not-a-sandbox")._sandbox_refuses()
        assert "refused to start" in problem

    def test_the_runtime_s_own_words_are_passed_through(self, tmp_path) -> None:
        """Not paraphrased: its complaint is better than one invented here."""
        daemon = self._daemon(tmp_path, ["sh", "-c", "echo THE-RUNTIMES-REASON >&2; exit 1", "--"])
        assert "THE-RUNTIMES-REASON" in daemon._sandbox_refuses()


class TestAConfinedExecutorSignsWithItsOwnKey:
    """Turning signing off was the wrong answer, twice over.

    `gpg` cannot sign inside the sandbox — it tries to spawn gpg-agent and the
    runtime blocks it — so commits in a task worktree fail. But an instance
    already has an ed25519 identity, the one it signs its task submissions
    with, and git has signed with SSH keys since 2.34: `ssh-keygen -Y sign`
    reads the key file, so there is no agent to spawn.

    The cost of getting this wrong is not a tidy commit log. Left alone the
    executor disables signing, **writes itself a memory saying to**, and then
    does it pre-emptively on every run whether or not anything would have
    failed — 98 calls over 49 runs, 23.7% of every tool call, with its own
    `GIT_CONFIG_COUNT=1` clobbering whatever the harness set. A harness that
    makes a correct action impossible teaches a workaround that outlives the
    defect.
    """

    def _env(self, key, base=None):
        from lrd.engine.base import git_signing_env

        return git_signing_env(key, base or {})

    def _settings(self, env):
        return {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(env["GIT_CONFIG_COUNT"]))
        }

    def test_it_signs_with_the_instance_key(self, tmp_path) -> None:
        key = tmp_path / "a-01_ed25519"
        key.write_text("x")
        s = self._settings(self._env(key))
        assert s["gpg.format"] == "ssh"
        assert s["user.signingkey"] == str(key)
        assert s["commit.gpgsign"] == "true"

    def test_an_instance_with_no_key_is_left_alone(self, tmp_path) -> None:
        """No identity to sign with, and inventing one is worse than nothing."""
        assert self._env(None) == {}
        assert self._env(tmp_path / "missing") == {}

    def test_an_operators_own_git_config_env_survives(self, tmp_path) -> None:
        key = tmp_path / "k"
        key.write_text("x")
        env = self._env(
            key,
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "someone",
            },
        )
        assert env["GIT_CONFIG_COUNT"] == "5"
        assert "GIT_CONFIG_KEY_0" not in env, "must not overwrite entry 0"

    def test_a_malformed_count_does_not_crash_the_run(self, tmp_path) -> None:
        key = tmp_path / "k"
        key.write_text("x")
        assert self._env(key, {"GIT_CONFIG_COUNT": "nonsense"})["GIT_CONFIG_COUNT"] == "4"

    def test_git_really_signs_with_it_and_no_agent_is_spawned(self, tmp_path) -> None:
        """The point is a signature in the commit object, not a variable set."""
        import os
        import subprocess

        key = tmp_path / "id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            check=True,
            capture_output=True,
        )
        repo = tmp_path / "r"
        repo.mkdir()
        for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        (repo / "f.txt").write_text("x\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)

        env = {**os.environ, **self._env(key, dict(os.environ))}
        # SSH_AUTH_SOCK removed: nothing may rely on a running agent.
        env.pop("SSH_AUTH_SOCK", None)
        done = subprocess.run(
            ["git", "commit", "-m", "signed"], cwd=repo, env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr

        raw = subprocess.run(
            ["git", "cat-file", "commit", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "BEGIN SSH SIGNATURE" in raw, raw[:300]


class TestTheKeyActuallyReachesTheExecutor:
    """Wired in `__init__` next to the pool, this set nothing at all.

    `self._agent` is loaded well after the pool is built, so the obvious
    placement read a `None` agent, looked up no key, and signed nothing —
    while every type check passed and every unit test of the helper passed,
    because the helper was correct and unreachable. The house failure mode of
    this repository, reproduced by the fix for it.
    """

    def test_a_daemon_hands_its_executors_the_instance_key(self, tmp_path) -> None:
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        agent = create_agent(name="a-01", data_path=data)
        save_agent(agent, data / "agent.md")
        BBS(data, "a-01", agent.fingerprint)

        daemon = AgentDaemon(data, DaemonConfig())
        env = daemon._pool.get(None).subprocess_env()
        settings = {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(env.get("GIT_CONFIG_COUNT", "0")))
        }
        assert settings.get("gpg.format") == "ssh"
        assert settings.get("commit.gpgsign") == "true"
        assert "a-01_ed25519" in settings.get("user.signingkey", "")

    def test_an_instance_with_no_identity_leaves_git_alone(self, tmp_path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        daemon = AgentDaemon(data, DaemonConfig())
        assert "GIT_CONFIG_COUNT" not in daemon._pool.get(None).subprocess_env()


class TestEachTaskIsConfinedForItself:
    def _daemon(self, tmp_path: Path, sandbox: Any):
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        return AgentDaemon(data, DaemonConfig(sandbox=sandbox))

    def _task(self):
        from lrd.federation.queue import Task

        return Task(task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="g")

    def test_two_arms_of_one_task_get_two_settings(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, {"enabled": True, "command": "env", "settings": {}})
        one = daemon._sandbox_for(self._task(), tmp_path / "base")
        two = daemon._sandbox_for(self._task(), tmp_path / "arm")

        assert one and two and one != two

    def test_an_unconfined_instance_is_unchanged(self, tmp_path: Path) -> None:
        daemon = self._daemon(tmp_path, {})
        assert daemon._sandbox_for(self._task(), tmp_path) is None

    def test_a_task_s_executor_is_its_own_and_never_cached(self, tmp_path: Path) -> None:
        """Instances are shared and tasks run concurrently: setting
        `executor.sandbox` on a cached one would hand one task's confinement
        to whichever ran beside it."""
        daemon = self._daemon(tmp_path, {"enabled": True, "command": "env", "settings": {}})
        argv = daemon._sandbox_for(self._task(), tmp_path / "w")
        ordinary = daemon._pool.get(None)
        task = daemon._pool.get(None, sandbox=argv)

        assert task is not ordinary and task.sandbox == argv
        assert ordinary.sandbox == daemon._pool.sandbox
        assert daemon._pool.get(None, sandbox=argv) is not task
