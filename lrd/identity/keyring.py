"""The identity key in the vault, so 24 words can bring an instance back.

An instance's identity is a random ed25519 key (`private/keys/<name>_ed25519`),
which never leaves the host and is never committed. The vault
(`private/secrets.sops.yaml`) is encrypted to an age key derived from the
vault mnemonic, and it *is* committed on `main`. So the identity key is kept
in the vault, and a host that has the instance repo and the 24 words can
rebuild the key file (docs/DESIGN.md, "Portability").
"""

from __future__ import annotations

import os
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
    from lrd.identity.signing import fingerprint_of_public_key

    if not in_vault(data_path):
        return Result.fail("the vault holds no identity key")
    try:
        secrets = decrypt_vault(vault_path(data_path), derive_age_identity(mnemonic))
    except (RuntimeError, FileNotFoundError) as error:
        return Result.fail(f"could not open the vault: {error}")
    text = str((secrets.get(SECTION) or {}).get(FIELD) or "")
    if not text.strip():
        return Result.fail("the vault holds no identity key")

    # Verified in a file of its own first: the vault may hold a stale key,
    # and a working one on disk must never be overwritten by it.
    key = key_path(data_path, agent_name)
    key.parent.mkdir(parents=True, exist_ok=True)
    candidate = key.with_name(f".{key.name}.restoring")
    candidate.unlink(missing_ok=True)
    descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")
    try:
        public = _public_of(candidate)
        if public is None:
            return Result.fail("the vault's identity key is not a key")
        restored = fingerprint_of_public_key(public)
        if fingerprint and restored != fingerprint:
            return Result.fail(
                "the vault's identity key is not this instance's (fingerprint differs)"
            )
        if key.exists():
            # The private key's own fingerprint, never its `.pub`'s: a `.pub`
            # left beside some other key would report a restore that did not
            # happen.
            existing = _public_of(key)
            if existing is not None and fingerprint_of_public_key(existing) == restored:
                return Result.ok(key)
            what = "a different key" if existing is not None else "a file that is not a key"
            return Result.fail(f"{what} is already at {key}; move it away first if it is wrong")
        candidate.replace(key)
        key.with_name(key.name + ".pub").write_text(public)
        return Result.ok(key)
    finally:
        candidate.unlink(missing_ok=True)


def _public_of(private: Path) -> str | None:
    """The public half of a private key file, or None if it is not one."""
    derived = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(private)],
        capture_output=True,
        text=True,
        check=False,
    )
    return derived.stdout if derived.returncode == 0 and derived.stdout.strip() else None
