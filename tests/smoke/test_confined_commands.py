"""What a run does with the CLI still works inside the sandbox.

Each command the shipped skills tell a run to use, run through the real
wrapper (`srt`) against a real instance whose data dir the run cannot write,
except its work dir and its outbox. Catches: a reading command that writes
on the side (a lock, a cache, a fetch) and so fails in every confined run,
and a writing one that no longer reaches the daemon. `lrd fleet send` failed
exactly that way once, unnoticed, because nothing ran it confined.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(not shutil.which("srt"), reason="needs srt")

READS = [
    "status",
    "bbs tasks list",
    "bbs tasks stats",
    "bbs results",
    "memory search deploy",
    "memory index",
    "memory check",
    "memory trial",
    "skills list",
    "skills show memory",
    "executors",
    "evolution list",
    "fleet peers",
    "fleet flow",
    "fleet card",
]

REQUESTS = {
    'memory add "Staging lives on db-2" --file world/staging': "memory.add",
    'bbs submit "$LRD_DATA_PATH" "Tidy the changelog"': "bbs.submit",
    'fleet send --peer b-02 "Report the models you serve"': "fleet.send",
}

REFUSED = [
    "skills create x --description d --content c",
    "memory remove world/staging db-2 --reason no",
    'bbs submit /elsewhere "x"',
]


@pytest.fixture
def run(instance: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from lrd.core.instance_repo import trust_instance
    from lrd.engine.sandbox import task_env, wrapper_argv

    monkeypatch.delenv("TMPDIR", raising=False)  # the instance is in it
    remote = tmp_path / "fleet.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    config = instance / "config.yaml"
    settings = yaml.safe_load(config.read_text()) or {}
    settings.setdefault("daemon", {}).setdefault("connectors", {})["fleet"] = {
        "remote": str(remote)
    }
    config.write_text(yaml.safe_dump(settings))
    data = instance / "data"
    trust_instance(data)
    work = data / "workspace" / "tasks" / "t-1"
    work.mkdir(parents=True)
    argv = wrapper_argv(
        {
            "enabled": True,
            "settings": {
                "network": {"allowedDomains": [], "deniedDomains": []},
                "filesystem": {"denyRead": []},
            },
        },
        data,
        work_dir=work,
        name="t-1",
    )
    env = {
        **os.environ,
        "LRD_CONFINED": "1",
        "LRD_TASK_ID": "task-1",
        "LRD_DATA_PATH": str(data),
        "LRD_CONFIG": str(config),
        **task_env(data, work),
    }

    def lrd(command: str) -> subprocess.CompletedProcess[str]:
        line = f"{shlex.quote(sys.executable)} -m lrd {command} --config {shlex.quote(str(config))}"
        return subprocess.run(
            [*argv, "bash", "-c", line],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    lrd.data = data  # type: ignore[attr-defined]
    return lrd


def test_what_a_run_reads_it_can_read(run) -> None:
    failed = {c: (p.stderr or p.stdout)[-300:] for c in READS if (p := run(c)).returncode != 0}

    assert not failed, json.dumps(failed, indent=1)


def test_what_a_run_asks_for_reaches_the_daemon_and_nothing_else_moves(run) -> None:
    data: Path = run.data
    before = sorted(p.name for p in (data / ".bbs").rglob("*.json"))

    for command, kind in REQUESTS.items():
        result = run(command)
        assert result.returncode == 0, (command, result.stderr[-300:])

    box = data / "workspace" / "outbox" / "t-1"
    assert sorted(
        p.name.split(".")[0] + "." + p.name.split(".")[1] for p in box.iterdir()
    ) == sorted(REQUESTS.values())
    assert not (data / "memory" / "world" / "staging.md").exists()
    assert sorted(p.name for p in (data / ".bbs").rglob("*.json")) == before


def test_what_a_run_may_not_do_it_is_told(run) -> None:
    for command in REFUSED:
        result = run(command)
        assert result.returncode != 0, command
        assert "Traceback" not in result.stderr, (command, result.stderr[-400:])
