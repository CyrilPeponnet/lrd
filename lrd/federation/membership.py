"""Who belongs to the fleet, and on whose authority.

Pairwise trust does not scale: N agents means N² decisions by hand. Two
mechanisms grow trust without one, and neither is transitive trust — no agent
ever inherits another agent's *opinion*:

- **Lineage.** The agent that created me, and the agents I created. Verified
  from *my own* `lineage.yaml`, which records their fingerprints at creation —
  never from what a peer claims about itself. Depth 1 only: a sibling is a
  stranger until the roster or a human says otherwise, because trusting one
  would mean trusting my parent's judgement about a third party.
- **Roster.** One membership document, signed by the fleet's authority and
  published in the authority's own ref. Members honour it only if they pinned
  that authority's fingerprint, so one edit admits an agent to the whole
  fleet while no agent can promote itself.

Resolution is explicit-first: whatever a local operator set with
`lrd bbs trust` wins, a denial included. Then the roster, then lineage. A
fingerprint that disagrees with the record is refused at every level.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.federation.bbs import TrustLevel

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS
    from lrd.federation.fleet import Peer

ROSTER_FILE = "roster.json"
ROSTER_SIG = "roster.sig"

# Levels a roster or lineage rule may grant. NONE is a local decision only:
# an authority can withhold membership, but revocation of an agent already
# trusted locally stays with the operator who trusted it.
GRANTABLE = (TrustLevel.TRUSTED, TrustLevel.DELEGATED)


@dataclass
class RosterEntry:
    """One member of the fleet."""

    agent_id: str
    fingerprint: str
    level: str = TrustLevel.TRUSTED.value
    note: str = ""

    def trust_level(self) -> TrustLevel:
        try:
            level = TrustLevel(self.level)
        except ValueError:
            return TrustLevel.NONE
        return level if level in GRANTABLE else TrustLevel.NONE


@dataclass
class Roster:
    """Fleet membership as published by an authority."""

    authority: str = ""
    issued_at: str = ""
    members: dict[str, RosterEntry] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "authority": self.authority,
            "issued_at": self.issued_at,
            "members": [
                {
                    "agent_id": m.agent_id,
                    "fingerprint": m.fingerprint,
                    "level": m.level,
                    "note": m.note,
                }
                for m in sorted(self.members.values(), key=lambda m: m.agent_id)
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Roster:
        members = {}
        for raw in data.get("members") or []:
            if not isinstance(raw, dict) or not raw.get("agent_id"):
                continue
            entry = RosterEntry(
                agent_id=str(raw["agent_id"]),
                fingerprint=str(raw.get("fingerprint", "")),
                level=str(raw.get("level", TrustLevel.TRUSTED.value)),
                note=str(raw.get("note", "")),
            )
            members[entry.agent_id] = entry
        return cls(
            authority=str(data.get("authority", "")),
            issued_at=str(data.get("issued_at", "")),
            members=members,
        )

    def json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    def stamp(self) -> None:
        self.issued_at = datetime.now(UTC).isoformat()

    def level_for(self, agent_id: str, fingerprint: str) -> TrustLevel:
        """What this roster grants an agent — nothing if the key disagrees."""
        entry = self.members.get(agent_id)
        if entry is None or (entry.fingerprint and entry.fingerprint != fingerprint):
            return TrustLevel.NONE
        return entry.trust_level()


def read_roster(peer: Peer, authority_fingerprint: str = "") -> Roster | None:
    """Read a roster from the authority's ref, if it is genuinely theirs.

    Three things must hold: the authority's card verifies, its key is the one
    we pinned, and the roster carries a valid signature by that key. The
    roster needs its own signature because `card.sig` covers only the card —
    someone with write access to the remote but no key could otherwise swap
    the roster and leave the card intact.

    Args:
        peer: The peer claiming to be the authority.
        authority_fingerprint: Pinned fingerprint; skipped when empty, which
            leaves the roster only as trustworthy as the remote.

    Returns:
        The roster, or None when anything fails to check out.
    """
    from lrd.identity.signing import verify_signature

    if not peer.verified or not peer.roster or not peer.roster_sig:
        return None
    if authority_fingerprint and peer.fingerprint != authority_fingerprint:
        return None
    try:
        if not verify_signature(peer.roster.encode(), peer.roster_sig.encode(), peer.public_key):
            return None
        return Roster.from_dict(json.loads(peer.roster))
    except Exception:
        return None


def lineage_kin(data_path: str | Path) -> dict[str, str]:
    """Agents this instance is directly related to, as id → fingerprint.

    Read from our own records: the parent that created us and the children we
    created. A peer's claim about its own lineage is not evidence.
    """
    from lrd.capabilities.lineage import load_lineage

    root = Path(data_path).parent
    lineage = load_lineage(root / "lineage.yaml")
    if lineage is None:
        return {}

    kin: dict[str, str] = {}
    if lineage.parent and lineage.parent.name and lineage.parent.fingerprint:
        kin[lineage.parent.name] = lineage.parent.fingerprint
    for child in lineage.children:
        if child.name and child.fingerprint:
            kin[child.name] = child.fingerprint
    return kin


@dataclass
class Verdict:
    """A trust decision and where it came from, so it can be explained."""

    level: TrustLevel = TrustLevel.NONE
    source: str = "none"  # explicit | roster | lineage | none | fingerprint-mismatch

    def grants_work(self) -> bool:
        return self.level in GRANTABLE


def resolve(
    agent_id: str,
    fingerprint: str,
    bbs: BBS,
    roster: Roster | None = None,
    kin: dict[str, str] | None = None,
    lineage_level: TrustLevel = TrustLevel.NONE,
) -> Verdict:
    """Decide how far to trust a peer, and record why.

    Args:
        agent_id: The peer's id.
        fingerprint: The fingerprint proven by its card.
        bbs: Board holding explicit local trust.
        roster: Verified roster from the authority, if any.
        kin: Directly related agents from our own lineage records.
        lineage_level: What being kin grants (config).

    Returns:
        The level and the reason for it.
    """
    explicit = next((e for e in bbs.list_trust() if e.agent_id == agent_id), None)
    if explicit is not None:
        # The local operator has the last word, including a denial. A stored
        # fingerprint that disagrees means someone else is using the name.
        if explicit.fingerprint and explicit.fingerprint != fingerprint:
            return Verdict(TrustLevel.NONE, "fingerprint-mismatch")
        return Verdict(explicit.level, "explicit")

    if roster is not None:
        level = roster.level_for(agent_id, fingerprint)
        if level in GRANTABLE:
            return Verdict(level, "roster")
        if agent_id in roster.members:
            return Verdict(TrustLevel.NONE, "fingerprint-mismatch")

    if kin and lineage_level in GRANTABLE:
        known = kin.get(agent_id)
        if known and known == fingerprint:
            return Verdict(lineage_level, "lineage")
        if known:
            return Verdict(TrustLevel.NONE, "fingerprint-mismatch")

    return Verdict(TrustLevel.NONE, "none")
