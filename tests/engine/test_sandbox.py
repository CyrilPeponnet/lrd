"""The `daemon.sandbox` section, rendered into a wrapper."""

import json
from pathlib import Path
from typing import Any

from lrd.engine.sandbox import build_settings, wrapper_argv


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

        assert argv[0] == "srt" and argv[-1] == "--"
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

    def test_the_instance_can_write_its_own_data(self, tmp_path: Path) -> None:
        assert str(tmp_path) in build_settings({}, tmp_path)["filesystem"]["allowWrite"]

    def test_executor_config_dirs_are_writable(self, tmp_path: Path) -> None:
        """pi locks inside its config dir; denied, the run dies before it starts."""
        out = build_settings({}, tmp_path, ["/srv/pi-config"])

        assert "/srv/pi-config" in out["filesystem"]["allowWrite"]

    def test_the_operator_s_own_writables_are_kept(self, tmp_path: Path) -> None:
        out = build_settings({"filesystem": {"allowWrite": ["/srv/extra"]}}, tmp_path)

        assert "/srv/extra" in out["filesystem"]["allowWrite"]
        assert str(tmp_path) in out["filesystem"]["allowWrite"]

    def test_nothing_else_is_touched(self, tmp_path: Path) -> None:
        """allowWrite gains LRD's paths and denyWrite the two files that say who
        may do what (trust, people) plus the state repo's history; every other
        list is the operator's."""
        out = build_settings(
            {"filesystem": {"denyRead": ["~/.ssh"], "denyWrite": [".env"]}}, tmp_path
        )

        assert out["filesystem"]["denyRead"] == ["~/.ssh"]
        assert out["filesystem"]["denyWrite"] == [
            ".env",
            str(tmp_path / ".bbs" / "trust.json"),
            str(tmp_path / ".bbs" / "people.json"),
            str(tmp_path / ".bbs" / ".git"),
        ]

    def test_git_config_and_hooks_stay_out_of_reach(self, tmp_path: Path) -> None:
        """Catches: a confined task redirecting the instance push through
        `.git/config`, or running code unconfined through a hook."""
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
            cwd=home,
            check=True,
        )
        ensure_repo(data)
        staterepo.ensure(data)

        fs = build_settings({}, data)["filesystem"]

        assert str(home / ".git") in fs["allowWrite"]  # memory commits still work
        for denied in ("config", "hooks", "info", "worktrees/-bbs"):
            assert str((home / ".git" / denied).resolve()) in [
                str(Path(p).resolve()) for p in fs["denyWrite"]
            ], denied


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


class TestAConfinedInstanceCanStillRepairItself:
    """A repair task's worktree is writable and its commits were not.

    `_writables` gives the data path, the target repo, the executor config
    dirs and the temps. A repair task's worktree lives under the data path,
    so the files are writable — but `git commit` inside a worktree writes
    objects, refs and worktree metadata into the **framework's** `.git`,
    which is not on that list. A confined repair would reach the end of the
    work and be unable to record it, and that failure reads exactly like an
    executor that did nothing.

    Only `.git` is added. The checkout itself stays read-only, which is the
    reason to confine a self-repairing instance at all: an executor that can
    edit the framework in place does so instead of reporting it — measured —
    and then triage examines a working command and correctly finds nothing.
    """

    def _daemon(self, tmp_path, **cfg):
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "inst"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        return AgentDaemon(data, DaemonConfig(framework_repo=str(instance), **cfg)), instance

    def test_the_framework_git_dir_is_writable_for_a_repair(self, tmp_path) -> None:
        daemon, instance = self._daemon(tmp_path, enable_self_repair=True)
        assert str(instance / ".git") in daemon._executor_writables(for_repair=True)
        # And for nothing else — `git commit` needs only `.git`, so an
        # ordinary task with it can write the framework's history while its
        # files stay read-only.
        assert str(instance / ".git") not in daemon._executor_writables()

    def test_but_the_checkout_itself_is_not(self, tmp_path) -> None:
        daemon, instance = self._daemon(tmp_path, enable_self_repair=True)
        writables = daemon._executor_writables()
        assert str(instance) not in writables
        assert str(instance / "lrd") not in writables

    def test_an_instance_that_does_not_repair_itself_gets_nothing_extra(self, tmp_path) -> None:
        daemon, instance = self._daemon(tmp_path, enable_self_repair=False)
        assert str(instance / ".git") not in daemon._executor_writables(for_repair=True)

    def test_the_settings_carry_it_through(self, tmp_path) -> None:
        from lrd.engine.sandbox import build_settings

        daemon, instance = self._daemon(tmp_path, enable_self_repair=True)
        rendered = build_settings(
            {"network": {"allowedDomains": ["api.anthropic.com"]}},
            daemon.data_path,
            daemon._executor_writables(for_repair=True),
        )
        allow = rendered["filesystem"]["allowWrite"]
        assert str(instance / ".git") in allow
        assert str(daemon.data_path) in allow
        assert str(instance) not in allow
        # And what the operator wrote is untouched.
        assert rendered["network"]["allowedDomains"] == ["api.anthropic.com"]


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
        for argv in (
            daemon._pool.sandbox,
            daemon._pool.sandbox_repair,
            daemon._pool.sandbox_evolution,
        ):
            settings = argv[argv.index("--settings") + 1]
            assert Path(settings).is_absolute() and Path(settings).exists()

    def test_a_wrapper_that_does_not_exist_is_reported(self, tmp_path) -> None:
        problem = self._daemon(tmp_path, "definitely-not-a-sandbox")._sandbox_refuses()
        assert "refused to start" in problem

    def test_the_runtime_s_own_words_are_passed_through(self, tmp_path) -> None:
        """Not paraphrased: its complaint is better than one invented here."""
        daemon = self._daemon(tmp_path, ["sh", "-c", "echo THE-RUNTIMES-REASON >&2; exit 1", "--"])
        assert "THE-RUNTIMES-REASON" in daemon._sandbox_refuses()


