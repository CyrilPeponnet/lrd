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
- **Everything lives in git.** An instance is one repository: the harness,
  memory and state (the task board and the run log) are each a branch of it, so
  what an instance knows and decides can be read, blamed and reverted. Only
  transcripts and worktrees are left out.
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

Memory is the instance repo's `memory` branch, with an index and two areas:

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
- **Kept in a hive.** The lessons are stored as items of a
  [Hive](https://github.com/CyrilPeponnet/hive) notebook, one per lesson, with
  a topic per file; `procedures/` and `world/` are rendered from it and never
  committed. What a run reads is the same text, to the character. What it adds
  is for people: `hive --hive data/memory list` or `hive serve` to read it,
  `hive edit` to correct a lesson, which the next run sees, and each lesson's
  sources and history. A hand edit to a file is read back into the hive on the
  next commit, merged lesson by lesson with anything the hive took in
  meanwhile.

### Dreaming

A dream rewrites memory from recent transcripts, on a worktree of the memory
repository. It edits files and does not commit; the daemon commits its
worktree with the dream's answer (its evidence rows and counts) as the message.
It must pass two gates before it merges:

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

Instances federate over a plain git remote by default, with no server and no
port. Each instance owns one tree of files (card, ledger, outbox, acceptances,
results, procedures) and writes nothing else; the fleet's view is a fold over
every peer's tree.

- **Transport.** Where the trees live is one interface,
  `federation/transport.py`: read every tree into a local mirror (`refresh`),
  read the mirror (`own`, `peers`, never the network), and replace one's own
  tree if the remote still holds the version last read (`write_own`). Git is
  the default backend (one ref per agent outside `refs/heads/`); an in-memory
  one runs the whole protocol in tests. Cards, signatures, trust and
  delegation sit above the interface and are the same on every backend, and
  one contract suite (`tests/federation/test_fleet_transport.py`) runs against
  each. An S3 or NATS JetStream backend is one object or KV key per agent with
  a conditional write.
- **Integrity.** The card is signed, and so is the whole tree: `state.sig` is
  the agent's signature over every other file's digest and its own id. A
  message planted in an agent's outbox, an edited result, or a tree copied
  under another name stops verifying, and nothing from an unverified peer is
  acted on. So the remote, and whoever can write to it, is not trusted. What
  signing cannot stop is a tree replaced by an older one the same agent signed.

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
- **One join.** Every message resolves once: answered, failed, declined with no
  other peer to try, or past its deadline. A parked task waits on everything
  it sent (`Task.fleet_sent`, asks and delegates) and every question it asked a
  person (`Task.asks`), and `BBS.settle` moves it on once, when all of them are
  resolved. If everything open was a delegate, the job was handed over whole:
  it fails when no peer delivered, and completes on their results when there
  is no gate. Otherwise it resumes here with every answer. A message that
  expired is kept under `expired/` in the sender's tree, so a late answer is
  recorded on the task and moves nothing.
- **Bounds.** A message carries its hop count, and both ends refuse work past
  `max_depth` (default 1), so work cannot loop. `meta` is a small signed
  str-to-str map that reaches the recipient's task verbatim. An instance's
  `import_hook` shapes or refuses peer work after trust has let it in, never
  before.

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
LRD adds what only it knows, as an allow-list. A run may write its work
directory, its outbox, in git its own branch (below), temp dirs and its
executor's config directory. Nothing else of the instance: not memory, the
board, the run log, the policy, the keys, the harness or the daemon's work
areas. Those the daemon executes or decides by, and a task that could write
them would act outside its confinement through the daemon.

An allow-list, because the other way round does not close. A writable data
directory with what matters denied has to name every file the daemon trusts,
including ones that do not exist yet (a new branch, a planted `commondir`), and
every round of review found one more. An instance inside a writable root
(`/tmp`, `$TMPDIR`) is refused at startup for the same reason: there, the
allow-list would allow it all.

**The daemon's git goes where LRD says, not where a work tree says.** The
daemon and the CLI run git, unconfined, in directories a confined task wrote:
they snapshot `state`, commit memory, merge dreams, check deliverables and push
the instance. Left to itself git finds its repository through the first `.git`
on the way up and a worktree's `commondir`, so a task that rewrote either would
choose the config the next command reads (`core.fsmonitor`, hooks, filters, a
remote). So a process first says which repositories it trusts (the instance
repo, standalone memory and state, the fleet repo, the target repository, the
framework; `instance_repo.trust_instance`), and every git command it then runs
is pinned to them (`core.git.locate`):

- `GIT_DIR` and `GIT_WORK_TREE` come from the trusted repository's own records.
  A linked worktree counts only if exactly one gitdir there names it back, its
  `.git` file names that gitdir, and that gitdir's `commondir` names the
  repository. Anything else is refused, never followed: a broken link in a
  dream's worktree must not resolve to the instance's `main`.
- Every command runs with fsmonitor, hooks, submodule recursion and replace
  refs off, and a nested repository is unstaged before any commit.
- The data directory is never a repository root. The instance repo is found by
  searching above it (`instance_repo.enclosing`), so a planted `data/.git` is
  never trusted.

**A task writes files, and in git only its own branch.** The sandbox is rendered
for each task from the directory it works in (`sandbox.git_grants`). The branch
comes from the layout, never from the worktree's `HEAD`, which the task can
write: `workspace/tasks/<id>` is `lrd/<id>` (its deliverable, of the target
repository or the framework), `workspace/evolution/worktrees/<name>` is
`evolve/<name>` (a proposal). Such a task may write its worktree's git
directory, that one ref with its lock and reflog, and an object directory of its
own (`GIT_OBJECT_DIRECTORY`, with the repository's store as a read-only
alternate). When the run ends the daemon takes its objects in through
`pack-objects | index-pack`, which names every object by hashing its content,
puts the worktree back on its branch and checks the branch is whole
(`git.adopt_objects`). A task that could write the shared store could store any
content under the name of an object `main` uses.

Nothing else in git is writable: the grant is that ref and that directory, and
inside the granted git directory its links back (`gitdir`, `commondir`) are
denied. A repository inside a writable root (a target under `/tmp`) gets no
grant and is denied whole: there, what is not denied is writable, and no deny
can name a branch that does not exist yet. A task's work in such a repository
is not committed. Every denied path exists before the settings are written: on
Linux, srt stands an empty file up on the host for a denied path that does not
exist.

An executor's own config directory (`~/.claude`, `CLAUDE_CONFIG_DIR`,
`PI_CODING_AGENT_DIR`) has to be writable, or the executor dies at startup.
What in it the operator's own unconfined sessions load and run is denied:
settings (hooks), `CLAUDE.md`/`AGENTS.md`, commands, agents, skills, hooks,
plugins, extensions (`sandbox.config_denied`). A missing one is created empty
first.

