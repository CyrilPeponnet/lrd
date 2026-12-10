"""A timed-out run must still hand back what it printed."""

from pathlib import Path
from typing import Any

import pytest

from lrd.engine.base import run_subprocess


async def test_partial_output_survives_a_timeout(tmp_path: Path) -> None:
    # Prints, flushes, then hangs well past the deadline.
    script = tmp_path / "chatty.py"
    script.write_text(
        "import sys, time\n"
        "for i in range(5):\n"
        "    print(f'line {i}', flush=True)\n"
        "time.sleep(60)\n"
    )
    stdout, _stderr, _rc, timed_out = await run_subprocess(
        ["python3", str(script)], cwd=tmp_path, timeout=2.0
    )
    assert timed_out is True
    assert b"line 0" in stdout and b"line 4" in stdout


async def test_a_normal_run_is_unaffected(tmp_path: Path) -> None:
    script = tmp_path / "quick.py"
    script.write_text("print('done')\n")
    stdout, _stderr, rc, timed_out = await run_subprocess(
        ["python3", str(script)], cwd=tmp_path, timeout=30.0
    )
    assert timed_out is False and rc == 0 and b"done" in stdout


async def test_stderr_is_kept_too(tmp_path: Path) -> None:
    script = tmp_path / "noisy.py"
    script.write_text(
        "import sys, time\n" "print('to stderr', file=sys.stderr, flush=True)\n" "time.sleep(60)\n"
    )
    _stdout, stderr, _rc, timed_out = await run_subprocess(
        ["python3", str(script)], cwd=tmp_path, timeout=2.0
    )
    assert timed_out is True and b"to stderr" in stderr


class TestTaskIdTravels:
    """Work delegated mid-task is delegated on behalf of that task.

    `_close_delegated` matches outbox ids against local task ids. A message
    addressed under an id of the sender's own making matches nothing, so the
    peer's answer lands nowhere — an agent that delegated a lookup and waited
    reported its peer unresponsive while that peer had already answered.
    """

    async def test_the_task_id_reaches_the_subprocess(self, temp_dir: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from lrd.engine.executors.pi import PiExecutor

        seen: dict[str, dict[str, str]] = {}

        async def fake(args, **kw):  # type: ignore[no-untyped-def]
            seen["env"] = kw.get("env") or {}
            return (b"", b"", 0, False)

        monkeypatch.setattr("lrd.engine.executors.pi.run_subprocess", fake)
        await PiExecutor().execute("g", temp_dir, "task-42")

        assert seen["env"]["LRD_TASK_ID"] == "task-42"

    @pytest.mark.parametrize("adapter", ["pi", "claude_code"])
    async def test_a_retry_still_names_its_board_task(  # type: ignore[no-untyped-def]
        self, temp_dir: Path, monkeypatch, adapter: str
    ) -> None:
        """A gate retry runs as `<task>-r1`; the CLI inside it must still find `<task>`."""
        import importlib

        module = importlib.import_module(f"lrd.engine.executors.{adapter}")
        cls = {"pi": "PiExecutor", "claude_code": "ClaudeCodeExecutor"}[adapter]
        seen: dict[str, dict[str, str]] = {}

        async def fake(args, **kw):  # type: ignore[no-untyped-def]
            seen["env"] = kw.get("env") or {}
            return (b"", b"", 0, False)

        monkeypatch.setattr(module, "run_subprocess", fake)
        await getattr(module, cls)().execute("g", temp_dir, "task-42-r1", board_task_id="task-42")

        assert seen["env"]["LRD_TASK_ID"] == "task-42"

    def test_profile_env_is_not_lost(self) -> None:
        from lrd.engine.executors.pi import PiExecutor

        env = PiExecutor(env={"PI_CODING_AGENT_DIR": "/srv/pi"}).subprocess_env(
            {"LRD_TASK_ID": "t-1"}
        )

        assert env["PI_CODING_AGENT_DIR"] == "/srv/pi"
        assert env["LRD_TASK_ID"] == "t-1"


class TestSandboxWrapping:
    """One confinement for the instance, applied to every executor it builds.

    Attached to a profile instead, it is lost the moment that profile changes
    adapter — which happened: a fleet instance was wrapped through the pi
    adapter's `pi_path`, the profile was switched to claude_code, and the
    boundary silently vanished while every check still said it was there.
    """

    def _pool(self, sandbox: list[str] | None) -> Any:
        from lrd.engine.pool import ExecutorPool

        return ExecutorPool.from_config(
            {"a": {"adapter": "pi"}, "b": {"adapter": "claude_code"}}, "a", None, sandbox
        )

    def test_every_profile_gets_it_whatever_the_adapter(self) -> None:
        pool = self._pool(["srt", "-s", "cfg.json", "--"])

        for name in ("a", "b"):
            assert pool.get(name).wrap(["x", "-y"]) == ["srt", "-s", "cfg.json", "--", "x", "-y"]

    def test_no_sandbox_leaves_the_command_alone(self) -> None:
        pool = self._pool(None)

        assert pool.get("a").wrap(["x", "-y"]) == ["x", "-y"]

    def test_the_section_reaches_the_config_unchanged(self) -> None:
        """One place interprets the three spellings; this is not that place."""
        from lrd.runtime.daemon import config_from_dict

        assert config_from_dict({"sandbox": "srt -s cfg.json --"}).sandbox == "srt -s cfg.json --"
        assert config_from_dict({"sandbox": {"enabled": False}}).sandbox == {"enabled": False}
        assert config_from_dict({}).sandbox == {}
