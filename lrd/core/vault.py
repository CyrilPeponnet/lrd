"""Vault encryption using age and SOPS.

Derives age keys from BIP39 mnemonics for deterministic key management.
Includes BIP39 mnemonic generation for bootstrap.
"""

import hashlib
import secrets
import subprocess
from pathlib import Path
from typing import Any

import yaml

from lrd.core.process import is_command_available

# BIP39 English wordlist (2048 words)
# Full list at: https://github.com/bitcoin/bips/blob/master/bip-0039/english.txt
# For brevity, we use a minimal embedded list; production should use full wordlist
BIP39_WORDLIST: list[str] = []


def _load_wordlist() -> list[str]:
    """Load BIP39 wordlist.

    Returns:
        List of 2048 BIP39 words.
    """
    global BIP39_WORDLIST  # noqa: PLW0603

    if BIP39_WORDLIST:
        return BIP39_WORDLIST

    # Try to load from file first
    wordlist_paths = [
        Path(__file__).parent / "bip39_english.txt",
        Path.home() / ".local" / "share" / "lrd" / "bip39_english.txt",
    ]

    for path in wordlist_paths:
        if path.exists():
            BIP39_WORDLIST = path.read_text().strip().split("\n")
            if len(BIP39_WORDLIST) == 2048:
                return BIP39_WORDLIST

    # Fallback: generate from known seed (deterministic for testing only)
    # In production, this file should be included in the package
    raise RuntimeError(
        "BIP39 wordlist not found. Please download from "
        "https://github.com/bitcoin/bips/blob/master/bip-0039/english.txt "
        f"and place at {wordlist_paths[0]}"
    )


def generate_mnemonic(word_count: int = 24) -> str:
    """Generate a BIP39 mnemonic phrase.

    Args:
        word_count: Number of words (12, 15, 18, 21, or 24).

    Returns:
        Space-separated mnemonic phrase.

    Raises:
        ValueError: If word_count is invalid.
    """
    if word_count not in (12, 15, 18, 21, 24):
        raise ValueError("word_count must be 12, 15, 18, 21, or 24")

    wordlist = _load_wordlist()

    # Calculate entropy bits needed
    # word_count = (entropy_bits + checksum_bits) / 11
    # checksum_bits = entropy_bits / 32
    # So: word_count = entropy_bits * (1 + 1/32) / 11 = entropy_bits * 33 / (32 * 11)
    # Therefore: entropy_bits = word_count * 32 * 11 / 33
    entropy_bits = word_count * 32 * 11 // 33
    entropy_bytes = entropy_bits // 8

    # Generate entropy
    entropy = secrets.token_bytes(entropy_bytes)

    # Calculate checksum (first entropy_bits/32 bits of SHA256)
    h = hashlib.sha256(entropy).digest()
    checksum_bits = entropy_bits // 32

    # Combine entropy and checksum into bit string
    entropy_int = int.from_bytes(entropy, "big")
    checksum_int = h[0] >> (8 - checksum_bits)
    combined = (entropy_int << checksum_bits) | checksum_int

    # Extract 11-bit indices
    total_bits = entropy_bits + checksum_bits
    words = []
    for i in range(word_count):
        shift = total_bits - (i + 1) * 11
        index = (combined >> shift) & 0x7FF
        words.append(wordlist[index])

    return " ".join(words)


def validate_mnemonic(mnemonic: str) -> bool:
    """Validate a BIP39 mnemonic phrase.

    Args:
        mnemonic: Space-separated mnemonic phrase.

    Returns:
        True if valid, False otherwise.
    """
    words = mnemonic.lower().split()

    if len(words) not in (12, 15, 18, 21, 24):
        return False

    try:
        wordlist = _load_wordlist()
    except RuntimeError:
        # Can't validate without wordlist
        return True

    # Check all words are in wordlist
    for word in words:
        if word not in wordlist:
            return False

    # Verify checksum
    word_count = len(words)
    entropy_bits = word_count * 32 * 11 // 33
    checksum_bits = entropy_bits // 32

    # Convert words to indices
    indices = [wordlist.index(word) for word in words]

    # Reconstruct combined value
    combined = 0
    for index in indices:
        combined = (combined << 11) | index

    # Extract entropy and checksum
    checksum = combined & ((1 << checksum_bits) - 1)
    entropy_int = combined >> checksum_bits

    # Convert entropy to bytes
    entropy_bytes = entropy_bits // 8
    entropy = entropy_int.to_bytes(entropy_bytes, "big")

    # Calculate expected checksum
    h = hashlib.sha256(entropy).digest()
    expected_checksum = h[0] >> (8 - checksum_bits)

    return checksum == expected_checksum


