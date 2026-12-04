# LRD design

This document covers how LRD is put together and why, in the order a task meets
each part. The [guide](GUIDE.md) shows how to use it. This document explains why
it behaves as it does.

## Principles

- **Own the novel, rent the commodity.** The model loop (reading files, editing
  code, running commands) is a solved and fast-moving problem. LRD rents it from
  an executor behind a small interface and builds what nobody packages: the gate,
  the evaluator, memory, and the loops that improve the harness.
- **A claim is checked by something that cannot be talked round.** A task is done
  when its verifier passes, not when the agent says so. A defect exists when its
  reproduction fails. A harness change is better when a paired measurement says so.
- **Everything lives in git.** Memory, harness changes and decisions can all be
  read, blamed and reverted.
- **Prompt size is the main cost.** The system prompt is re-sent on every turn of
  every task, and prefill outweighs generation by roughly 259 to 1. Always-on text
  stays small and in a stable order, because a stable prefix is served from cache.

## Architecture

There are three actors:

- The **orchestrator** (`runtime/daemon.py`, plus one mixin per subsystem in
  `runtime/orchestration/`) polls the task board, builds each run's context,
  dispatches work in parallel, runs the verifier and routes results.
- The **executor** (`engine/executors/`) does the work. Claude Code and pi ship
  with LRD. An adapter implements one `execute()` method and reports an
  `ExecutorResult`.
- The **evaluator** (`engine/evaluator.py`) makes one judgement call per result:
  was the goal met, and what should happen next? It writes no memory.

A task goes through the following steps:

1. **Queued.** It arrives from a person, a connector (webhook, cron), a peer or
   the evaluator, and waits for approval.
2. **Context.** The run's prompt holds the identity, `MEMORY.md`, the memory
   entries its goal retrieves and the skills index.
3. **Execute.** The executor runs in its own worktree of the managed repository,
   on `lrd/<task-id>`. That branch is the deliverable.
4. **Gate.** If the task has a verifier, it runs. On failure the task runs again,
   shown the check and its output.
5. **Evaluate.** The evaluator decides whether the goal was met and may queue
   follow-up goals (depth-capped).

Packages depend downwards only: `core` → `identity` → `capabilities` → `engine` →
`federation` → `runtime` → `cli`, with `surfaces` and `tui` on top.

## Tasks and trust

- **The board** (`.bbs/`) is a directory of JSON files, one folder per state:
  pending, approved, running and completed. Approved work runs in a manual order,
  then by priority, then by age.
- **Tasks are signed** over what they ask for: the goal, context, verifier, kind,
  needs, submitter and timestamp. They are never signed over their lifecycle
  state, which belongs to the recipient.
- **Auto-approval** checks the signature against the fingerprint on the *trust
  record*, never against the one the task carries, because a task that names its
  own authority proves nothing. Only an instance's own work runs without a human:
  `evolution:`, `followup:`, `maintenance:`, `repair:` and `investigate:`.
  Unsigned work waits; it is never rejected.

## The verifier gate

A verifier is a shell command run in the task's worktree after execution. It is
the strongest evidence LRD has, and it outranks the evaluator: a gated task's
`goal_met` is whatever the gate said.

Three rules follow from how the gate is used:

- **What fails is fed back.** On failure, the executor is shown the verifier's
  command and output. A gate that contains the expected answer (`grep -q "4187"`)
  therefore hands the answer over. Put private checks behind a script.
- **Where it runs.** A gate that starts with `cd /elsewhere` grades another tree,
  and it is most dangerous when it passes. LRD warns about both shapes and blocks
  neither.
- **Retry beats racing.** Running fresh candidates in parallel on failure
  (`gate_strategy: contrast | best_of`) passed 24 and 17 of 60, against 46 for a
  plain retry, because the candidates never saw what the failed attempt tried.
  `retry` is the default.