**What a run changes, the daemon changes for it.** A run's outbox
(`workspace/outbox/<work dir>`, `LRD_OUTBOX`, `core.outbox`) is the one place
it writes requests. Inside the sandbox (`LRD_CONFINED`) four commands leave one
there instead of writing:

| Command | The daemon (`orchestration/outbox.py`) |
| --- | --- |
| `lrd memory add` | records it through `add_entry`: name, area, budget, duplicates |
| `lrd bbs submit` | files it on this board only, pending a person; a `defect`/`gap` must reproduce again, confined |
| `lrd fleet send` | sends it as itself, under the task's id, to a verified peer; never `env:` work |
| `lrd fleet adopt` | adopts the procedure from the peer's own published tree |

The task is known from the outbox the request came out of, never from what it
says, so a lesson's source is the task that asked. Requests are done every tick
while the run lasts (one may be waiting on a peer's answer) and once more as it
ends, before its result is read, so delegated work parks the task. An outbox
that belongs to no running task is emptied unread. Nothing in an outbox is
followed: a request that is a link, a FIFO or a directory is dropped, and so is
an outbox turned into a link. Everything else that changes the instance
(`approve`, `evolution merge`, `skills create`, `memory remove`, connectors,
the vault) fails in a run, because it would have to write what the run cannot.

- A dream edits its worktree and never commits. The daemon checks that the
  worktree is still on the dream's branch, then commits it with the dream's
  final answer as the message, before admission.

**What runs unconfined around a task does not run in what the task wrote.** The
verifier runs under the task's own confinement: it executes what the task wrote
(a `conftest.py`, a Makefile). So does the reproduction triage checks before
filing a defect, which a judge wrote after reading a run's transcript. A
profile's `resolve:` command runs from the home directory, not the work
directory. When a run ends, whatever it left running in the background is
killed with its process group, and after the verifier, which ran with the same
grants, the worktree is put back on its branch again. Prompt overrides, which an experiment's branch
may carry, are rendered in a Jinja sandbox, and a policy is evaluated without
the builtins that reach the network or the daemon's environment (`http.send`,
`net.lookup_ip_addr`, `opa.runtime`).

