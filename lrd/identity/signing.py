"""SSH-based cryptographic signing.

Uses Ed25519 SSH keys for signing and verification.
"""

import subprocess
import tempfile
from pathlib import Path

from lrd.core.process import is_command_available


def generate_keypair(
    key_path: str | Path,
    comment: str = "lrd-agent",
) -> str:
    """Generate an Ed25519 SSH keypair.

    Args:
        key_path: Path for private key (public will be .pub).
        comment: Key comment.

    Returns:
        Public key string.

    Raises:
        RuntimeError: If ssh-keygen is not available.
    """
    if not is_command_available("ssh-keygen"):
        raise RuntimeError("ssh-keygen not found")

    key_path = Path(key_path)
    key_path.parent.mkdir(parents=True, exist_ok=True)

    # Remove existing keys
    key_path.unlink(missing_ok=True)
    Path(f"{key_path}.pub").unlink(missing_ok=True)

    result = subprocess.run(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-f",
            str(key_path),
            "-N",
            "",  # No passphrase
            "-C",
            comment,
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"ssh-keygen failed: {result.stderr}")

    # Read public key
    public_key_path = Path(f"{key_path}.pub")
    return public_key_path.read_text().strip()


def fingerprint(key_path: str | Path) -> str:
    """Get SHA256 fingerprint of an SSH key.

    Args:
        key_path: Path to private or public key.

    Returns:
        Fingerprint string (SHA256:...).
    """
    key_path = Path(key_path)

    # Use public key if available
    pub_path = Path(f"{key_path}.pub")
    if pub_path.exists():
        key_path = pub_path

    result = subprocess.run(
        ["ssh-keygen", "-lf", str(key_path)],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"ssh-keygen -l failed: {result.stderr}")

    # Output format: "256 SHA256:... comment (ED25519)"
    parts = result.stdout.strip().split()
    if len(parts) >= 2:
        return parts[1]  # SHA256:...

    return ""


def sign_data(
    data: bytes,
    key_path: str | Path,
    namespace: str = "lrd",
) -> bytes:
    """Sign data using SSH key.

    Args:
        data: Data to sign.
        key_path: Path to private key.
        namespace: SSH signature namespace.

    Returns:
        Signature bytes.

    Raises:
        RuntimeError: If signing fails.
    """
    key_path = Path(key_path)

    # Write data to temp file
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        data_path = Path(f.name)

    try:
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(key_path),
                "-n",
                namespace,
                str(data_path),
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            raise RuntimeError(f"ssh-keygen sign failed: {result.stderr}")

        # Read signature file
        sig_path = Path(f"{data_path}.sig")
        signature = sig_path.read_bytes()
        sig_path.unlink(missing_ok=True)

        return signature

    finally:
        data_path.unlink(missing_ok=True)


def verify_signature(
    data: bytes,
    signature: bytes,
    public_key: str,
    namespace: str = "lrd",
    principal: str = "lrd-agent",
) -> bool:
    """Verify an SSH signature.

    Args:
        data: Original data.
        signature: Signature to verify.
        public_key: Public key string.
        namespace: SSH signature namespace.
        principal: Expected signer principal.

    Returns:
        True if signature is valid.
    """
    # Create allowed signers file
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as f:
        f.write(f"{principal} {public_key}\n")
        allowed_path = Path(f.name)

    # Write data and signature to temp files
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        data_path = Path(f.name)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".sig") as f:
        f.write(signature)
        sig_path = Path(f.name)

    try:
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(allowed_path),
                "-n",
                namespace,
                "-I",
                principal,
                "-s",
                str(sig_path),
            ],
            input=data,
            capture_output=True,
        )

        return result.returncode == 0

    finally:
        allowed_path.unlink(missing_ok=True)
        data_path.unlink(missing_ok=True)
        sig_path.unlink(missing_ok=True)


def fingerprint_of_public_key(public_key: str) -> str:
    """Fingerprint of a public key given as a string, not a file.

    Federation reads a peer's key out of its published card and has to check
    it against the fingerprint the trust store knows — the binding that stops
    a valid signature from a *different* key being accepted. Computed the way
    ssh does (base64 of the SHA256 of the key blob) so no temp file or
    subprocess is needed.

    Args:
        public_key: An ``ssh-ed25519 AAAA... comment`` line.

    Returns:
        ``SHA256:...``, or empty when the key cannot be parsed.
    """
    import base64
    import hashlib

    parts = public_key.strip().split()
    if len(parts) < 2:
        return ""
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except Exception:
        return ""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).rstrip(b"=").decode()
    return f"SHA256:{digest}"


def signing_key(data_path: str | Path, agent_name: str) -> Path | None:
    """This instance's private key, whatever it happens to be called.

    `lrd create` writes ``<name>_ed25519``; the fleet used to look only for
    ``id_ed25519``, which nothing writes. The mismatch was silent and total: a
    normally-created instance published an *unsigned* card, every peer read it
    as unverified, and an unverified peer is one nothing is ever queued from —
    so fleet delegation did not work for any instance made the documented way.
    The fleet tests never caught it because the fixture writes `id_ed25519` by
    hand, building the world the code expected rather than the one `create`
    produces.

    Args:
        data_path: The instance's data directory.
        agent_name: The agent's name, which is what `create` names the key for.

    Returns:
        The key path, or None when this instance has no key to sign with.
    """
    keys = Path(data_path) / "private" / "keys"
    for name in (f"{agent_name}_ed25519", "id_ed25519"):
        candidate = keys / name
        if candidate.exists():
            return candidate
    return None
