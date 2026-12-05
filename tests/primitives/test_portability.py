"""What moving an instance needs: config split, daemon lock, identity in the vault."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lrd.core.config import load_config
from lrd.core.process import daemon_lock, daemon_pid


class TestConfigSplit:
    def test_local_overrides_merge_over_the_shared_file(self, tmp_path: Path) -> None:
        (tmp_path / "config.yaml").write_text(
            "daemon:\n  executor: pi\n  target_repo: /old/host\n  connectors: {fleet: {remote: r}}\n"
        )
        (tmp_path / "config.local.yaml").write_text("daemon:\n  target_repo: /here\n")

        daemon = load_config(tmp_path / "config.yaml")["daemon"]

        assert daemon == {
            "executor": "pi",
            "target_repo": "/here",
            "connectors": {"fleet": {"remote": "r"}},
        }

    def test_without_a_local_file_nothing_changes(self, tmp_path: Path) -> None:
        (tmp_path / "config.yaml").write_text("a: 1\n")
        assert load_config(tmp_path / "config.yaml") == {"a": 1}


class TestDaemonLock:
    def test_a_second_claimant_does_not_erase_the_running_daemon_s_pid(
        self, tmp_path: Path
    ) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        first = AgentDaemon(tmp_path, DaemonConfig())._claim_data_path()
        assert first is not None
        assert AgentDaemon(tmp_path, DaemonConfig())._claim_data_path() is None

        assert daemon_pid(tmp_path) == os.getpid()
        first.close()
        assert daemon_pid(tmp_path) is None

    def test_no_lock_file_is_no_daemon(self, tmp_path: Path) -> None:
        assert daemon_pid(tmp_path) is None

    def test_a_stale_lock_file_is_no_daemon(self, tmp_path: Path) -> None:
        daemon_lock(tmp_path).parent.mkdir(parents=True)
        daemon_lock(tmp_path).write_text("12345\n")
        assert daemon_pid(tmp_path) is None


needs_vault_tools = pytest.mark.skipif(
    not (shutil.which("sops") and shutil.which("age")), reason="sops and age are needed"
)


@needs_vault_tools
class TestIdentityInTheVault:
    def _instance(self, tmp_path: Path) -> tuple[Path, str, str]:
        from lrd.core.vault import init_vault
        from lrd.identity.signing import fingerprint, generate_keypair

        data = tmp_path / "data"
        keys = data / "private" / "keys"
        keys.mkdir(parents=True)
        generate_keypair(keys / "a-01_ed25519")
        mnemonic, _ = init_vault(data / "private" / "secrets.sops.yaml")
        return data, mnemonic, fingerprint(keys / "a-01_ed25519")

    def test_a_kept_key_comes_back_from_the_words_alone(self, tmp_path: Path) -> None:
        from lrd.identity import keyring

        data, mnemonic, print_ = self._instance(tmp_path)
        assert not keyring.in_vault(data)
        assert keyring.backup(data, "a-01", mnemonic).success
        assert keyring.in_vault(data)

        key = keyring.key_path(data, "a-01")
        original = key.read_text()
        key.unlink()
        key.with_name(key.name + ".pub").unlink()

        restored = keyring.restore(data, "a-01", print_, mnemonic)

        assert restored.success, restored.error
        assert key.read_text() == original
        assert oct(key.stat().st_mode & 0o777) == "0o600"

    def test_another_instance_s_fingerprint_is_refused(self, tmp_path: Path) -> None:
        from lrd.identity import keyring

        data, mnemonic, _ = self._instance(tmp_path)
        keyring.backup(data, "a-01", mnemonic)
        keyring.key_path(data, "a-01").unlink()

        result = keyring.restore(data, "a-01", "SHA256:not-this-one", mnemonic)

        assert not result.success and not keyring.key_path(data, "a-01").exists()

    def test_a_stale_vault_key_never_replaces_a_working_one(self, tmp_path: Path) -> None:
        from lrd.identity import keyring
        from lrd.identity.signing import generate_keypair

        data, mnemonic, _ = self._instance(tmp_path)
        keyring.backup(data, "a-01", mnemonic)  # the vault now holds this key...
        key = keyring.key_path(data, "a-01")
        key.unlink()
        key.with_name(key.name + ".pub").unlink()
        generate_keypair(key)  # ...and the host has since rotated to another
        working = key.read_text()

        result = keyring.restore(data, "a-01", "", mnemonic)

        assert not result.success
        assert key.read_text() == working

    def test_a_pub_beside_another_key_does_not_pass_for_it(self, tmp_path: Path) -> None:
        """Catches: the fingerprint read from the `.pub`, so a matching `.pub`
        beside a different private key reported a restore that never happened."""
        from lrd.identity import keyring
        from lrd.identity.signing import generate_keypair

        data, mnemonic, print_ = self._instance(tmp_path)
        keyring.backup(data, "a-01", mnemonic)
        key = keyring.key_path(data, "a-01")
        pub = key.with_name(key.name + ".pub").read_text()
        key.unlink()
        key.with_name(key.name + ".pub").unlink()
        generate_keypair(key)
        key.with_name(key.name + ".pub").write_text(pub)  # the right .pub, wrong key

        result = keyring.restore(data, "a-01", print_, mnemonic)

        assert not result.success

    def test_a_corrupt_key_on_disk_is_reported_not_raised(self, tmp_path: Path) -> None:
        from lrd.identity import keyring

        data, mnemonic, print_ = self._instance(tmp_path)
        keyring.backup(data, "a-01", mnemonic)
        key = keyring.key_path(data, "a-01")
        key.with_name(key.name + ".pub").unlink()
        key.write_text("not a key\n")

        result = keyring.restore(data, "a-01", print_, mnemonic)

        assert not result.success and "not a key" in (result.error or "")
        assert key.read_text() == "not a key\n"

    def test_wrong_words_open_nothing(self, tmp_path: Path) -> None:
        from lrd.core.vault import generate_mnemonic
        from lrd.identity import keyring

        data, mnemonic, print_ = self._instance(tmp_path)
        keyring.backup(data, "a-01", mnemonic)
        keyring.key_path(data, "a-01").unlink()

        assert not keyring.restore(data, "a-01", print_, generate_mnemonic(24)).success


class TestUnpushed:
    def test_names_the_branches_the_remote_lacks(self, tmp_path: Path) -> None:
        from lrd.core import instance_remote

        def git(cwd: Path, *args: str) -> None:
            subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

        home = tmp_path / "home"
        home.mkdir()
        git(home, "init", "-q", "-b", "main")
        git(
            home,
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=a",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        )
        git(home, "branch", "memory")
        remote = tmp_path / "r.git"
        git(tmp_path, "init", "-q", "--bare", str(remote))
        git(home, "push", "-q", str(remote), "main")

        assert instance_remote.unpushed(home, str(remote)).value == ["memory"]


class TestClone:
    def test_a_failed_clone_leaves_nothing_behind_and_can_be_retried(self, tmp_path: Path) -> None:
        """Catches: a half-made directory that makes every retry fail with "not empty"."""
        from lrd.capabilities.portability import clone_instance

        remote = tmp_path / "plain.git"
        work = tmp_path / "plain"
        work.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
        (work / "data").mkdir()
        (work / "data" / "agent.md").write_text("---\nname: a-01\n---\n")
        subprocess.run(["git", "add", "-A"], cwd=work, check=True)
        subprocess.run(
            ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"],
            cwd=work,
            check=True,
        )
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(remote)], check=True)
        target = tmp_path / "here"

        result = clone_instance(str(remote), target, None)

        assert not result.success  # no memory or state branch: not an instance remote
        assert not target.exists()