What confinement does not cover: a process a run detached from its group
(`setsid`) outlives the run, and a run signs as the instance, since it reads the
identity key to sign its commits. With network access it could take the key.

Reads are allowed everywhere until denied. Instances that share a host can
therefore read each other's memory unless each one's `denyRead` names the others,
plus `~/.ssh`, `~/.aws` and every agent harness's transcript directory. This was
measured: a confined instance answered a question about a private service by
reading a sibling's memory, and in another run by finding the session transcript
that launched the service.

## Portability

An instance should be able to move to another host without anyone copying files.
The aim is that **an instance is a git URL plus 24 words**: the URL holds its
state, and the vault mnemonic unlocks its identity key.

### What an instance is made of

| Part                      | Where                            | Travels                                    |
| ------------------------- | -------------------------------- | ------------------------------------------ |
| Harness                   | the instance root                | yes, branch `main`, plus `evolve/*`        |
| Memory                    | `data/memory/`                   | yes, branch `memory`                       |
| Board, trust, people, log | `data/.bbs/`                     | yes, branch `state`                        |
| Transcripts               | `data/workspace/transcripts/`    | the working set only, branch `transcripts` |
| Identity key              | `data/private/keys/`             | inside the vault, encrypted, on `main`     |
| Executor login            | the executor's config dir        | no: each host logs in once                 |
| Worktrees, locks          | `data/workspace/`, `.bbs/locks/` | no: host-local by definition               |
| Deliverables              | `lrd/<task-id>` branches         | pushed to the target repo's own remote     |

### One repository, one branch per history

The harness, memory and state change at different speeds and through different
gates: the harness through gated `evolve/*` branches and probation, memory
through many small commits and dream trials, state through snapshots. On one
branch they would mix: a snapshot would sweep the board into a harness commit,
an evolution arm would carry memory with it, and a probation revert could roll
memory back. So each is an **orphan branch** of the instance repo, with no
common ancestor, checked out as a **worktree** where the code has always looked
for it:

```
my-agent/.git
├── main     → my-agent/              agent.md, skills/, policies/, config.yaml
├── memory   → my-agent/data/memory/  MEMORY.md, procedures/, world/
└── state    → my-agent/data/.bbs/    tasks/, results/, trust, people, runlog/,
                                      evolution/, dreams/, surfaces/
```

Each worktree has its own index and HEAD, so a memory commit, a state snapshot
and a harness merge never contend for one lock. One clone and one push move the
whole instance. `lrd create` and `lrd clone` add the worktrees before anything
writes into them, and a worktree is never laid over files already on disk:
those would have to be moved aside or overwritten, and either can lose a board.

`state` holds what used to be lost with the workspace: the run log, which
evolution, policy replay, forgetting and the survey all read, plus the running
experiment, merges on probation, a dream's trial and each chat bridge's cursor.
The run log is one file per day (`runlog/<day>.jsonl`). Git stores each changed
file whole, so one ever-growing log would be stored again in full at every
snapshot; split by day, a snapshot re-stores only today's.

