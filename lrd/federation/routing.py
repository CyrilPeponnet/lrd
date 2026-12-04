"""Choosing which peer should do a goal.

Capability is self-knowledge and competence is third-party knowledge, so the
two are decided in different places. A peer advertises what it *can* do —
probed tokens, the skills it can actually run, how much work is already
queued. The sender decides who *should* do it.

Filtering is the capability half and needs no history: drop peers that cannot
reach what the work touches at all. Ranking is the competence half, and it
prefers evidence to advertising — a peer that has *delivered this kind of
work* beats one that merely offers it, which is what stops a card from being
believed simply because it makes a claim. See `federation.ledger` for why only
externally-sourced work is counted.

Nothing here can compel anyone. Selection produces an addressed message, and
the recipient still decides whether to accept it, which is how a peer's
private knowledge of its own state stays authoritative.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.federation.fleet import Peer


# A peer's published record is self-reported, so a handful of entries is a
# claim rather than a track record. Below this it is ignored and ranking falls
# back to what the card advertises — the same reasoning as replay's
# GATE_MIN_EPISODES, for the same reason. This is also what makes an unproven
# offer safe to publish: a claim with no evidence behind it cannot outrank a
# peer that has actually done the work, so the gate on over-claiming sits at
# read time, where the claimant cannot reach it.
EVIDENCE_MIN_RESULTS = 3


@dataclass
class Candidate:
    """A peer considered for a goal, and why it ranked where it did."""

    peer: Peer
    missing: list[str] = field(default_factory=list)  # capabilities it lacks
    skill_match: float = 0.0  # overlap between the goal and its skills
    queue_depth: int = 0
    delivered: int = 0  # work of this kind it reports finishing successfully
    runs: int = 0  # work of this kind it reports taking on at all
    kind: str = ""  # the label the evidence above is counted against
    # Reach the peer's own best-matching offer says it needs and which the
    # peer does not declare holding. An offer it cannot back is advertising.
    unbacked: list[str] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return not self.missing

    def facts(self) -> dict[str, Any]:
        """This candidate as plain data, for a policy to choose from.

        The decision seam takes JSON, not objects, so the same dict is the
        policy's argument, the audit record and the replay input.
        """
        return {
            "agent_id": self.peer.agent_id,
            "missing": list(self.missing),
            "skill_match": self.skill_match,
            "queue_depth": self.queue_depth,
            "delivered": self.delivered,
            "runs": self.runs,
            "kind": self.kind,
            "unbacked": list(self.unbacked),
        }

    def reason(self) -> str:
        if self.missing:
            return f"missing {', '.join(self.missing)}"
        parts = []
        if self.unbacked:
            parts.append(f"offer needs {', '.join(self.unbacked)} it does not hold")
        if self.runs >= EVIDENCE_MIN_RESULTS:
            scope = f" {self.kind}" if self.kind else ""
            parts.append(f"delivered{scope} {self.delivered}/{self.runs}")
        if self.skill_match:
            parts.append(f"skill match {self.skill_match:.2f}")
        parts.append(f"queue {self.queue_depth}")
        return ", ".join(parts)


def preference(fact: dict[str, Any]) -> tuple[Any, ...]:
    """Sort key over one peer summary, best first.

    The single definition of "best suited", used by `rank` here and by the
    default policy in `runtime/policy.py`. Two implementations would drift,
    and the drift would be invisible: the router would address one peer while
    the tape recorded the reasoning of another.

    Evidence outranks advertising — a peer that has actually delivered this
    kind of work beats one that merely claims the skill — but only once there
    is enough of it to be a track record rather than a claim.
    """
    runs = int(fact.get("runs") or 0)
    delivered = int(fact.get("delivered") or 0)
    proven = delivered / runs if runs >= EVIDENCE_MIN_RESULTS else -1.0
    return (
        bool(fact.get("missing")),  # eligible first
        # An offer whose declared reach the peer does not hold is a claim it
        # cannot act on. Below eligibility, because the work might still be
        # routable there; above evidence, because a record of past success
        # says nothing about a capability that has since gone away. Absent
        # from older recorded facts, where `.get` reads as "nothing unbacked"
        # and the ordering is exactly what it was.
        bool(fact.get("unbacked")),
        -proven,
        -float(fact.get("skill_match") or 0.0),
        int(fact.get("queue_depth") or 0),
        str(fact.get("agent_id") or ""),
    )


def _delivery(peer: Peer, kind: str = "") -> tuple[int, int]:
    """What a peer's own record says it has delivered, for this kind of work.

    Prefers the peer's ledger, which counts only work that reached it from
    outside and buckets it by the submitter's declared kind. Falls back to the
    results it publishes for peers — all this existed before the ledger, and a
    peer that has not upgraded still deserves to be ranked on something.

    Self-reported either way, and signed only in the sense that the whole ref
    is — the peer's claim about itself, not our verification of it. Treated as
    evidence anyway, because the alternative is ranking on advertising alone.
    """
    from lrd.federation import ledger as ledger_mod

    published = getattr(peer, "ledger", None) or {}
    if published:
        # A record that contradicts the peer's own published results is worth
        # less than no record: it is the one part of a self-report that can be
        # checked from here, and failing it means the rest is not worth
        # reading. Falls through to the results themselves, which are the
        # thing the ledger was supposed to summarise.
        if ledger_mod.contradicted(published, getattr(peer, "results", None) or []):
            published = {}
        else:
            return ledger_mod.evidence(published, kind)
    results = getattr(peer, "results", None) or []
    return sum(1 for r in results if getattr(r, "outcome", "") == "success"), len(results)


def _best_offer(peer: Peer, goal: str) -> tuple[str, float]:
    """The offer of this peer that fits `goal` best, and how well.

    Returns:
        (offer id, score). ("", 0.0) when nothing matches or there is no goal.
    """
    from lrd.core.keywords import extract_keywords, jaccard_similarity

    wanted = extract_keywords(goal)
    if not wanted:
        return "", 0.0
    best_id, best = "", 0.0
    for skill in peer.advertised_skills:
        text = f"{skill.get('id', '')} {skill.get('description', '')} {' '.join(skill.get('tags') or [])}"
        score = jaccard_similarity(wanted, extract_keywords(text))
        if score > best:
            best_id, best = str(skill.get("id") or skill.get("name") or ""), score
    return best_id, best


def _unbacked(peer: Peer, offer_id: str) -> list[str]:
    """Reach `offer_id` declares that this peer does not claim to hold.

    An instance can advertise anything; what it cannot do is advertise an
    offer that depends on reach it has lost or never had. This is one
    published claim against another — the only check available from here
    without asking the peer.

    Deliberately *not* `capability.unmet`: that answers `cmd:`, `env:` and
    `net:` by probing the machine it runs on, which is the right thing when an
    instance asks about itself and exactly the wrong thing when asking about
    somebody else. Probing here would have reported a peer's missing
    `cmd:kubectl` as satisfied because kubectl happened to be installed on the
    router's own host.
    """
    needs = peer.offer_needs.get(offer_id) or []
    if not needs:
        return []
    held = {t.strip() for t in peer.capability_tokens}
    return [token for token in needs if token.strip() not in held]


def rank(
    peers: list[Peer],
    goal: str = "",
    needs: list[str] | None = None,
    eligible_only: bool = True,
    kind: str = "",
) -> list[Candidate]:
    """Order peers by how well suited they are, best first.

    Args:
        peers: Verified, trusted peers to consider.
        goal: The work, used for skill matching.
        needs: Capability tokens the work requires.
        eligible_only: Drop peers that cannot run it at all.
        kind: The submitter's label for this work. Evidence is counted per
            kind, so passing it is what distinguishes "has delivered forty
            things" from "has delivered this thing".

    Returns:
        Candidates, best first. Ties break toward the shorter queue, then by
        name so the choice is reproducible.
    """
    wanted = [token.strip() for token in (needs or []) if token.strip()]
    candidates = []
    for peer in peers:
        has = set(peer.capability_tokens)
        delivered, runs = _delivery(peer, kind)
        matched, score = _best_offer(peer, goal) if goal else ("", 0.0)
        candidates.append(
            Candidate(
                peer=peer,
                missing=[token for token in wanted if token not in has],
                unbacked=_unbacked(peer, matched) if matched else [],
                skill_match=score,
                queue_depth=int(peer.lrd.get("queue_depth") or 0),
                delivered=delivered,
                runs=runs,
                kind=kind,
            )
        )
    if eligible_only:
        candidates = [c for c in candidates if c.eligible]
    return sorted(candidates, key=lambda c: preference(c.facts()))


def select(
    peers: list[Peer],
    goal: str = "",
    needs: list[str] | None = None,
    kind: str = "",
) -> Candidate | None:
    """The peer best suited to a goal, or None when nobody qualifies."""
    ordered = rank(peers, goal=goal, needs=needs, kind=kind)
    return ordered[0] if ordered else None


def unmet_needs(needs: list[str], declared: Any = ()) -> list[str]:
    """Capabilities this instance lacks for work addressed to it.

    A recipient checks the sender's stated needs against its own environment
    before accepting. Declining is not a failure — it is the only channel
    through which the recipient's private knowledge of itself reaches the
    sender, and it costs a cycle instead of a wasted run.
    """
    from lrd.core.capability import unmet

    return unmet(needs, declared)


def describe_for_judge(candidates: list[Candidate], skill_limit: int = 6) -> str:
    """Peers as a judge should see them: what they *declare*, not just claim.

    The judge used to be shown persona prose and capability tokens only, so it
    reasoned from advertising: asked who could restore a Postgres backup, it
    picked the peer whose description said it "holds the team's internal CLIs
    and their credentials", though that peer declared `cmd:ghctl` and
    `cmd:deploy` and nothing else. A reasonable read of the wrong half of the
    card.

    That mattered beyond a bad pick: the recipient checks `unmet(needs,
    declared)` against the tokens, so work chosen on prose is work a peer may
    decline.

    So three things are shown, weakest last: what a peer has *delivered* of
    this kind, what it *offers* to be sent, and what it can *reach*. A judge
    given a track record and a claim should be able to tell them apart.

    Args:
        candidates: Ranked peers.
        skill_limit: Offers listed per peer, longest-described first.

    Returns:
        One block per peer, or "" when there are none.
    """
    from lrd.federation.fleet import card_extension

    blocks = []
    for candidate in candidates:
        card = candidate.peer.card or {}
        tokens = card_extension(card).get("capability_tokens") or []
        lines = [f"- {candidate.peer.agent_id}: {str(card.get('description', '')).strip()[:200]}"]
        if candidate.runs:
            scope = f" of kind '{candidate.kind}'" if candidate.kind else ""
            lines.append(
                f"    delivered: {candidate.delivered}/{candidate.runs} tasks{scope}"
                + ("" if candidate.runs >= EVIDENCE_MIN_RESULTS else " (too few to count)")
            )
        else:
            lines.append("    delivered: no record of this kind of work")
        lines.append(f"    can reach: {', '.join(str(t) for t in tokens) or '(nothing declared)'}")
        skills = [s for s in (card.get("skills") or []) if isinstance(s, dict)]
        if skills:
            lines.append("    offers to take on:")
            for skill in sorted(skills, key=lambda s: -len(str(s.get("description", ""))))[
                :skill_limit
            ]:
                tags = ", ".join(str(t) for t in (skill.get("tags") or [])[:6])
                detail = str(skill.get("description", "")).strip().replace("\n", " ")[:140]
                lines.append(
                    f"      - {skill.get('id') or skill.get('name')}: {detail}"
                    + (f" [{tags}]" if tags else "")
                )
        else:
            lines.append("    offers to take on: (nothing published)")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)
