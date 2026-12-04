"""A profile's `resolve:` command: asked on every run what to add to the launch.

How a launcher such as `lm` owns the model, the endpoint and the key while
LRD still starts, confines and watches the executor itself.
"""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from lrd.engine.base import LaunchError, never_ran
from lrd.engine.pool import ExecutorPool


def _resolver(tmp_path: Path, payload: Any, rc: int = 0) -> list[str]:
    """A resolver that echoes PROFILE_DIR back, so the test sees its environment."""
    script = tmp_path / "resolver.py"
    script.write_text(
        "import json, os, sys\n"
        f"payload = json.loads({json.dumps(json.dumps(payload))})\n"
        "if isinstance(payload, dict):\n"
        "    payload.setdefault('env', {})['SEEN'] = os.environ.get('PROFILE_DIR', '')\n"
        "    print(json.dumps(payload))\n"
        "else:\n"
        "    print(payload)\n"
        f"print('no key for home', file=sys.stderr)\n"
        f"sys.exit({rc})\n"
    )
    return [sys.executable, str(script)]


def _pool(profile: dict[str, Any], sandbox: list[str] | None = None) -> ExecutorPool:
    return ExecutorPool.from_config({"p": profile}, "p", None, sandbox)


class TestLaunch:
    async def test_args_follow_the_binary_and_env_is_applied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DROP_ME", "1")
        resolve = _resolver(
            tmp_path, {"args": ["--provider", "lm-home"], "env": {"K": "v", "DROP_ME": None}}
        )
        executor = _pool(
            {"adapter": "pi", "resolve": resolve, "env": {"PROFILE_DIR": "/srv/pi"}},
            sandbox=["srt", "--"],
        ).get("p")

        argv, env = await executor.launch(["pi", "--mode", "json", "goal"], tmp_path)

        assert argv == ["srt", "--", "pi", "--provider", "lm-home", "--mode", "json", "goal"]
        assert env["K"] == "v" and "DROP_ME" not in env
        assert env["SEEN"] == "/srv/pi"  # the resolver sees the profile's env

    async def test_without_resolve_nothing_runs(self, tmp_path: Path) -> None:
        argv, _env = await _pool({"adapter": "pi"}).get("p").launch(["pi", "x"], tmp_path)
        assert argv == ["pi", "x"]

    async def test_a_string_is_split(self, tmp_path: Path) -> None:
        resolve = " ".join(_resolver(tmp_path, {"args": ["-a"]}))
        argv, _env = (
            await _pool({"adapter": "pi", "resolve": resolve})
            .get("p")
            .launch(["pi", "x"], tmp_path)
        )
        assert argv == ["pi", "-a", "x"]

    @pytest.mark.parametrize(
        ("payload", "rc", "said"),
        [({"args": []}, 1, "no key for home"), ("not json", 0, "did not print")],
    )
    async def test_a_failure_is_a_launch_error(
        self, tmp_path: Path, payload: Any, rc: int, said: str
    ) -> None:
        executor = _pool({"adapter": "pi", "resolve": _resolver(tmp_path, payload, rc)}).get("p")
        with pytest.raises(LaunchError, match=said):
            await executor.launch(["pi"], tmp_path)


class TestAdapters:
    """The resolver names the model; the profile's is not passed as well."""

    @pytest.mark.parametrize("adapter", ["pi", "claude_code"])
    async def test_no_model_flag_and_resolved_args_reach_the_run(
        self, adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        async def fake(args, **kw):  # type: ignore[no-untyped-def]
            seen["argv"], seen["env"] = args, kw["env"]
            return (b"", b"", 0, False)

        monkeypatch.setattr(f"lrd.engine.executors.{adapter}.run_subprocess", fake)
        resolve = _resolver(tmp_path, {"args": ["--model", "qwen"], "env": {"BASE": "u"}})
        executor = _pool(
            {"adapter": adapter, "model": "sonnet", "provider": "x", "resolve": resolve}
            if adapter == "pi"
            else {"adapter": adapter, "resolve": resolve}
        ).get("p")

        await executor.execute("g", tmp_path, "t-1")

        assert seen["argv"].count("--model") == 1
        assert seen["argv"][1:3] == ["--model", "qwen"]
        assert "--provider" not in seen["argv"]
        assert seen["env"]["BASE"] == "u" and seen["env"]["LRD_TASK_ID"] == "t-1"

    @pytest.mark.parametrize("adapter", ["pi", "claude_code"])
    async def test_a_failed_resolve_never_ran(self, adapter: str, tmp_path: Path) -> None:
        resolve = _resolver(tmp_path, {"args": []}, rc=1)
        result = (
            await _pool({"adapter": adapter, "resolve": resolve})
            .get("p")
            .execute("g", tmp_path, "t-1")
        )

        assert result.outcome == "failure" and "no key for home" in result.summary
        assert never_ran(result)  # the task is not spent on it