Every run ends with a contract line: `LRD-VERDICT: done | delegated | blocked`.
LRD believes `blocked`, because an executor gains nothing by claiming failure. It
checks `done` against the deliverable.

## Memory

Memory is a git repository with an index and two areas:

```
memory/
├── MEMORY.md     # given verbatim to every run (≤ 2,000 characters)
├── procedures/   # how to do things, shareable with peers
└── world/        # facts about this deployment
```

- **An entry is one line with its source:**
  `- <lesson> [source: task:<id>; added: <date>]`. A wrong lesson can be traced
  to the run that taught it.
- **A run gets** `MEMORY.md` plus up to 1,500 characters of retrieved entries.
  Everything else is reachable with `lrd memory search`.
- **No events in memory.** A run's history is its result, its transcript and the
  run log.
- **Runs don't write notes.** Bookkeeping once took 18% of an instance's tool
  calls. `lrd memory add` is for what a person asked to remember.
- **Forgetting needs usage.** Each run logs which entries it was given or read. An
  unpinned entry may be removed only if no run in the last `forget_after` used it.

### Dreaming

A dream rewrites memory from recent transcripts, on a worktree of the memory
repository. It must pass two gates before it merges:

- **Admission:** the result is well-formed, and no pinned or recently used entry
  is lost.
- **Trial:** the dream's memory runs as an extra arm beside ordinary tasks. A rule
  fixed in advance settles it after 20 pairs.

Dreaming is **off by default**. Measured, admitted dreams taught habits that cost
14–30% more tool calls at no gain in correctness. Admission can check that memory
is well-formed. Only a trial can say whether it helps.

## Self-repair

Every failed task, and every success that cost a multiple of the recent median
tool calls, is triaged by a judge. The judge returns one of four verdicts:

| Verdict       | Meaning                      | What happens                                          |
| ------------- | ---------------------------- | ----------------------------------------------------- |
| `defect`      | something is broken          | filed with a reproduction that must **fail now**      |
| `gap`         | something is missing         | same as a defect                                      |
| `investigate` | real, but the fix is a guess | a finding, never a change; at most one open at a time |
| `none`        | not the harness              | nothing                                               |

The judge proposes and the reproduction disposes. LRD runs the command and files
nothing unless it fails, so a confident but wrong judge produces nothing. A filed
repair is an ordinary task, with the reproduction as its verifier.

A reproduction is also a specification: whatever turns it green is what gets
built. LRD refuses the shapes it can decide mechanically, such as a reproduction
that grades another tree or names a path that does not exist.

An unconfined executor that meets a broken harness can simply fix it, and then
triage finds nothing. Only the sandbox prevents that. LRD reports whenever the
framework's HEAD moves during an ordinary task.

## Evolution

Three tiers can change, and they are gated differently:

| Tier          | What                                                        | Gate                                        |
| ------------- | ----------------------------------------------------------- | ------------------------------------------- |
| 2 — state     | persona, skills, prompts, tool policy (`agent.md`)          | paired measurement, judge, probation        |
| 1 — policy    | decisions such as what to race and how long to retry (Rego) | `opa check` + `opa test`, replay            |
| 0 — framework | `lrd/` itself                                               | the test suite and a human; never evolution |

A state experiment runs in five steps:

1. **Check.** `lrd evolution check` rejects a branch whose skills, persona or code
   would fail to load, because a harness that silently drops a skill reads as
   "no effect".
2. **Propose.** On a cadence, a goal edits the harness on `evolve/<name>`. Only
   one experiment runs at a time.
3. **Pair.** Every ordinary goal runs on both the baseline and the experiment, in
   the same minute. Only the baseline delivers.
4. **Judge.** The review reads the paired difference and rules merge, kill or
   continue. An experiment that can no longer win is stopped without a judge.
5. **Probation.** A merge is watched for as many goals again, and reverted by a
   commit if it scores worse.

### Measuring a harness change

The rules below exist because each was broken first and produced a wrong answer:

