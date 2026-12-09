---
name: fleet
description: |
  Work with the other LRD instances federated over a git remote — see who they are, what each one advertises, and hand work to one that can do something this instance cannot. Use when a goal needs a capability, a file, a credential or an endpoint this instance does not have, or when the goal mentions peer, fleet, delegate, escalate, or another agent by name.
license: MIT
compatibility: Requires the lrd CLI and a configured fleet remote (daemon.connectors.fleet.remote)
metadata:
  version: "1.0"
  author: lrd
  lrd-triggers: fleet, peer, peers, delegate, escalate, hand off, another agent, who can, ask someone
---

# Fleet

Other LRD instances, reachable over a shared git remote. Each publishes a
signed card saying who it is and what it can do; work is addressed to one of
them and its answer comes back attributed.

Use the `lrd` CLI for every operation. It signs what it publishes, verifies
what it reads, and records the exchange where it can be audited afterwards.

## Look before you ask

```bash
lrd fleet peers --fetch
```

Each row is a peer, its trust level, whether its signature verified, and the
capability tokens it advertises. That last column is the point: a token like
`model:registry` or `cmd:kubectl` is a claim about what that instance can
reach, published by the instance itself.

```bash
lrd fleet card          # what this instance advertises, as peers see it
lrd fleet roster list   # membership, signed by the authority
```

## Hand work over

```bash
# Name the peer
lrd fleet send --peer registry "Read your stack.yaml and report every model it pins."

# Or state what the work needs and let capability choose
lrd fleet send --needs cmd:kubectl "Roll the api deployment in prod."

# A gate travels with the work, so the peer's answer is held to the same bar
lrd fleet send --peer registry --verifier "test -f report.md" --kind report \
  "Produce report.md listing every model the stack serves."
```

Inside a sandboxed run, `send` queues the work and the daemon sends it as
this instance within seconds, to a verified peer only.

## Ask several peers at once

Send one `--intent ask` per peer in the same turn, each with a deadline, then
end your turn. The task resumes **once**, when every peer has answered,
declined or failed, or its deadline passed, with all the answers in its
context. A peer with no answer is listed as `no answer from <peer> (<why>)`:
say so in what you write.

```bash
lrd fleet send --peer eu-1 --intent ask --deadline 5m --needs cluster:eu-1 "Load on eu-1?"
lrd fleet send --peer us-1 --intent ask --deadline 5m --needs cluster:us-1 "Load on us-1?"
```

`--meta key=value` carries structured context (where the request came from)
to the peer's task. Work a peer sent you cannot be sent on to a third peer.

## After you have asked, stop

You do not have to wait, and you must not write a polling loop. Once the work
is addressed, **end your turn and say you delegated it.** The task is parked —
it holds no execution slot and nothing is marked finished — and one of two
things happens when the peer answers:

- the goal only asked a **question**: the answer closes the task, attributed
  to `fleet:<peer>`, and you are done;
- the goal named something that must exist **here** (anything with a gate):
  the task comes back to you with the peer's answer in its context, and you
  finish the job with it.

Either way nothing is lost by stopping, and stopping costs nothing. An agent
that sits in a loop against the remote burns its whole budget waiting, and the
ones that invented their own patience gave up after ninety seconds on peers
that had already answered.

If the round trip is genuinely short and you have work to do straight after,
you may wait once, explicitly:

```bash
lrd fleet await "$LRD_TASK_ID" --timeout 120
```

It prints the peer's answer and exits non-zero if nobody replied in time — at
which point end your turn anyway, because the task is parked and the answer
will still find you.

To see what is outstanding in either direction:

```bash
lrd fleet flow                 # what I asked of peers, what peers asked of me
lrd bbs tasks list --from b-01 # just the work that one peer sent
```

## Ask through the fleet, not around it

A peer's queue is a directory, and on a shared host it may be writable.
Writing into it directly appears to work and is the wrong thing:

- the exchange is signed and auditable only on the fleet path;
- the answer is addressed back to the asking task only on the fleet path —
  written in directly, the work is done and this instance never learns of it;
- a peer's *results* are usually unreadable from here even when its queue is
  writable, so there is no way to read the answer back.

Use `lrd fleet send`. If it fails, that is information — report it rather than
looking for another way in.

## Ask once

Sending the same goal to the same peer again does not chase it; it is already
outstanding, and a peer that receives the same question twice answers it twice.
If the work is genuinely stuck, say so in the outcome rather than re-sending.

## Delegate for the right reason

Hand work over when this instance **cannot** do it — a missing file,
credential, tool, endpoint or permission — not when it is merely hard or slow.
Establish that first by trying and looking, then name what was missing. A
failure alone says nothing about who else could succeed; a named gap can be
matched against what peers advertise.

If nothing was missing and the run simply failed, retry here instead.

## Take knowledge, not just answers

```bash
lrd fleet adopt registry                    # list the procedures a peer shares
lrd fleet adopt registry endpoint-failover  # take one into memory, attributed
```

An adopted file lands in `procedures/from-<peer>/` with every entry sourced
`peer:<peer>`, so a lesson learned elsewhere stays distinguishable from one
learned here.

```bash
lrd fleet sync    # one cycle: fetch, import work addressed here, publish state
```
