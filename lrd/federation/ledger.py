"""What this instance has actually delivered, per kind of work.

A card says what an agent will take on. This says what it has finished. The
A2A spec defines a skill as "a more focused set of behaviors that the agent is
**likely to succeed at**" — a predictive claim — and nothing about holding a
skill file makes it true. The ledger is the part that can be wrong in public.

Two rules give it whatever weight it has.

**Only work that arrived from outside counts.** An instance generates its own
follow-up goals, its own maintenance jobs and its own evolution traffic; count
those and a resume inflates itself by construction, since the same instance
picks the goals, runs them and scores them. `EXTERNAL_SOURCES` is the
allowlist, and the strongest entry in it is `fleet`: a peer chose to send that
work, which is the only signal here a peer did not have to take on trust.
This is the same separation the RSI design draws around replay — the thing
being measured does not get to author the measurement.

**Counted per kind, not in total.** "Delivered 40 of 44" says nothing about
whether this is the agent to send a security review to. `kind` is the
submitter's own label, never inferred from the goal text, for the reason
`replay.kind_rates` gives: a label guessed per goal buckets every goal on its
own and measures nothing.

The result is published beside the card rather than inside it. Cards must stay
stable enough that a byte comparison answers "did anything change?"; this moves
whenever a task finishes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.federation.queue import Task

# Task sources that did not originate inside this instance. `agent` is an
# operator at a CLI, `fleet` is a peer, the rest are connectors carrying work
# in from the world. Everything absent here — `followup:N`, `maintenance:*`,
# `evolution:*` — is this instance talking to itself.
EXTERNAL_SOURCES = ("agent", "fleet", "webhook", "cron", "matrix")

# Work a peer sent. Kept separate because it is the only tier that is
# third-party attested: another agent decided this instance was the right
# place for it, and its own evaluation closed the task.
PEER_SOURCE = "fleet"

# Goals with no `kind` declared. They still count toward the totals — they are
# real work — but they cannot support a claim about any particular kind.
UNLABELLED = "(unlabelled)"


def is_external(source: str) -> bool:
    """Whether a task came from outside this instance."""
    return str(source or "").split(":", 1)[0] in EXTERNAL_SOURCES


def build(tasks: list[Task], outcomes: dict[str, str]) -> dict[str, Any]:
    """Summarise delivered work, per kind, from externally-sourced tasks.

    Args:
        tasks: Finished tasks — completed and failed alike, since a claim
            built only from successes is not evidence of anything.
        outcomes: task_id -> outcome ("success", "failure", "partial").

    Returns:
        ``{"kinds": {kind: {"runs", "delivered", "from_peers", "delegated"}}, "totals": {...}}``.
        Counts only, no rate: a reader with the counts can compute the rate and
        also see whether there are enough of them to mean anything, which a
        bare rate hides.

        `from_peers` counts work a peer *sent here*. `delegated` is the other
        direction: work this instance delivered with a peer's help, which is
        exactly the tasks resumed with a peer's answer (a non-empty
        `peer_result`). A peer choosing who to send work to cannot tell an
        instance that does its own security reviews from one that parks every
        one of them on somebody else, and these counts are the only record of
        the difference.
    """
    kinds: dict[str, dict[str, int]] = {}
    totals = {"runs": 0, "delivered": 0, "from_peers": 0, "delegated": 0}

    for task in tasks:
        if not is_external(task.source):
            continue
        delivered = outcomes.get(task.task_id, "") == "success"
        peer_sent = str(task.source or "").split(":", 1)[0] == PEER_SOURCE
        delegated = bool(task.peer_result) and delivered
        bucket = kinds.setdefault(
            str(task.kind or "") or UNLABELLED,
            {"runs": 0, "delivered": 0, "from_peers": 0, "delegated": 0},
        )
        for target in (bucket, totals):
            target["runs"] += 1
            target["delivered"] += int(delivered)
            target["from_peers"] += int(peer_sent)
            target["delegated"] += int(delegated)

    return {
        "kinds": dict(sorted(kinds.items())),
        "totals": totals,
    }


def evidence(ledger: dict[str, Any], kind: str = "") -> tuple[int, int]:
    """Delivered and total runs a ledger supports for a kind of work.

    A kind that is asked for and not recorded returns nothing, **not** the
    totals. Falling back reads like modesty and behaves like the opposite: the
    caller turns this into a success *rate*, so a peer that has delivered forty
    deploys and never seen a security review would answer a security review
    query with 40/40 and outrank the peer that has actually done three. That is
    the generalist-swamps-the-specialist failure this whole split exists to
    stop. `routing.preference` treats (0, 0) as unproven and falls back to what
    the card advertises, which is the right answer to "no record of that".

    The totals are used only when no kind was asked for at all, where they are
    the answer to the question rather than a substitute for it.

    Args:
        ledger: A peer's published ledger.
        kind: The submitter's label for the work, if any.

    Returns:
        (delivered, runs).
    """
    if kind:
        kinds = ledger.get("kinds")
        bucket = kinds.get(kind) if isinstance(kinds, dict) else None
    else:
        bucket = ledger.get("totals")
    if not isinstance(bucket, dict):
        return 0, 0
    return int(bucket.get("delivered") or 0), int(bucket.get("runs") or 0)


def contradicted(ledger: dict[str, Any], results: list[Any]) -> str:
    """Why a peer's own published record does not add up, or "" when it does.

    Everything in a ledger is self-reported. That is not a reason to distrust
    it — the alternative is ranking on advertising alone — but it is a reason
    to check the parts that can be checked. A peer publishes both its ledger
    and, separately, the results of work it did for others, and those two have
    to agree: `from_peers` counts the peer-sent work it took on, and the
    results are that work. A ledger claiming more peer work than it ever
    returned is the cheap lie, and it is free to catch.

    Only an overclaim is reported. A ledger with *fewer* peer deliveries than
    published results is ordinary: results are pruned when consumed, and a
    peer may have answered work whose ledger entry has aged out.

    Args:
        ledger: The peer's published ledger.
        results: The `FleetResult` records on the same ref.

    Returns:
        A one-line reason, or "" when nothing contradicts.
    """
    totals = ledger.get("totals")
    if not isinstance(totals, dict):
        return ""
    claimed = int(totals.get("from_peers") or 0)
    returned = sum(1 for r in results if getattr(r, "outcome", "") == "success")
    if claimed > returned:
        return f"claims {claimed} peer deliveries but published {returned} results"

    kinds = ledger.get("kinds")
    if isinstance(kinds, dict):
        for kind, counts in kinds.items():
            if not isinstance(counts, dict):
                continue
            runs = int(counts.get("runs") or 0)
            for field_name in ("delivered", "from_peers", "delegated"):
                value = int(counts.get(field_name) or 0)
                if value > runs:
                    return f"{kind}: {field_name}={value} exceeds runs={runs}"
    return ""
