"""Shared test fixtures for LRD tests."""

import subprocess
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _plain_git() -> Generator[None, None, None]:
    """Each test starts with git unpinned (`core.git.trust` is per process)."""
    from lrd.core import git

    git.forget_trust()
    yield
    git.forget_trust()


@pytest.fixture(autouse=True, scope="session")
def _hive_cache(tmp_path_factory: pytest.TempPathFactory) -> Generator[None, None, None]:
    """Hive's cache (memory is a hive) in the test's temp dir, never the user's `~/.cache/hive`."""
    import os

    saved = os.environ.get("HIVE_CACHE")
    os.environ["HIVE_CACHE"] = str(tmp_path_factory.mktemp("hive-cache"))
    yield
    if saved is None:
        os.environ.pop("HIVE_CACHE", None)
    else:
        os.environ["HIVE_CACHE"] = saved


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Create a temporary directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def temp_repo(temp_dir: Path) -> Generator[Path, None, None]:
    """Create a temporary git repository."""
    subprocess.run(["git", "init"], cwd=temp_dir, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@lrd"],
        cwd=temp_dir,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=temp_dir,
        capture_output=True,
    )
    yield temp_dir


@pytest.fixture
def test_mnemonic() -> str:
    """Test mnemonic from Appendix C - 12 word version."""
    return "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"


@pytest.fixture
def test_mnemonic_24() -> str:
    """Test mnemonic from Appendix C - 24 word version."""
    return "abandon " * 23 + "art"


@pytest.fixture
def sample_config() -> dict[str, Any]:
    """Sample configuration for testing."""
    return {
        "llm": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-20250514",
            "api_key": "sk-test-key",
            "max_tokens": 4096,
        },
        "agent": {
            "name": "test-lrd",
            "max_iterations": 5,
        },
        "memory": {
            "compact_after_days": 14,
        },
    }


@pytest.fixture
def lrd_workspace(temp_dir: Path) -> Generator[Path, None, None]:
    """Create a minimal LRD workspace structure."""
    # Create directories
    (temp_dir / "data" / "memory").mkdir(parents=True)
    (temp_dir / "data" / "skills" / "core").mkdir(parents=True)
    (temp_dir / "data" / "skills" / "domain").mkdir(parents=True)
    (temp_dir / "data" / "workspace").mkdir(parents=True)

    # Initialize memory as git repo
    memory_path = temp_dir / "data" / "memory"
    subprocess.run(["git", "init"], cwd=memory_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@lrd"],
        cwd=memory_path,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=memory_path,
        capture_output=True,
    )

    # Initial commit
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "Initial commit"],
        cwd=memory_path,
        capture_output=True,
    )

    yield temp_dir


@pytest.fixture
def sample_skill_metadata() -> dict[str, Any]:
    """Sample skill metadata."""
    return {
        "name": "test-skill",
        "description": "A test skill for testing",
        "version": "1.0.0",
        "triggers": ["test", "testing"],
        "dependencies": [],
    }


@pytest.fixture
def sample_entity_metadata() -> dict[str, Any]:
    """Sample entity metadata."""
    return {
        "id": "test-service",
        "type": "entity",
        "created": "2025-01-01",
        "updated": "2025-01-01",
        "status": "active",
        "properties": {
            "owner": "test-team",
            "criticality": "high",
        },
        "links": [
            {"target": "redis-cluster", "type": "depends", "context": "caching"},
        ],
        "tags": ["test", "service"],
    }