Writers to `state` never commit. The daemon, the CLI and the gateway all write
the board, so every file is replaced by an atomic rename, and a task changes
folder by a rename too: a snapshot sees each file before or after a write, and
each task in exactly one folder. The run log is appended to, and a half-written
last line is skipped by its readers. The daemon commits `state` every 30
seconds when something changed, and once more on shutdown.

### Transcripts are a working set

Transcripts are read back for a short time only: triage reads a failed run's
transcript minutes after it fails, a parked task's resume reads its own for as
long as it is parked, and dreaming and the survey read recent runs. What a run
did with memory and how many tool calls it took are copied into the run log as
the run ends. So the transcripts that travel are those of parked tasks plus the
last few hundred runs, as a snapshot with no history: each push replaces the
`transcripts` branch with a fresh orphan commit, force-pushed. Older transcripts stay on the host they ran on.

Transcripts are the most sensitive data an instance holds: every file it read
and every command it ran. The instance remote must be private, and it is never
the fleet remote, which peers read.

### Moving

- **Push.** With `daemon.instance_remote` set, the daemon pushes `main`,
  `memory`, `state`, `transcripts` and the `evolve/*` and `archive/*` branches
  30 seconds after the last change, at most 5 minutes apart under steady load,
  and once more on shutdown. `lrd push` does it once, now. `main`, `memory` and
  `state` only fast-forward: a rejection means another host pushed this
  instance, and it is reported, never forced over. Experiment branches are
  forced and pruned. The daemon refuses a remote equal to the fleet remote.
  A successful push is not written to the run log, which is on `state`: that
  entry would itself be the next change to push.
- **Two hosts.** The normal move (`daemon --stop`, then `clone`) never runs two
  hosts at once, so two checks guard against the mistake instead of a lease:
  - A daemon refuses to start when the remote has commits on `main`, `memory`
    or `state` that its host lacks: the instance ran elsewhere after this copy
    was pushed, as when an old host is restarted after a move. `--force`
    overrides it for one start. An unreachable remote is reported and does not
    block.
  - A host whose push is refused because another host pushed stops claiming
    work, says so, and waits for a person. Tasks in flight finish.

  What is left: two hosts started from the same point and both running before
  either pushes. The first push, at most 5 minutes in, settles it, and only the
  loser's in-flight work is duplicated. A lease (a ref naming the host and an
  expiry, renewed by compare-and-swap) would close that window too. It was
  left out because it needs renewal, expiry, clock skew and a take-over path
  for a case that only a mistake produces.
- **Identity.** The identity key is a random ed25519 key, so no mnemonic can
  re-derive it. It is kept in the vault instead (`lrd vault init` does this, and
  `lrd vault keep-identity` does it for an existing vault). The vault is
  encrypted to an age key derived from the 24 words and committed on `main`, so
  it travels with the harness. `lrd push` warns when the key is not in it.
- **Config.** `config.yaml` travels on `main`. `config.local.yaml` beside it is
  merged on top and never committed (`.git/info/exclude`): paths, the sandbox,
  executor binaries, anything that only means something on one host.
- **Stop.** `lrd daemon --stop` sends the daemon its graceful signal and waits.
  The daemon lets tasks in flight finish, snapshots `state` and pushes. Then it
  checks that the remote holds `main`, `memory` and `state` as they are here.
- **Clone.** `lrd clone <url>` is a `git clone` plus the two worktrees and the
  transcript snapshot. Given the mnemonic (`LRD_MNEMONIC` or a prompt), it
  restores the identity key and checks its fingerprint against `agent.md`. It
  lists the absolute paths in `config.yaml` that do not exist on the new host,
  to be overridden in `config.local.yaml`. Work that was running is re-queued
  when the daemon starts. The executor's own login is per host, and the clone
  says so.

## What LRD does not build

- its own executor;
- vector search (keyword retrieval comes first, and its misses get measured
  before anything replaces it);
- self-modifying framework code. The framework changes through ordinary gated
  tasks and a human merge.
