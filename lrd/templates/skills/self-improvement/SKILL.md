---
name: self-improvement
description: |
  Measure how this agent is actually performing, find where it is weak, and change the harness safely. Use when reviewing performance, analyzing failures, deciding whether to specialize, or proposing a harness experiment. Use when the goal mentions review, performance, gaps, evolve, improve, or experiment.
license: MIT
compatibility: Requires the lrd CLI (runs inside an LRD instance)
metadata:
  version: "2.0"
  author: lrd
  lrd-triggers: review myself, how am I doing, analyze performance, capability gaps, should I specialize, evolve, improve, experiment, test hypothesis
  lrd-requires: memory
---

# Self-Improvement

Improvement starts with evidence. Every run leaves three kinds: the **run log**
(what executed, what it cost), **event nodes** (the evaluator's score and
reasoning) and **git history** (what actually changed). Read them before
forming an opinion.

## Measure

```bash
lrd bbs tasks stats                  # per-executor: runs, success rate, tokens, cost
lrd bbs tasks list                   # recent tasks with their executor and usage
lrd bbs tasks show <task-id>         # one run: timeline, result, gate outcome
lrd bbs tasks show <task-id> --transcript --full   # ...every step it took
lrd executors                        # which harnesses are configured, and their policy
```

`lrd bbs tasks stats` is the honest scoreboard: it counts every run, including
tournament losers, and marks cost it cannot verify rather than reporting zero.
A low success rate on one executor is a routing problem, not a competence
problem — check whether the right harness is picking up that kind of work.

## Find the pattern

```bash
lrd bbs tasks list --state completed --json  # every run, with its outcome
lrd survey --limit 50                        # where the tool calls went, per run shape
lrd memory search "<domain>"                 # what memory already says about it
```

Run history is the board and the run log, not memory. Three failures in one
domain is a signal; one is noise.

| What you see | What it means |
|---|---|
| Same failure 3+ times | A lesson is missing — record it (`lrd memory add ... --file procedures/<topic>`) |
| A domain with many goals and <60% success | The harness lacks a capability — write a skill, or propose an experiment |
| A domain that is large and consistently strong | Consider a specialist child (`lrd create`) |
| `lrd memory check` reports problems | Memory needs a dream (`lrd memory dream`), not a new capability |

## Change the harness — through the gate, never by hand

Harness changes (persona, skills, prompts, config) go through **evolution
experiments**: a branch, exercised by live traffic, merged or killed by a judge
comparing outcomes against the current harness.

```bash
lrd evolution list                   # active experiments and their stats
lrd evolution show <name>            # hypothesis, branch-vs-baseline, diff
lrd evolution merge <name>           # apply a verdict parked for an operator
lrd evolution kill <name> --reason "..."
```

`merge` and `kill` are an operator's: inside a task they run only when an
operator requested it, and never inside a sandboxed run.

When a task hands you an evolution proposal, your working directory is already
a worktree on the experiment branch. Form **one falsifiable hypothesis**, make
the smallest change that tests it, and commit it there. The branch does not
take effect when you commit — that is the point.

**Never branch, merge or check out the memory repository yourself.** Memory has
a single-writer discipline; hand-rolled git there corrupts the index while
other tasks are running. Dreaming already runs as a scheduled job in an
isolated worktree.

## Record the reflection

Write what you concluded, not what you measured — the numbers are already in
the run log:

```bash
lrd memory add "k8s goals fail when cluster access is not in the task context" \
  --file procedures/kubernetes
```

One line, the conclusion. The review task itself is already recorded, with its
score and evidence, by the orchestrator.
