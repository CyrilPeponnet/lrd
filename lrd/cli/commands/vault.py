"""`lrd vault` — secrets, encrypted at rest with age/SOPS.

The mnemonic is the key: `init` generates it, and losing it loses the vault.
`export` is the escape hatch for moving secrets to another instance.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err

group("vault", help="Manage encrypted secrets vault")


def _mnemonic() -> str | None:
    """The vault mnemonic, from the environment or a prompt.

    Returns None when there is no way to get one, rather than letting
    `getpass` raise. These commands are run from inside tasks, where stdin is
    not a terminal — and a bare `EOFError` traceback is the worst of both
    answers: it looks like a crash and it does not say what to do.
    """
    import getpass
    import sys

    if mnemonic := os.environ.get("LRD_MNEMONIC", ""):
        return mnemonic
    if not sys.stdin.isatty():
        err("No mnemonic. Set LRD_MNEMONIC, or run this where you can type it.")
        return None
    try:
        return str(getpass.getpass("Enter mnemonic: "))
    except (EOFError, KeyboardInterrupt):
        err("No mnemonic given.")
        return None


@command(
    "vault export",
    operator_only=True,
    help="Export decrypted vault (for debugging)",
)
def cmd_vault_export(args: argparse.Namespace) -> int:
    """Export vault contents (decrypted) for debugging.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import yaml

    from lrd.core.vault import decrypt_vault, derive_age_identity, validate_mnemonic

    vault_path = Path(args.data_path) / "private" / "secrets.sops.yaml"

    if not vault_path.exists():
        err(f"Vault not found: {vault_path}")
        return 1

    mnemonic = _mnemonic()
    if mnemonic is None:
        return 1

    if not validate_mnemonic(mnemonic):
        err("Invalid mnemonic")
        return 1

    try:
        age_identity = derive_age_identity(mnemonic)
        secrets = decrypt_vault(vault_path, age_identity)
        print("# WARNING: Decrypted secrets - do not share!")
        print(yaml.dump(secrets, default_flow_style=False))
    except Exception as e:
        err(f"{e}")
        return 1

    return 0


