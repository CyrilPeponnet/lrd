"""The identity key in the vault, so 24 words can bring an instance back.

An instance's identity is a random ed25519 key (`private/keys/<name>_ed25519`),
which never leaves the host and is never committed. The vault
(`private/secrets.sops.yaml`) is encrypted to an age key derived from the
vault mnemonic, and it *is* committed on `main`. So the identity key is kept
in the vault, and a host that has the instance repo and the 24 words can
rebuild the key file (docs/DESIGN.md, "Portability").
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

from lrd.core import git, instance_repo
from lrd.core.result import Result

SECTION = "identity"
FIELD = "ssh_key"


def vault_path(data_path: str | Path) -> Path:
    return Path(data_path) / "private" / "secrets.sops.yaml"


def key_path(data_path: str | Path, agent_name: str) -> Path:
    return Path(data_path) / "private" / "keys" / f"{agent_name}_ed25519"


def in_vault(data_path: str | Path) -> bool:
    """Whether the vault holds an identity key. No mnemonic needed: SOPS
    encrypts values, never keys, so the shape of the file is readable."""
    path = vault_path(data_path)
    if not path.exists():
        return False
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return False
    return bool((data.get(SECTION) or {}).get(FIELD))


def backup(data_path: str | Path, agent_name: str, mnemonic: str) -> Result[str]:
    """Put the identity key in the vault and commit the vault on `main`."""
    from lrd.core.vault import update_vault_secret

    key = key_path(data_path, agent_name)
    if not key.exists():
        return Result.fail(f"no identity key at {key}")
    try:
        update_vault_secret(vault_path(data_path), mnemonic, f"{SECTION}.{FIELD}", key.read_text())
    except (RuntimeError, FileNotFoundError) as error:
        return Result.fail(str(error))
    commit_vault(data_path, "vault: keep the identity key")
    return Result.ok(str(vault_path(data_path)))


def commit_vault(data_path: str | Path, message: str) -> None:
    """Commit the vault file alone on `main`, leaving any other edit unstaged."""
    home = instance_repo.root(data_path)
    path = vault_path(data_path)
    if home is None or not path.exists():
        return
    git._run_git("add", "--", str(path), cwd=home, check=False)
    git._run_git("commit", "-m", message, "--", str(path), cwd=home, check=False)


def restore(
    data_path: str | Path, agent_name: str, fingerprint: str, mnemonic: str
) -> Result[Path]:
    """Write the identity key back from the vault, checked against `fingerprint`."""
    from lrd.core.vault import decrypt_vault, derive_age_identity
    from lrd.identity.signing import fingerprint as fingerprint_of

    if not in_vault(data_path):
        return Result.fail("the vault holds no identity key")
    try:
        secrets = decrypt_vault(vault_path(data_path), derive_age_identity(mnemonic))
    except (RuntimeError, FileNotFoundError) as error:
        return Result.fail(f"could not open the vault: {error}")
    text = str((secrets.get(SECTION) or {}).get(FIELD) or "")
    if not text.strip():
        return Result.fail("the vault holds no identity key")

    key = key_path(data_path, agent_name)
    key.parent.mkdir(parents=True, exist_ok=True)
    key.touch(mode=0o600)
    key.chmod(0o600)
    key.write_text(text if text.endswith("\n") else text + "\n")
    public = subprocess.run(
        ["ssh-keygen", "-y", "-f", str(key)], capture_output=True, text=True, check=False
    )
    if public.returncode != 0:
        key.unlink()
        return Result.fail(f"the vault's identity key is not a key: {public.stderr.strip()}")
    key.with_name(key.name + ".pub").write_text(public.stdout)
    if fingerprint and fingerprint_of(key) != fingerprint:
        key.unlink()
        key.with_name(key.name + ".pub").unlink()
        return Result.fail("the vault's identity key is not this instance's (fingerprint differs)")
    return Result.ok(key)
