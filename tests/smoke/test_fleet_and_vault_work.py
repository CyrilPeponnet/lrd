"""The two features that had never worked at all, and the rest of the fleet.

`fleet roster add` exited 0 while running the `list` branch, so the document
an authority uses to admit agents to a fleet had never admitted anyone. And
`lrd vault init` wrote an identity `age` rejects, so the vault had never been
creatable. Both had unit tests for their parts. Neither had a test that asked
whether the feature worked.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lrd.__main__ import main
from tests.smoke.conftest import needs_age


@pytest.fixture
def two_instances(_template: Path, tmp_path: Path, fleet_remote: Path) -> tuple[Path, Path]:
    """a-01 and b-01, both pointed at one bare repo — the whole transport."""
    import yaml

    a = tmp_path / "a-01"
    shutil.copytree(_template, a)  # the cached one
    b = tmp_path / "b-01"  # a second, real identity
    assert (
        main(["create", "b-01", "--role", "security review", "--skip-persona", "-o", str(b)]) == 0
    )

    roots = []
    for root in (a, b):
        config = yaml.safe_load((root / "config.yaml").read_text()) or {}
        daemon = config.setdefault("daemon", {})
        daemon.setdefault("connectors", {})["fleet"] = {"remote": str(fleet_remote), "poll": 5}
        (root / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
        roots.append(root)
    return roots[0], roots[1]


def _run(root: Path, *argv: str, expect: int = 0) -> None:
    code = main([*argv, "--data-path", str(root / "data"), "--config", str(root / "config.yaml")])
    assert code == expect, f"lrd {' '.join(argv)} -> {code}, wanted {expect}"


def _fingerprint(root: Path) -> str:
    from lrd.identity.agent import load_agent

    return load_agent(root / "data" / "agent.md").fingerprint


class TestFleet:
    def test_two_instances_see_each_other_over_a_bare_repo(self, two_instances, capsys) -> None:
        a, b = two_instances
        _run(a, "fleet", "sync")
        _run(b, "fleet", "sync")
        _run(a, "fleet", "sync")  # a second pass, to fetch what b published
        capsys.readouterr()

        _run(a, "fleet", "peers")
        assert "b-01" in capsys.readouterr().out

    def test_the_card_is_publishable_without_a_remote(self, instance: Path, capsys) -> None:
        # "What do I advertise?" is asked before joining a fleet.
        assert main(["fleet", "card", "--data-path", str(instance / "data")]) == 0
        card = json.loads(capsys.readouterr().out)
        assert card["name"] == "a-01" and card["skills"]

    def test_a_roster_member_is_actually_admitted(self, two_instances, capsys) -> None:
        # The bug: all three roster commands ran the `list` branch and exited
        # 0, so `add` printed "No roster published yet" and admitted nobody.
        a, b = two_instances
        _run(a, "fleet", "sync")
        _run(a, "fleet", "roster", "add", "b-01", _fingerprint(b), "--level", "delegated")
        capsys.readouterr()

        _run(a, "fleet", "roster", "list")
        listing = capsys.readouterr().out
        assert "b-01" in listing and "delegated" in listing

    def test_removing_a_member_takes_them_off(self, two_instances, capsys) -> None:
        a, b = two_instances
        _run(a, "fleet", "sync")
        _run(a, "fleet", "roster", "add", "b-01", _fingerprint(b))
        _run(a, "fleet", "roster", "remove", "b-01")
        capsys.readouterr()

        _run(a, "fleet", "roster", "list")
        assert "b-01" not in capsys.readouterr().out

    def test_work_addressed_at_a_peer_reaches_its_ref(self, two_instances, capsys) -> None:
        a, b = two_instances
        _run(a, "fleet", "sync")
        _run(b, "fleet", "sync")
        _run(a, "fleet", "sync")
        _run(a, "bbs", "trust", "add", "b-01", _fingerprint(b), "--level", "delegated")
        _run(a, "fleet", "send", "--peer", "b-01", "review this diff")
        capsys.readouterr()

        _run(a, "fleet", "flow")
        assert "b-01" in capsys.readouterr().out

    def test_an_unconfigured_fleet_says_so_rather_than_failing_oddly(
        self, instance: Path, capsys
    ) -> None:
        code = main(
            [
                "fleet",
                "peers",
                "--data-path",
                str(instance / "data"),
                "--config",
                str(instance / "config.yaml"),
            ]
        )
        assert code == 1
        # Diagnostics go to stderr by design, so `--json | jq` stays clean.
        assert "No fleet remote configured" in capsys.readouterr().err


@needs_age
class TestVault:
    def test_a_vault_can_be_created_and_read_back(
        self, instance: Path, monkeypatch, capsys
    ) -> None:
        # The bug: the identity used the Bech32m checksum constant, so `age`
        # rejected every key LRD derived and the vault never existed.
        data = str(instance / "data")
        assert main(["vault", "init", "--data-path", data]) == 0
        mnemonic = _mnemonic_from(capsys.readouterr().out)
        assert (instance / "data" / "private" / "secrets.sops.yaml").exists()

        monkeypatch.setenv("LRD_MNEMONIC", mnemonic)
        assert main(["vault", "set", "llm.api_key", "sk-test-123", "--data-path", data]) == 0
        capsys.readouterr()

        assert main(["vault", "show", "--data-path", data]) == 0
        assert "api_key: [SET]" in capsys.readouterr().out.replace("│", "").replace("└──", "")

    def test_the_derived_identity_is_one_age_accepts(self) -> None:
        from lrd.core.vault import derive_age_identity, generate_mnemonic

        identity = derive_age_identity(generate_mnemonic())
        result = subprocess.run(
            ["age-keygen", "-y"], input=identity, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("age1")

    def test_no_mnemonic_and_no_terminal_is_a_sentence_not_a_traceback(
        self, instance: Path, monkeypatch, capsys
    ) -> None:
        # An agent runs this inside a task, where stdin is not a terminal.
        monkeypatch.delenv("LRD_MNEMONIC", raising=False)
        assert main(["vault", "init", "--data-path", str(instance / "data")]) == 0
        capsys.readouterr()

        assert main(["vault", "show", "--data-path", str(instance / "data")]) == 1
        assert "No mnemonic" in capsys.readouterr().err


def _mnemonic_from(text: str) -> str:
    """The words between the rules `vault init` prints them inside."""
    lines = [line.strip() for line in text.splitlines()]
    bars = [i for i, line in enumerate(lines) if set(line) == {"─"}]
    assert len(bars) >= 2, text
    return " ".join(" ".join(lines[bars[0] + 1 : bars[1]]).split())
