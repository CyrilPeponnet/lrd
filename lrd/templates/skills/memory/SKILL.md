---
name: memory
description: |
  Read LRD's memory — an index of what every run needs, and one-line lessons with their sources — and record what a person asked to remember. Use when you need to recall what is already known, or when told to remember, save or always/never do something.
license: MIT
compatibility: Requires the lrd CLI (runs inside an LRD instance)
metadata:
  version: "3.0"
  author: lrd
  lrd-triggers: remember, recall, always, never, preference, knowledge, search memory, what do I know
---

# Memory

A git repository of markdown files. Every change is a commit, so knowledge is
versioned, attributable and revertible.

```
MEMORY.md               the index: in every prompt, at most 2,000 characters
procedures/<topic>.md   how to do things here (shared with peers)
world/<topic>.md        facts about this instance's world
```

An entry is one line with its source:

```
- Deploys need the VPN up first [source: task:20261006-ab12; added: 2026-10-06]
```

Use the `lrd` CLI for every operation. It works from any directory (the
instance is found via `LRD_DATA_PATH`), fills in the source, and serializes
commits — several tasks run at once, and hand-rolled git in the memory repo
corrupts its index.

## Look before you work

```bash
lrd memory index                    # exactly what every run is given
lrd memory search redis timeout     # entries matching, with their files
lrd memory show procedures/deploy   # one file in full
```

Your prompt already holds the index and the entries most relevant to the
goal. Search when the work turns somewhere the goal did not mention.

## Record only what cannot wait

Lessons are drawn from transcripts afterwards, by dreaming, with every run's
evidence in front of it. Do not write notes as you work. Write when a person
tells you to remember something, corrects you, or states a preference:

```bash
lrd memory add "Always use bun, never npm" --file procedures/tooling --pin
lrd memory add "The staging DB is read-only on Fridays" --file world/staging
```

- **One line, the lesson itself** — what will still be true on a later,
  different task. Not what happened.
- `--pin` for instructions and preferences: a pinned entry is never forgotten.
- A lesson already held is not written twice: the existing entry gains this
  task as a source instead. `--force` overrides when it only looks similar.
- Without `--file` it goes into `MEMORY.md`, which every run reads and which
  has a hard budget. Prefer a topic file.

To correct a wrong entry, remove it with the reason and add the right one:

```bash
lrd memory remove world/staging "read-only on Fridays" --reason "changed in October"
```

Inside a sandboxed run, `memory add` is recorded by the daemon after the run
and `memory remove` is refused: add the right entry, and dreaming resolves the
contradiction against its sources.

## Dreaming

Every few dozen tasks a dream reads recent transcripts and the memory, adds
lessons the runs show, merges duplicates, resolves contradictions against
their sources, and forgets entries no run has used in a long time. It works
on a branch and is checked mechanically — budget, links, sources, no pinned or
recently used entry lost — and then tried: for a few dozen tasks each one also
runs with the dream's memory, and the dream merges only if those runs were not
worse. Dreaming is off unless the instance sets `dream_every`.

```bash
lrd memory check                    # the same shape checks, now
lrd memory dream                    # queue a dream now
lrd memory trial                    # the dream under trial, and how it stands
git -C "$LRD_DATA_PATH/memory" log --oneline -20   # what changed, and why
```