@command(
    "vault init",
    operator_only=True,
    help="Initialize a new vault",
)
def cmd_vault_init(args: argparse.Namespace) -> int:
    """Initialize a new vault.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.vault import check_vault_tools, init_vault

    # Check prerequisites
    sops_available, age_available = check_vault_tools()
    if not sops_available or not age_available:
        err("Missing required tools.")
        if not sops_available:
            err("  - sops not found. Install: https://github.com/getsops/sops")
        if not age_available:
            err("  - age not found. Install: https://github.com/FiloSottile/age")
        return 1

    vault_path = Path(args.data_path) / "private" / "secrets.sops.yaml"

    if vault_path.exists():
        err(f"Vault already exists at {vault_path}")
        print("Use 'lrd vault set' to update secrets.")
        return 1

    print("Generating vault...")
    print()

    try:
        mnemonic, _recipient = init_vault(vault_path)
    except Exception as e:
        err(f"{e}")
        return 1

    # Display mnemonic with warning
    print("\u26a0\ufe0f  SAVE THIS MNEMONIC - IT WILL NOT BE SHOWN AGAIN:")
    print("\u2500" * 52)
    words = mnemonic.split()
    # Display in 3 rows of 8 words
    for i in range(0, len(words), 8):
        print(" ".join(words[i : i + 8]))
    print("\u2500" * 52)
    print()
    print(f"Vault created: {vault_path}")
    _keep_identity(Path(args.data_path), mnemonic)
    print()
    print("Next steps:")
    print("  1. Store the mnemonic securely (password manager, paper backup)")
    print("  2. Set LRD_MNEMONIC environment variable or enter when prompted")
    print("  3. Run: lrd vault set llm.api_key <your-api-key>")

    return 0


def _keep_identity(data_path: Path, mnemonic: str) -> bool:
    """Put the identity key in the vault, saying what happened either way."""
    from lrd.identity.agent import load_agent
    from lrd.identity.keyring import backup

    try:
        name = load_agent(data_path / "agent.md").name
    except Exception as error:
        err(f"Could not read the agent's name, so its identity key is not in the vault: {error}")
        return False
    result = backup(data_path, name, mnemonic)
    if not result.success:
        err(f"Identity key not kept in the vault: {result.error}")
        return False
    print("Identity key kept in the vault: `lrd clone` restores it from the mnemonic.")
    return True


@command(
    "vault keep-identity",
    operator_only=True,
    help="Keep this instance's identity key in the vault, so a clone can restore it",
)
def cmd_vault_keep_identity(args: argparse.Namespace) -> int:
    from lrd.core.vault import validate_mnemonic

    if not (Path(args.data_path) / "private" / "secrets.sops.yaml").exists():
        err("No vault. Run 'lrd vault init' first; it keeps the identity key itself.")
        return 1
    mnemonic = _mnemonic()
    if mnemonic is None:
        return 1
    if not validate_mnemonic(mnemonic):
        err("Invalid mnemonic")
        return 1
    return 0 if _keep_identity(Path(args.data_path), mnemonic) else 1


@command(
    "vault restore-identity",
    operator_only=True,
    help="Write the identity key back from the vault (after `lrd clone`)",
)
def cmd_vault_restore_identity(args: argparse.Namespace) -> int:
    from lrd.core.vault import validate_mnemonic
    from lrd.identity.agent import load_agent
    from lrd.identity.keyring import restore

    data_path = Path(args.data_path)
    agent = load_agent(data_path / "agent.md")
    mnemonic = _mnemonic()
    if mnemonic is None:
        return 1
    if not validate_mnemonic(mnemonic):
        err("Invalid mnemonic")
        return 1
    result = restore(data_path, agent.name, agent.fingerprint, mnemonic)
    if not result.success:
        err(f"Identity key not restored: {result.error}")
        return 1
    print(f"Identity key restored: {result.value}")
    return 0


@command(
    "vault set",
    operator_only=True,
    help="Set a secret (dot notation: llm.api_key)",
    args=[
        arg("key", help="Secret key path (e.g., llm.api_key)"),
        arg("value", help="Secret value"),
    ],
)
def cmd_vault_set(args: argparse.Namespace) -> int:
    """Set a secret in the vault.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.vault import update_vault_secret, validate_mnemonic

    vault_path = Path(args.data_path) / "private" / "secrets.sops.yaml"

    if not vault_path.exists():
        err(f"Vault not found at {vault_path}")
        print("Run 'lrd vault init' first.")
        return 1

    mnemonic = _mnemonic()
    if mnemonic is None:
        return 1

    if not validate_mnemonic(mnemonic):
        err("Invalid mnemonic")
        return 1

    key_path = args.key
    value = args.value

    try:
        update_vault_secret(vault_path, mnemonic, key_path, value)
        print(f"Secret updated: {key_path}")
        from lrd.identity.keyring import commit_vault

        commit_vault(args.data_path, f"vault: set {key_path}")
    except Exception as e:
        err(f"{e}")
        return 1

    return 0


@command(
    "vault show",
    operator_only=True,
    help="Show vault structure (keys only)",
)
def cmd_vault_show(args: argparse.Namespace) -> int:
    """Show vault structure (keys only, not values).

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.vault import format_vault_tree, get_vault_structure, validate_mnemonic

    vault_path = Path(args.data_path) / "private" / "secrets.sops.yaml"

    if not vault_path.exists():
        err(f"Vault not found: {vault_path}")
        print("Run 'lrd vault init' to create one.")
        return 1

    mnemonic = _mnemonic()
    if mnemonic is None:
        return 1

    if not validate_mnemonic(mnemonic):
        err("Invalid mnemonic")
        return 1

    try:
        structure = get_vault_structure(vault_path, mnemonic)
        print(f"Vault: {vault_path}")
        print(format_vault_tree(structure))
    except Exception as e:
        err(f"{e}")
        return 1

    return 0