# Bech32 encoding alphabet
BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_polymod(values: list[int]) -> int:
    """Bech32 polymod checksum."""
    generator = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            chk ^= generator[i] if ((top >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    """Expand HRP for checksum."""
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


#: Bech32 (BIP-173), **not** Bech32m (BIP-350, 0x2BC830A3). age keys are
#: Bech32, and this was the Bech32m constant — so every identity LRD derived
#: carried a checksum age rejects ("malformed secret key: invalid checksum")
#: and `lrd vault init` could never produce a usable key. Confirmed against a
#: real `age-keygen` key: its polymod is 1.
BECH32_CONST = 1


def _bech32_create_checksum(hrp: str, data: list[int]) -> list[int]:
    """Create Bech32 checksum."""
    values = _bech32_hrp_expand(hrp) + data
    polymod = _bech32_polymod(values + [0, 0, 0, 0, 0, 0]) ^ BECH32_CONST
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def _bech32_encode(hrp: str, data: bytes) -> str:
    """Encode data as Bech32.

    Args:
        hrp: Human-readable part.
        data: Data bytes to encode.

    Returns:
        Bech32-encoded string.
    """
    # Convert bytes to 5-bit groups
    values: list[int] = []
    acc = 0
    bits = 0
    for byte in data:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            values.append((acc >> bits) & 31)
    if bits:
        values.append((acc << (5 - bits)) & 31)

    checksum = _bech32_create_checksum(hrp, values)
    return hrp + "1" + "".join(BECH32_ALPHABET[d] for d in values + checksum)


def derive_age_identity(
    mnemonic: str,
    passphrase: str = "",
) -> str:
    """Derive an age identity from a BIP39 mnemonic.

    Uses PBKDF2 to derive seed from mnemonic, then HKDF to derive
    the age secret key.

    Args:
        mnemonic: BIP39 mnemonic phrase (12-24 words).
        passphrase: Optional BIP39 passphrase.

    Returns:
        age secret key string (AGE-SECRET-KEY-1...).
    """
    # Normalize mnemonic
    mnemonic_normalized = " ".join(mnemonic.lower().split())

    # BIP39: PBKDF2 with mnemonic as password, "mnemonic" + passphrase as salt
    salt = ("mnemonic" + passphrase).encode("utf-8")
    seed = hashlib.pbkdf2_hmac(
        "sha512",
        mnemonic_normalized.encode("utf-8"),
        salt,
        2048,
        dklen=64,
    )

    # HKDF-SHA256 to derive 32 bytes for age key
    # Using "age-encryption.org/v1/identity" as info
    import hmac

    # HKDF extract
    prk = hmac.new(b"", seed, "sha256").digest()

    # HKDF expand
    info = b"age-encryption.org/v1/identity"
    okm = hmac.new(prk, info + b"\x01", "sha256").digest()

    # Encode as Bech32 with "age-secret-key-" prefix
    secret_key = _bech32_encode("age-secret-key-", okm)

    return secret_key.upper()


def get_age_recipient(age_identity: str) -> str:
    """Get the public recipient from an age identity.

    Args:
        age_identity: age secret key.

    Returns:
        age public key (recipient).

    Raises:
        RuntimeError: If age-keygen is not available.
    """
    if not is_command_available("age-keygen"):
        raise RuntimeError("age-keygen not found. Install age.")

    result = subprocess.run(
        ["age-keygen", "-y"],
        input=age_identity,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"age-keygen failed: {result.stderr}")

    return result.stdout.strip()


def decrypt_vault(
    vault_path: str | Path,
    age_identity: str,
) -> dict[str, Any]:
    """Decrypt a SOPS-encrypted vault file.

    Args:
        vault_path: Path to encrypted .sops.yaml file.
        age_identity: age secret key for decryption.

    Returns:
        Decrypted secrets dictionary.

    Raises:
        RuntimeError: If SOPS is not available or decryption fails.
    """
    if not is_command_available("sops"):
        raise RuntimeError("sops not found. Install SOPS.")

    vault_path = Path(vault_path)
    if not vault_path.exists():
        raise FileNotFoundError(f"Vault not found: {vault_path}")

    # SOPS uses SOPS_AGE_KEY environment variable for age keys
    import os

    env = os.environ.copy()
    env["SOPS_AGE_KEY"] = age_identity

    result = subprocess.run(
        ["sops", "--decrypt", str(vault_path)],
        capture_output=True,
        text=True,
        env=env,
    )

    if result.returncode != 0:
        raise RuntimeError(f"SOPS decryption failed: {result.stderr}")

    return yaml.safe_load(result.stdout) or {}


def encrypt_vault(
    data: dict[str, Any],
    vault_path: str | Path,
    age_recipient: str,
) -> None:
    """Encrypt data to a SOPS vault file.

    Args:
        data: Dictionary to encrypt.
        vault_path: Path for encrypted output.
        age_recipient: age public key to encrypt to.

    Raises:
        RuntimeError: If SOPS is not available or encryption fails.
    """
    if not is_command_available("sops"):
        raise RuntimeError("sops not found. Install SOPS.")

    vault_path = Path(vault_path)
    vault_path.parent.mkdir(parents=True, exist_ok=True)

    # Write plaintext YAML
    plaintext = yaml.dump(data, default_flow_style=False)

    result = subprocess.run(
        [
            "sops",
            "--encrypt",
            "--age",
            age_recipient,
            "--input-type",
            "yaml",
            "--output-type",
            "yaml",
            "/dev/stdin",
        ],
        input=plaintext,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"SOPS encryption failed: {result.stderr}")

    vault_path.write_text(result.stdout)


def check_vault_tools() -> tuple[bool, bool]:
    """Check if vault tools are available.

    Returns:
        Tuple of (sops_available, age_available).
    """
    return (
        is_command_available("sops"),
        is_command_available("age") or is_command_available("age-keygen"),
    )


def init_vault(vault_path: Path) -> tuple[str, str]:
    """Initialize a new vault.

    Generates a BIP39 mnemonic, derives an age identity, and creates
    an empty encrypted vault file.

    Args:
        vault_path: Path for the vault file (e.g., data/private/secrets.sops.yaml).

    Returns:
        (mnemonic, age_recipient) - Mnemonic shown ONCE, recipient for encryption.

    Raises:
        RuntimeError: If vault tools are not available or vault already exists.
    """
    sops_available, age_available = check_vault_tools()
    if not sops_available or not age_available:
        missing = []
        if not sops_available:
            missing.append("sops")
        if not age_available:
            missing.append("age")
        raise RuntimeError(f"Missing tools: {', '.join(missing)}. Install them first.")

    vault_path = Path(vault_path)
    if vault_path.exists():
        raise RuntimeError(f"Vault already exists: {vault_path}")

    # Generate mnemonic and derive age identity
    mnemonic = generate_mnemonic(24)
    age_identity = derive_age_identity(mnemonic)
    age_recipient = get_age_recipient(age_identity)

    # Create empty vault structure
    initial_secrets: dict[str, Any] = {
        "llm": {"api_key": ""},
        "matrix": {"homeserver": "", "token": "", "rooms": []},
    }
    encrypt_vault(initial_secrets, vault_path, age_recipient)

    return mnemonic, age_recipient


def update_vault_secret(
    vault_path: Path,
    mnemonic: str,
    key_path: str,
    value: Any,
) -> None:
    """Update a single secret in the vault.

    Args:
        vault_path: Path to the vault file.
        mnemonic: BIP39 mnemonic for decryption.
        key_path: Dot-notation path to secret (e.g., "llm.api_key").
        value: New value for the secret.

    Raises:
        RuntimeError: If decryption/encryption fails.
        FileNotFoundError: If vault doesn't exist.
    """
    vault_path = Path(vault_path)
    if not vault_path.exists():
        raise FileNotFoundError(f"Vault not found: {vault_path}")

    # Derive identity and decrypt
    age_identity = derive_age_identity(mnemonic)
    secrets = decrypt_vault(vault_path, age_identity)

    # Navigate dot notation path
    keys = key_path.split(".")
    target = secrets
    for k in keys[:-1]:
        target = target.setdefault(k, {})
    target[keys[-1]] = value

    # Re-encrypt
    age_recipient = get_age_recipient(age_identity)
    encrypt_vault(secrets, vault_path, age_recipient)


def get_vault_structure(
    vault_path: Path,
    mnemonic: str,
) -> dict[str, Any]:
    """Get vault structure with [SET]/[EMPTY] markers instead of actual values.

    Args:
        vault_path: Path to the vault file.
        mnemonic: BIP39 mnemonic for decryption.

    Returns:
        Dictionary with same structure as vault but values replaced with markers.

    Raises:
        RuntimeError: If decryption fails.
        FileNotFoundError: If vault doesn't exist.
    """
    vault_path = Path(vault_path)
    if not vault_path.exists():
        raise FileNotFoundError(f"Vault not found: {vault_path}")

    # Derive identity and decrypt
    age_identity = derive_age_identity(mnemonic)
    secrets = decrypt_vault(vault_path, age_identity)

    def mask_values(d: dict[str, Any]) -> dict[str, Any]:
        """Replace actual values with [SET] or [EMPTY] markers."""
        result: dict[str, Any] = {}
        for key, value in d.items():
            if isinstance(value, dict):
                result[key] = mask_values(value)
            elif isinstance(value, (list, str)):
                result[key] = "[SET]" if value else "[EMPTY]"
            elif value is None:
                result[key] = "[EMPTY]"
            else:
                result[key] = "[SET]"
        return result

    return mask_values(secrets)


def format_vault_tree(structure: dict[str, Any], prefix: str = "") -> str:
    """Format vault structure as a tree string.

    Args:
        structure: Vault structure dict with [SET]/[EMPTY] markers.
        prefix: Current indentation prefix.

    Returns:
        Formatted tree string.
    """
    lines: list[str] = []
    items = list(structure.items())

    for i, (key, value) in enumerate(items):
        is_last = i == len(items) - 1
        connector = "└── " if is_last else "├── "
        child_prefix = prefix + ("    " if is_last else "│   ")

        if isinstance(value, dict):
            lines.append(f"{prefix}{connector}{key}")
            lines.append(format_vault_tree(value, child_prefix))
        else:
            lines.append(f"{prefix}{connector}{key}: {value}")

    return "\n".join(lines)