class TestOnlyARepairMayWriteTheFrameworksGit:
    """Files protected, history not — until the wrapper split in two.

    Under one wrapper the sandbox did its job on the working tree: every edit
    to the framework's files was refused, and the executor tried `chmod +w`
    and `xattr -l` before giving up. It then committed to the framework's
    `main` anyway, because `git commit` reads the index and writes `.git` and
    never touches the working tree at all. The committed file did not exist
    on disk.

    `.git` has to be writable for a repair task — that is how its worktree
    commits its branch — and for nothing else.
    """

    def _daemon(self, tmp_path, **cfg):
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        instance = tmp_path / "inst"
        data = instance / "data"
        (instance / "lrd").mkdir(parents=True)
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        base = {
            "framework_repo": str(instance),
            "enable_self_repair": True,
            "sandbox": {"enabled": True, "command": "env", "settings": {}},
        }
        return AgentDaemon(data, DaemonConfig(**{**base, **cfg})), instance

    def _task(self, source: str):
        from lrd.federation.queue import Task

        return Task(
            task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="g", source=source
        )

    def test_an_ordinary_task_cannot_write_it(self, tmp_path) -> None:
        daemon, instance = self._daemon(tmp_path)
        assert str(instance / ".git") not in daemon._executor_writables()

    def test_a_repair_task_can(self, tmp_path) -> None:
        daemon, instance = self._daemon(tmp_path)
        assert str(instance / ".git") in daemon._executor_writables(for_repair=True)

    def test_an_evolution_proposal_can_write_the_instance_git(self, tmp_path) -> None:
        """A confined proposer found the defect, edited the tool and hit EPERM
        on `git commit`: its worktree's metadata lives in the instance's
        `.git`. Ordinary work still must not reach it — a commit to the
        instance's main changes the harness with no gate."""
        import subprocess

        daemon, instance = self._daemon(tmp_path, enable_evolution=True)
        subprocess.run(["git", "init", "-q", str(instance)], check=True)
        git_dir = str((instance / ".git").resolve())
        resolved = lambda paths: [str(Path(p).resolve()) for p in paths]  # noqa: E731
        assert git_dir in resolved(daemon._executor_writables(for_evolution=True))
        assert git_dir not in resolved(daemon._executor_writables())

    def test_an_evolution_proposal_gets_its_wrapper(self, tmp_path) -> None:
        daemon, _ = self._daemon(tmp_path, enable_evolution=True)
        assert daemon._pool.sandbox_evolution
        assert daemon._sandbox_for(self._task("evolution:exp-1")) == daemon._pool.sandbox_evolution

    def test_the_two_wrappers_are_different(self, tmp_path) -> None:
        daemon, _ = self._daemon(tmp_path)
        assert daemon._pool.sandbox
        assert daemon._pool.sandbox_repair
        assert daemon._pool.sandbox != daemon._pool.sandbox_repair

    def test_the_task_picks_the_wrapper(self, tmp_path) -> None:
        daemon, _ = self._daemon(tmp_path)
        assert daemon._sandbox_for(self._task("agent")) is None
        assert daemon._sandbox_for(self._task("repair:self")) == daemon._pool.sandbox_repair

    def test_an_unconfined_instance_is_unchanged(self, tmp_path) -> None:
        daemon, _ = self._daemon(tmp_path, sandbox={})
        assert daemon._sandbox_for(self._task("repair:self")) is None
        assert daemon._sandbox_for(self._task("agent")) is None

    def test_two_confinements_are_two_executors_not_one_mutated(self, tmp_path) -> None:
        """Instances are shared and tasks run concurrently — setting
        `executor.sandbox` per call would hand one task's confinement to
        whichever task was running beside it."""
        daemon, _ = self._daemon(tmp_path)
        ordinary = daemon._pool.get(None, sandbox=None)
        repair = daemon._pool.get(None, sandbox=daemon._pool.sandbox_repair)

        assert ordinary is not repair
        assert ordinary.sandbox == daemon._pool.sandbox
        assert repair.sandbox == daemon._pool.sandbox_repair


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
