"""A real instance, and a way to drive the real CLI against it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lrd.__main__ import main  # loads the command modules, as the CLI does


@pytest.fixture(scope="session")
def _template(tmp_path_factory) -> Path:
    """One real `lrd create`, built once — it costs seconds, not milliseconds."""
    root = tmp_path_factory.mktemp("template") / "a-01"
    assert main(["create", "a-01", "--role", "triage", "--skip-persona", "-o", str(root)]) == 0
    return root


@pytest.fixture
def instance(_template: Path, tmp_path: Path) -> Path:
    """A private copy of that instance, since every test here mutates one."""
    import shutil

    root = tmp_path / "a-01"
    shutil.copytree(_template, root)
    return root


@pytest.fixture
def lrd(instance: Path):
    """Run a command through the real parser and dispatch, against `instance`.

    In-process rather than by subprocess: it is the same code path, and a
    smoke suite that takes a minute stops being run.
    """

    def run(*argv: str, expect: int = 0, data: Path | None = None) -> int:
        args = [*argv, "--data-path", str(data or instance / "data")]
        if (instance / "config.yaml").exists():
            args += ["--config", str(instance / "config.yaml")]
        code = main(args)
        assert code == expect, f"lrd {' '.join(argv)} -> {code}, wanted {expect}"
        return code

    return run


@pytest.fixture
def fleet_remote(tmp_path: Path) -> Path:
    """A bare git repo — the whole fleet transport."""
    remote = tmp_path / "fleet.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    return remote


def have(command: str) -> bool:
    """Is this binary on PATH? Some features genuinely need one."""
    from shutil import which

    return which(command) is not None


needs_age = pytest.mark.skipif(
    not (have("age-keygen") and have("sops")), reason="vault needs age + sops"
)
