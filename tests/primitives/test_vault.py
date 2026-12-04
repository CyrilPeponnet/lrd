"""Tests for vault module."""

from lrd.core.vault import (
    derive_age_identity,
)


class TestDeriveAgeIdentity:
    """Tests for mnemonic to age key derivation."""

    def test_derives_valid_age_key(self, test_mnemonic: str) -> None:
        """Test that derivation produces a valid age key format."""
        identity = derive_age_identity(test_mnemonic)

        assert identity.startswith("AGE-SECRET-KEY-1")
        # Age keys are ~74 characters
        assert len(identity) > 50

    def test_deterministic_derivation(self, test_mnemonic: str) -> None:
        """Test that derivation is deterministic."""
        identity1 = derive_age_identity(test_mnemonic)
        identity2 = derive_age_identity(test_mnemonic)

        assert identity1 == identity2

    def test_passphrase_changes_key(self, test_mnemonic: str) -> None:
        """Test that passphrase produces different key."""
        identity1 = derive_age_identity(test_mnemonic, passphrase="")
        identity2 = derive_age_identity(test_mnemonic, passphrase="TREZOR")

        assert identity1 != identity2

    def test_different_mnemonic_different_key(self) -> None:
        """Test that different mnemonics produce different keys."""
        mnemonic1 = "abandon " * 11 + "about"
        mnemonic2 = "abandon " * 11 + "above"

        identity1 = derive_age_identity(mnemonic1)
        identity2 = derive_age_identity(mnemonic2)

        assert identity1 != identity2

    def test_24_word_mnemonic(self, test_mnemonic_24: str) -> None:
        """Test derivation with 24-word mnemonic."""
        identity = derive_age_identity(test_mnemonic_24)

        assert identity.startswith("AGE-SECRET-KEY-1")
        assert len(identity) > 50