- **Score on verifiers, not on a judge.** On 157 gated runs, a rubric score
  correlated +0.031 with what was being optimised. Models also rate their own
  output above others' output of equal quality. A window with no gated task
  yields no verdict, not a zero.
- **Pair the arms.** Unpaired, the two arms ran different tasks, and the statistic
  measured task difficulty. Three experiments that looked like −14 to −17% were,
  paired, −1.4%, −2.9% and +10.2%.
- **One experiment at a time.** Three arms against a shared baseline, each judged
  by |Δ| ≥ 15%, declare a winner on pure noise 51.4% of the time.
- **Enough pairs.** 47 pairs buy a 10% effect at 80% power, given the measured
  within-task spread (sd 7.10 tool calls). That number belongs to one corpus and
  one executor, so recompute it when either changes.
- **Look as often as you like, honestly.** The review re-reads the interval every
  cycle, so it uses an anytime-valid confidence sequence. Twenty looks at a fixed
  95% interval called a null difference 25.5% of the time; the sequence called it
  4.5% of the time.
- **Validate the gate itself.** On a byte-identical harness the gate read +2.0%,
  CI [−10.1%, +16.1%]: nothing where there is nothing. On a deliberately degraded
  harness it read +14.7%, CI [+4.3%, +25.7%], and killed it.

What the loop has shown so far: two self-written tool changes merged, cutting tool
calls by 39.7% and 59.3% in two task worlds, with correctness unchanged. No
correctness gain has been found yet.

### Policy

A policy decides and never acts. It takes a JSON context and returns a choice, so
a bad policy costs a bad decision, never a broken run. Policies are a Rego bundle
in `data/policies/`, scored by replay over recorded decisions before anything
else. The scorer, the ranker and the guard live in the framework (Tier 0), so a
policy cannot influence what measures it. The guard enforces, among other things,
that work needing a credential (`env:`) is never delegated.

## Fleet

Instances federate over a plain git remote, with no server and no port:

- **Cards.** Each instance publishes a signed A2A AgentCard listing its
  **offers**, meaning what may be sent to it, declared in `agent.md`. Offers are
  not derived from skills. A skill becomes finer as an instance learns, while an
  offer must stay coarse to stay routable.
- **Ledger.** Beside the card, the instance publishes what it has delivered,
  counted per `kind` and only for work that came from outside. Routing ranks
  delivered work above advertised work.
- **Delegation.** An agent that lacks something asks a peer itself
  (`lrd fleet send`). The asking task is **parked**, holding no slot. When the
  answer arrives, a task without a verifier closes on it. A task with one is
  re-run with the answer as input, and its own gate decides.

## People and surfaces

A person is a fleet member reached through a surface (the CLI, `lrd gateway`, a
chat bridge) instead of a git remote. Every action a person can take is one
function in `federation/commands.py`, and the surfaces add no rules of their own.

- `lrd ask` parks a task until a person answers, exactly as delegation does.
- Notifications are derived from the board, not written by the work.
- Inside a task, administrative commands need an operator's signed request.

## Confinement

By default the executor runs with the user's full rights. `daemon.sandbox` wraps
every executor in a runtime such as `srt`, with settings passed through verbatim.
LRD adds only what it knows: its own data directory, the target repository and
each executor's config directory to `allowWrite`, and the trust and people files
to `denyWrite`.

Reads are allowed everywhere until denied. Instances that share a host can
therefore read each other's memory unless each one's `denyRead` names the others,
plus `~/.ssh`, `~/.aws` and every agent harness's transcript directory. This was
measured: a confined instance answered a question about a private service by
reading a sibling's memory, and in another run by finding the session transcript
that launched the service.

## What LRD does not build

- its own executor;
- vector search (keyword retrieval comes first, and its misses get measured
  before anything replaces it);
- self-modifying framework code. The framework changes through ordinary gated
  tasks and a human merge.
