"""Layer 1: Identity — agent identity and signing.

Trust is not here. v0.4 carried a TOFU model with transitive chains in
`identity/trust.py`; v0.5 replaced it with two explicit mechanisms that
nothing infers on your behalf — `federation/bbs.TrustLevel` for who may
submit work, and `federation/membership` for a signed roster from a pinned
authority. The old module survived as re-exports nothing imported.
"""

from lrd.identity.agent import AgentIdentity, create_agent, load_agent, save_agent
from lrd.identity.signing import fingerprint, generate_keypair, sign_data, verify_signature

__all__ = [
    "AgentIdentity",
    "load_agent",
    "save_agent",
    "create_agent",
    "generate_keypair",
    "sign_data",
    "verify_signature",
    "fingerprint",
]
