"""Fixtures for the CLI and replay contract tests."""

import subprocess
from pathlib import Path

import pytest


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@pytest.fixture
def instance(temp_dir: Path) -> Path:
    """A minimal instance repo with its harness tracked."""
    root = temp_dir / "instance"
    data = root / "data"
    (data / "policies").mkdir(parents=True)
    (data / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")
    (data / ".gitignore").write_text("/memory/\n/workspace/\n")
    (root / "config.yaml").write_text("agent:\n  name: test-agent\n")
    _git(root, "init")
    _git(root, "config", "user.email", "t@lrd")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "genesis")
    return data
