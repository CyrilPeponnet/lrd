"""Every command answers about the instance it was pointed at.

The CLI is documented as working from a task's work dir via `LRD_DATA_PATH`,
because that is where an agent runs it. Three commands resolved the instance
as the current working directory instead, so they were right only when run
from the instance folder — and an agent is never standing there.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from lrd.cli.commands.instance import _instance_root, cmd_lineage


def _args(data_path: str) -> argparse.Namespace:
    return argparse.Namespace(data_path=data_path, tree=True, config="config.yaml")


class TestInstanceRoot:
    def test_the_root_is_the_data_directory_s_parent(self, tmp_path: Path) -> None:
        assert _instance_root(_args(str(tmp_path / "a-01" / "data"))) == tmp_path / "a-01"

    def test_the_default_still_means_here(self, tmp_path: Path, monkeypatch) -> None:
        # `--data-path` defaults to the relative "data", whose parent is the
        # cwd — so a run from the instance folder behaves as it always did.
        monkeypatch.chdir(tmp_path)
        assert _instance_root(_args("data")) == Path.cwd().resolve()

    def test_an_empty_data_path_does_not_crash(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert _instance_root(argparse.Namespace(data_path="")) == Path.cwd().resolve()


class TestLineageFindsIt:
    def test_lineage_is_found_beside_the_data_directory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        instance = tmp_path / "a-01"
        (instance / "data").mkdir(parents=True)
        (instance / "lineage.yaml").write_text(
            "lineage:\n  id: SHA256:x\n  name: a-01\n  generation: 1\n"
        )

        assert cmd_lineage(_args(str(instance / "data"))) == 0
        assert "a-01" in capsys.readouterr().out

    def test_an_instance_without_one_still_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "data").mkdir()
        assert cmd_lineage(_args(str(tmp_path / "data"))) == 0
        assert "No lineage.yaml" in capsys.readouterr().out


class TestCardNeedsNoFleet:
    def test_the_card_builds_without_a_remote(self, temp_dir: Path) -> None:
        # "What do I advertise?" is asked before joining a fleet, so the card
        # must not require federation to be configured first.
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = temp_dir / "data"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data, specialty="triage"), data / "agent.md")

        card = AgentDaemon(data, DaemonConfig()).fleet_card()

        assert card["name"] == "a-01"
        assert card["skills"]  # the synthesised offer from its specialty
