# LRD: a walkthrough

![Tasks enter the loop, pass the verifier gate, and branch out to peers](assets/banner.png)

This guide explains what LRD is, how it works, and every feature it has — with a
worked example you can run end to end. Read it top to bottom the first time; the
[feature reference](#4-feature-reference) and [configuration](#5-configuration)
sections are meant to be come back to.

---

## 1. What LRD is

**LRD is an agent that manages a project over time and gets better at it.**

You point an LRD *instance* at a job — maintaining a repository, watching a system,
researching a topic — and send it goals. It executes them, judges its own results,
remembers what it learned, and periodically proposes improvements to *itself*. All of
that lives in git, so nothing it knows or decides is hidden from you.

What LRD deliberately does **not** do is run the model loop. Reading files, editing
code, running commands, calling an LLM — that is a solved commodity, and LRD rents it
from an executor (Claude Code, pi, whatever comes next) behind a small interface. The
principle is **own the novel, rent the commodity**.

What it owns instead is the part nobody else packages together:

| LRD owns                                                | Why it matters                                                                                                |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| An **evaluator that generates goals**                   | The loop closes itself: a mediocre result becomes the next task                                               |
| **A small memory in git, every lesson with its source** | A wrong lesson can be traced to the run that taught it                                                        |
| **Gated self-repair and harness evolution**             | A defect is fixed only against a command that fails now; a harness change merges only on a paired measurement |
| A **swappable executor**                                | The fast-moving part stays replaceable — a config line, not a rewrite                                         |

---

## 2. How it works

Three actors, one loop:

```
        ┌──────────────────────────────────────────────┐
        │  ORCHESTRATOR  (LRD — we build)              │
        │  queue · context · scheduling · git · locks  │
        └───────┬──────────────────────────┬───────────┘
   goal +       │                          │  result
   context      ▼                          ▼
     ┌────────────────────┐   ┌────────────────────────┐
     │ EXECUTOR (rented)  │   │ EVALUATOR (we build)   │
     │ Claude Code · pi   │   │ goal met? · follow-ups │
     │ does the work      │   │ (verifier outranks it) │
     └────────────────────┘   └───────────┬────────────┘
                                          │ follow-up goals
                                          └──────► back to the queue
```

A task's full journey:

1. **Queue** — a goal arrives (you, a webhook, cron, or the evaluator itself) and waits
   for approval.
2. **Context** — the orchestrator builds the prompt: identity, `MEMORY.md` verbatim, the
   memory entries the goal retrieves, the skills index.
3. **Execute** — the executor runs in an isolated working directory (a git worktree of
   the managed repo, when there is one).
4. **Gate** — if the goal defines a verifier (`pytest`, `make check`, …), it runs. On
   failure the task re-executes with the failure as feedback, up to a limit.
5. **Evaluate** — an LLM scores the result against the goal, seeing the *deliverable*
   (branch commits and diffstat), not just the executor's closing words.
6. **Record** — the result, transcript and run-log events are kept on the board and
   in `workspace/`. Runs do not write memory.
7. **Generate** — the evaluator may queue follow-up goals (depth-capped).

Around that loop sit three slower ones, each running as ordinary gated goals:
**self-repair** triages failed runs and files a defect only with a command that fails
now; **evolution** proposes a change to the agent's own harness and co-runs every goal
on both arms until the paired difference is decided; **dreaming** (off by default)
rewrites memory from transcripts and must win a paired trial before it merges.

---

## 3. Walkthrough

We'll create an agent that maintains a small repository, give it a task, watch the
whole loop, and inspect exactly what happened.

### 3.1 Prerequisites

```bash
uv tool install "lrd[tui] @ git+https://github.com/CyrilPeponnet/lrd.git@v0.8.10"

# An executor. Either:
#   Claude Code CLI  → https://code.claude.com        (best with Anthropic models)
#   pi               → npm i @earendil-works/pi-coding-agent  (25+ providers)
claude --version
```

### 3.2 A repository to manage

Any git repo works. For the walkthrough, a toy one:

```bash
mkdir -p /tmp/toy-calc && cd /tmp/toy-calc && git init
cat > calc.py <<'EOF'
def add(a, b):
    return a + b
EOF
cat > test_calc.py <<'EOF'
from calc import add
assert add(2, 3) == 5
print("OK")
EOF
git add -A && git commit -m "init: calc"
```

### 3.3 Create the instance

```bash
cd ~/projects
python -m lrd create calc-agent --role "maintainer of the toy-calc library" --skip-persona
cd calc-agent
```

You now have an instance: its own git repo holding `data/agent.md` (identity),
`data/skills/` (capabilities), `data/memory/` (its `memory` branch, for knowledge), and
`config.yaml`. **The instance is not the code it works on** — it is the agent's brain,
sitting beside the repo it manages.

### 3.4 Configure it

Edit `config.yaml`:

```yaml
agent:
  name: calc-agent
daemon:
  executor: claude_code          # or: pi
  executor_config:
    model: sonnet
    permission_mode: bypassPermissions # it must run tests and commit
  max_concurrent: 1
  target_repo: /tmp/toy-calc     # ← the repo it maintains
  evolution_every: 4             # low cadence so you can watch a proposal fire
  evolution_auto_merge: false    # harness changes wait for your approval
```

Initialize the task board:

```bash
python -m lrd bbs init
```

### 3.5 Send a goal

The `--verifier` is the quality bar: the task is not "done" until this command exits 0
in the working directory.

```bash
python -m lrd bbs submit data \
  "Add a multiply(a, b) function to calc.py with asserts in test_calc.py. \
   Run python3 test_calc.py, then commit." \
  --verifier "python3 test_calc.py"
# → Task submitted: task-20260825-101500-a1b2c3d4
```

Goals arrive **pending**. Approve it — this is your control point:

```bash
python -m lrd bbs tasks list --state pending
python -m lrd bbs tasks approve task-20260825-101500-a1b2c3d4
```

> To let the agent auto-approve its own maintenance, evolution and follow-up work,
> grant it delegated trust once:
> `lrd bbs trust add calc-agent <its-fingerprint> --level delegated`
> (`lrd status` prints the fingerprint.)

### 3.6 Run the loop

```bash
python -m lrd daemon --max-goals 1
```

You'll see the lifecycle:

```
╭─ LRD Daemon — Three-Actor Loop ─╮
│ Executor:    claude_code         │
│ Target repo: /tmp/toy-calc       │
╰──────────────────────────────────╯

▶ Add a multiply(a, b) function to calc.py… (task-20260825-101500-a1b2c3d4)
  ⌥ branch ready: lrd/task-20260825-101500-a1b2c3d4
  ✚ memory: patterns/arithmetic-function-pattern
■ success — Added multiply() with three assertions; tests pass.
```

### 3.7 Collect the work

The task ran in its own git worktree of `/tmp/toy-calc`, on its own branch. **The
branch is the deliverable** — LRD never merges it for you:

```bash
git -C /tmp/toy-calc log --oneline main..lrd/task-20260825-101500-a1b2c3d4
git -C /tmp/toy-calc diff main...lrd/task-20260825-101500-a1b2c3d4
# happy? merge it, or open a PR from it
```

Parallel tasks each get their own worktree and branch, so they never collide.

### 3.8 Inspect exactly what happened

```bash
python -m lrd bbs tasks show task-20260825-101500-a1b2c3d4
```

```
╭─ task-20260825-101500-a1b2c3d4 ──────────────────────────────╮
│ Goal:      Add a multiply(a, b) function to calc.py…         │
│ State:     completed                                         │
│ Executor:  ClaudeCode(sonnet) · evaluated by ClaudeCode(sonnet)│
│ Verifier:  python3 test_calc.py                              │
│ Timing:    …T10:15:00 → …T10:15:04 → …T10:17:22              │
╰──────────────────────────────────────────────────────────────╯

Result success
Added multiply() with three assertions; tests pass.

Evaluation score 0.92
Goal fully achieved: multiply(a, b) added to calc.py, three assertions…

Usage tokens in 24,102 · out 1,847 · $0.18 · 14 tool calls · 6 turns · 138s

           Timeline
  Time      Event              Detail
  10:15:04  task_start         {"goal": "Add a multiply…"}
  10:17:20  branch_ready       {"branch": "lrd/task-…"}
  10:17:22  outcome            {"outcome": "success", …}
```

Add `--transcript` for every turn and tool call, normalized to the same shape whether
Claude Code or pi did the work:

```bash
python -m lrd bbs tasks show <task-id> --transcript
#   #  Step            Tool   Content
#   1  💭 thinking            I'll read calc.py first…
#   2  🔧 tool_call     Read  {"file_path": "calc.py"}
#   3  ↩ tool_result         def add(a, b): …
```

### 3.9 See what it remembers

Runs don't write memory; a run's history is its result, transcript and run log. Memory
is the small set of lessons every run is given, on its own branch of the instance repo:

```bash
python -m lrd memory index                        # MEMORY.md — what every run sees
python -m lrd memory search "multiply"
python -m lrd memory add "calc.py tests live in test_calc.py" --file procedures/calc
git -C data/memory log                            # every change: <type>: summary, Trigger:, Evidence:
hive --hive data/memory serve                     # the lessons in the browser, with their sources
python -m lrd bbs tasks stats                     # tokens/cost/tool calls per executor
```

An entry is one line with its source (`[source: task:<id>; added: <date>]`), so a wrong
lesson can be traced to the run that taught it.

### 3.10 Let the loops run

Send more goals and keep the daemon running. With `evolution_every: 4` a proposal is
queued after the fourth goal; from then on every ordinary goal runs twice, once on the
baseline harness (which delivers) and once on the experiment (which is only counted):

```
  ⑂ evolution proposal queued: auto-…
  ⑂ paired: baseline, auto-…
```

A verdict needs 47 paired goals (`EVOLUTION_MIN_GOALS`), so on a toy repo you will
watch the pairs accrue rather than a merge land. Inspect and decide as the operator:

```bash
python -m lrd evolution list                     # what's running, pairs so far
python -m lrd evolution show auto-20260825-1812  # hypothesis, paired interval, full diff
python -m lrd evolution merge auto-20260825-1812 # apply a parked verdict
python -m lrd evolution kill auto-20260825-1812 --reason "not convinced"
```

That is the whole system: goals in, branches out, and the agent's own harness changing
only when a paired measurement says it should.

---

## 4. Feature reference

### Executors (swappable)

An executor is a black box behind one interface (`lrd/engine/base.py`): given a goal, a
working directory and context, return an outcome. Two adapters ship:

| Adapter       | Command                                 | Use it for                                                                                                                    |
| ------------- | --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `claude_code` | `claude -p --output-format stream-json` | Anthropic models (the harness is tuned for Claude)                                                                            |
| `pi`          | `pi --mode json`                        | everything else — OpenAI, DeepSeek, Gemini, Groq, xAI, OpenRouter, local llama.cpp (~25 providers via `--provider`/`--model`) |

**An instance defines named profiles and routes tasks between them:**

```yaml
executors:
  fast: {adapter: pi, model: haiku, description: "Cheap. Mechanical edits."}
  deep: {adapter: claude_code, model: sonnet, description: "Strong reasoning."}
executor: deep              # default profile
evaluator: fast             # profile that scores and judges
executor_policy: detect     # default | detect | llm
```

Which profile runs a task, highest precedence first:

1. **the task said so** — `lrd bbs submit … --executor deep`
2. **the policy** — `detect` reads the managed repo's conventions (`CLAUDE.md` →
   a claude_code profile, `AGENTS.md` → a pi profile, because an executor that reads a
   repo's instructions natively does better work in it); `llm` asks a model to pick,
   given each profile's `description`
3. **the default profile**

The evaluator and the judge draw from the same pool by name, so a model is configured in
exactly one place. `lrd executors` shows the profiles, their roles, and the active policy.

#### Racing executors (tournaments)

Not sure which executor suits a goal? Run several and let the judge decide:

```bash
lrd bbs submit data "refactor the parser" --compete fast,deep --verifier "pytest -q"
```

Each competitor gets **its own worktree and branch** (`lrd/<task-id>-<profile>`), runs
concurrently, and passes through the same verifier gate — a candidate that fails its gate
loses on evidence, not opinion. The judge then weighs, in order: did it deliver at all,
the quality of the diff, and **cost** — a materially cheaper result of equal quality is
the better result, which is why per-candidate token and cost data matters.

The winner's branch becomes the deliverable and its run continues through evaluation and
memory as normal. **Losing branches are kept** — they are what the verdict was made from.
The decision, every candidate's usage, and the tournament's *total* cost land in the run
log and the memory event, so a feature that multiplies spend also reports it.

`max_compete` (default 3) caps the fan-out; a tournament still occupies one task slot, so
a race of N runs N CLIs at once. Without a usable judge, the objectively best candidate
wins: delivered, gate passed, cheapest.

A branch carrying build artifacts (`__pycache__`, `node_modules`) counts against a
candidate — LRD deliberately does not filter what an executor commits, because keeping
those out is the managed repo's `.gitignore` job. In a real race this decided the winner.

#### Adding an executor without writing code

The `command` adapter turns any agent CLI into an executor from configuration alone. It
needs three things from the CLI: a one-shot non-interactive invocation, the answer on
stdout or in a file, and a meaningful exit code. Configurations verified against each
CLI's own documentation:

```yaml
executors:
  # Claude Code — flag context, stream-json events
  claude:
    adapter: command
    command: [claude, -p, --output-format, stream-json, --verbose, --model, "{model}", "{goal}"]
    model: sonnet
    context: {mode: flag, arg: --append-system-prompt}
    parse:
      format: jsonl
      final: {match: {type: result}, text: result}
      usage: {cost_usd: total_cost_usd, input_tokens: usage.input_tokens}

  # OpenAI Codex — reads AGENTS.md, writes its final message to a file we name
  codex:
    adapter: command
    command: [codex, exec, --json, --sandbox, workspace-write, "{goal}"]
    context: {mode: file, path: AGENTS.md}
    output: {mode: file, arg: --output-last-message}
    parse: {format: jsonl, usage: {input_tokens: usage.input_tokens}}

  # DeepSeek Harness — plain text only; model comes from the environment
  dsh:
    adapter: command
    command: [dsh, --profile, headless, "{goal}"]
    context: {mode: file, path: AGENTS.md}
    env: {DSH_MODEL: "{model}"}
    model: deepseek-chat
```

A placeholder with no value drops its own argument, so one template shape serves CLIs
with and without a `--model` flag. **Fidelity follows the CLI**: plain mode gives you
outcome and summary — enough for the gate, the deliverable check, memory, evolution and
tournaments — while `parse` adds tokens, cost and turn-level transcripts where the CLI
emits them. dsh emits none of that, so it never gets it; that ceiling is dsh's, not LRD's.

Write a Python adapter (implement `execute()`, register it in
`lrd/engine/executors/__init__.py`) only when a CLI needs knowledge that would be
miserable as YAML — as `claude_code` and `pi` do. Either way, the contract suite in
`tests/engine/` is what it must pass. Execution policy (permission mode,
turn and cost limits) lives in the adapter, never in the orchestrator. Every run has a
hard `task_timeout` — a hung CLI is killed as a process group and reported as a failure.

### Task queue

A file-based board (`data/.bbs/`) with an explicit lifecycle: pending → approved →
running → completed. Work enters from you (`bbs submit`), a webhook, cron, or the
evaluator. Approval is a real gate; delegated trust turns it off per submitter. Tasks
orphaned by a killed daemon are requeued at startup.

### The gate (verifiers)

`--verifier "<command>"` makes a goal objectively checkable. It runs in the task's
working directory after execution; on failure the task re-executes with the verifier's
output as feedback (`max_gate_retries`, default 2), then fails for real. The verifier's
command string is shown to the executor on failure, so a check that contains the expected
answer gives it away — put private checks behind a script. A gate that `cd`s elsewhere
grades another tree; LRD warns about both.

### The evaluator

After every run, one judgement call: **was the goal met** (`goal_met`), and what should
happen next. It reads the deliverable's git evidence, not only the executor's summary.
A verifier, when the task has one, overrules it. Follow-up chains are depth-capped
(`max_followup_depth`); system jobs never spawn follow-ups. The evaluator writes no
memory.

### Memory

Memory is a branch of the instance repo with an index and two areas:

```
data/memory/
├── MEMORY.md          # given verbatim to every run, ≤ 2,000 characters
├── procedures/        # how to do things — shared with peers (`lrd fleet adopt`)
└── world/             # facts about this deployment — local
```

- **An entry is one line with its source**: `- <lesson> [source: task:<id>; added: <date>]`,
  plus `pin: true` (never forgotten) or `seen: <n>`. Adding a fact that is already there
  adds its source to the existing entry instead of duplicating it.
- **Each run gets** `MEMORY.md` plus the entries its goal retrieves (≤ 1,500 characters).
  Everything else is reachable with `lrd memory search` / `show`.
- **Runs don't write notes.** `lrd memory add` is for what a person asked to remember;
  inside a task, `LRD_TASK_ID` becomes the source. Everything else is dreaming's job.
- **Usage is logged, not stored**: each run records which entries it was given or read
  (`memory_used` events), and that is what decides whether an entry may be forgotten.

The lessons are kept in a [Hive](https://github.com/CyrilPeponnet/hive) notebook, one
item per lesson and a topic per file; `procedures/` and `world/` are rendered from it for
runs and never committed. Read or correct memory with Hive's tools
(`hive --hive data/memory list`, `hive edit <item> '…'`): the next run sees the change.
Editing a file by hand works too; it is read back into the hive on the next write.

`lrd memory check` reports budget, links and sources. Writes are serialized by a lock that
spans processes, so a task's `lrd memory add` is ordered against the daemon's own commits.
`lrd memory migrate` converts the old entities/patterns/events format once.

### Skills

`SKILL.md` files following the [Agent Skills open standard](https://agentskills.io/specification),
which Claude Code, Codex, pi, Cursor and 20+ other harnesses read. LRD owns them on disk
and indexes them; the executor loads and follows them natively — `lrd skills list|show|create`.

The standard allows six frontmatter fields (`name`, `description`, `license`,
`compatibility`, `metadata`, `allowed-tools`) and compliant loaders **reject anything
else**, so LRD's own keys live inside `metadata` as strings — `lrd-triggers`,
`lrd-requires`. `lrd skills create` writes this shape, and the shipped skills are
validated in CI against `skills-ref`, the standard's reference implementation. The
practical effect: a skill an LRD instance authors can be dropped into any of those
harnesses, and any skill from the ecosystem can be dropped into an instance. Skills
written before this (top-level `triggers:` lists) still load.

**Capability gating.** A skill may declare what it needs to work —
`metadata.lrd-needs: "cmd:kubectl, env:KUBECONFIG"`. Before each run LRD probes the
environment (`cmd:` on PATH, `env:` set and non-empty, `net:host:port` reachable) and
**stages only the skills that can actually run** into a directory the harness discovers
natively — `.claude/skills/` for Claude Code, `--skill` paths for pi. Tokens that cannot
be probed (`cluster:prod`, `gpu:cuda`, `repo`) fail closed until asserted in
`daemon.capabilities`, because a skill that cannot work wastes a run and scores the
harness for a missing tool. Withheld skills are logged (`skill_withheld` in the run log)
and shown by `lrd skills list`, never dropped silently.

The stage lives under `data/workspace/skills-stage/`, outside the repo a task is working
in, so a run never finds untracked files in the tree it is committing. Skills are copied
there rather than linked: a harness that walks without following symlinks would find
nothing, and a copy also stops a task editing the real skill — harness changes belong to
the evolution gate.

The shipped skills document LRD's own operations as **CLI calls, never Python**. The CLI
is covered by the test suite, works from a task's working directory, and holds the
invariants (commit grammar, writer lock, worktree isolation) that raw API calls bypass;
Python in a skill is reserved for systems LRD does not own. `tests/foundation/
test_skill_templates.py` enforces this: it parses every documented `lrd ...` command
against the real parser, so a renamed flag fails the build instead of an agent's task.

### Policy: the decisions LRD can improve about itself

LRD rents the agent loop, so its own code splits into *plumbing* — where evolution buys
nothing and a mistake stops everything — and *decisions*, where evolution pays. The
decisions live in `data/policies/`: instance state that happens to be a Rego bundle —
`rules.json` is a lookup from a goal's `kind` to an ordered list of profiles, which is what
every policy written here has amounted to. A Python `policy.py` still loads for
compatibility, but the bundle wins where both exist, because loading the Python one
executes it,
evolving through the same branch-and-gate machinery as skills.

```python
from lrd.runtime.policy import Policy as Base

OPEN_ENDED = ("design", "architect", "refactor", "investigate")


class Policy(Base):
    def competitors(self, context):
        """Race only when approaches could genuinely differ."""
        goal = str(context.get("goal", "")).lower()
        return super().competitors(context) if any(w in goal for w in OPEN_ENDED) else []
```

**Policies decide; they never act.** A method takes a JSON-shaped context and returns a
choice, so the worst a bad policy can do is choose badly — observed, scored and
revertible. Anything it does not override keeps the default, which is exactly what LRD
did before policies existed.

**Replay is what makes this cheap.** A tournament records what each executor delivered
and what it cost, so for any *subset* of them the outcome is already known and an
alternative policy can be scored for nothing:

```bash
lrd policy show
lrd policy replay --candidate data/workspace/evolution/worktrees/auto-20260917/data
# incumbent (default):     0.500 over 6 episodes (6/6 delivered, 100% of fan-out)
# candidate (…/policy.py): 0.800 over 6 episodes (6/6 delivered,  40% of fan-out)
# ✓ candidate is ahead by +0.300 — it would pass the replay gate
```

Scoring uses mechanical facts only — delivery and cost. Nothing consults a model, and
the scorer sits in framework code precisely so a policy cannot influence what measures
it. The gate runs *before* the judge, so a candidate that loses on history never costs
live traffic or an LLM call.

Two honest limits. Replay only compares options that actually ran — a policy that would
have raced someone nobody raced is reported as skipped, never guessed — so it answers
"could we have reached this for less?", not "what else was out there". And it cannot
score a persona or skill change at all, because the recorded runs came from the old
harness; those keep the canary and the judge.

Because replay needs races to compare, `daemon.explore_every: N` races an unasked goal
every Nth task to build the history. It is **0 by default**.

**A merge is not final when it lands.** It goes on probation: ordinary goals accrue
against the harness's own pre-merge baseline, and a merge that scores materially worse is
**reverted by a commit**.

```
$ lrd evolution list
                  On probation
┃ Merged    ┃ Since merge      ┃ Before merge   ┃
│ auto-demo │ n=1/3 score=0.70 │ n=5 score=0.80 │
```

That is the only gate that can be right when the others were wrong — replay and the judge
both reason about a fixed past, and a policy meets traffic it has never seen only after it
merges. Two refusals worth knowing: a merge with no baseline to compare against is retired
unjudged rather than undone on a guess, and a conflicted revert keeps watching rather than
quietly leaving the regression in place.

Retired branches are renamed `archive/<name>` instead of deleted — a policy that loses
against today's workload may win against next month's, and re-deriving it costs a cycle.

Design: [DESIGN.md](DESIGN.md#policy).

### Fleet: instances federating with each other

Two constraints shape it: **nothing to operate** and **nothing exposed**. So federation is
pull-based state in a git remote — a private forge repo, a bare repo over a tailnet,
Radicle, or a bare repo on disk for testing. No instance ever listens.

```yaml
daemon:
  connectors:
    fleet:
      remote: git@github.com:you/lrd-fleet.git   # any git remote
      poll: 30
```

Each agent owns exactly one ref, `refs/lrd/<agent-id>`, and writes nothing else. Since
`git push` is atomic per ref and distinct refs never conflict, there is no contention, no
retry loop and no merge at any fleet size — the fleet's view is a fold over peers' refs,
where nobody writes bytes anyone else writes. The refs live outside `refs/heads/`, so
nothing is checked out and `git branch` stays empty.

```bash
lrd fleet sync                              # fetch, import work addressed here, publish
lrd fleet peers                             # who is out there, and are they verified
lrd fleet send atlas-k8s "roll out v2" --verifier "kubectl rollout status ..."
lrd fleet card                              # the A2A AgentCard this instance publishes
```

The card is an **A2A `AgentCard`** verbatim, with LRD's parts under `x-lrd` — fingerprint,
public key, capability tokens, executors. It advertises only the skills this instance can
actually run, so a peer's "who can do this?" is answerable. If an instance ever *should*
be reachable, that same file goes behind a host unchanged.

Two checks gate everything imported, and both must pass:

1. the card's **signature** verifies (it was not tampered with), and
2. the signing key **is** the identity claimed — its fingerprint matches, and matches what
   the trust store recorded.

Then trust decides *who may queue work*, never what content may do: `delegated` lands
approved, `trusted` lands pending for a human, anything else is refused (and picked up
later if you grant trust). An imported task is an ordinary task — same verifier gate,
worktree isolation and evaluator scoring as local work.

**Trust that grows organically.** Deciding trust pair by pair is N² decisions, so two
mechanisms grant it without one — and neither is transitive trust, because no agent ever
inherits another's *opinion*:

|                               | How it works                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Lineage** (`lineage_trust`) | The agent that created me, and the agents I created. Read from **my own** `lineage.yaml`, which recorded their fingerprints at creation — a peer's claim about its own lineage is not evidence. Depth 1 only: a sibling is a stranger, since trusting one means trusting my parent's judgement about a third party. Defaults to `trusted`, so family is *heard, not obeyed* |
| **Roster** (`authority`)      | One membership document, signed by the fleet's authority and published in the authority's own ref. Members honour it only if they pinned that authority's fingerprint — the roster is signed separately from the card, so write access to the remote is not enough to admit an agent                                                                                        |

```bash
lrd fleet roster add worker-b SHA256:… --level delegated --note "batch jobs"
lrd fleet roster list
lrd fleet peers          # the "Why" column says explicit, roster, lineage or none
```

Resolution is explicit-first: whatever a local operator set with `lrd bbs trust` wins, a
denial included. Then the roster, then lineage. A fingerprint that disagrees with the
record is refused at every level, so reusing a trusted agent's *name* gets nothing.

Acceptance is recorded in git, not the workspace, so a wiped workspace cannot cause a
peer's task to run twice.

**Capability, and who gets the work.** The card is rebuilt every cycle and published only
when it changed, because capability drifts: a tool gets installed, a skill is imported or
withheld, the queue fills and drains. It carries no timestamp, so "did anything change?"
is a byte comparison — which keeps an idle fleet at zero commits per poll and makes
`git log -p <ref> -- card.json` a readable history of what an agent gained and lost.

```bash
lrd fleet send --needs cmd:kubectl "roll out release v2"
# › atlas-k8s chosen: skill match 0.36, queue 0
```

Selection splits along what each side actually knows. **Capability is self-knowledge** —
only the agent knows whether kubectl is installed or how much work is queued — so peers
advertise it. **Who should do the work** is the sender's call: filter to peers that can
run it at all, then rank on skill match and queue depth. Ranking on *evidence* (who has
actually succeeded at this kind of goal) is the next step and slots in as another sort
key.

Nothing compels anyone. If work arrives declaring `needs` this instance cannot satisfy,
it is **declined rather than failed** — costing a cycle instead of a wasted run and a bad
score on work that was never ours. That refusal is the channel through which a peer's
private knowledge of itself reaches the sender.

**Asking several peers at once.** A task may send one `--intent ask` to each of several
peers in one turn. It parks, and resumes **once**, when every ask is resolved: answered,
failed, declined with nowhere else to go, or past its `--deadline`. The resumed run gets
every answer, and a missing one reads `no answer from <peer> (<why>)`. An answer that
arrives after that is recorded on the task (`lrd bbs tasks show`) and resumes nothing.
A task waits on everything it has open at once: asks, delegates and questions to a
person (`lrd ask`). Whichever answer comes last, a peer's result or a person's
`lrd answer`, moves it on once, with every answer. Nothing moves while the run that sent
the work is still going: a deadline that passes mid-run is settled when the task parks.

A `delegate` hands the whole job over, so when everything open was a delegate:

| peers delivered | no verifier                  | verifier                       |
| --------------- | ---------------------------- | ------------------------------ |
| all             | completes with their results | resumes here; the gate decides |
| some            | fails, naming who did not    | resumes here; the gate decides |
| none            | fails with the reasons       | fails with the reasons         |

A delegate past its deadline, or refused with no other peer to try, counts as not
delivered. A task handed over once is not handed over again: the rest of the job is done
here.

```bash
lrd fleet send --peer eu-1 --intent ask --deadline 5m --needs cluster:eu-1 \
  --meta surface=teams --meta thread=19:abc "Load on eu-1?"
```

`--meta key=value` (at most 16 keys, 512 characters a value) reaches the peer's task
verbatim, for a surface that wants to know where work came from. Every message counts its
hops, and an instance refuses to send or import work beyond `max_depth` (default 1, so
work a peer sent cannot be sent on and no loop can form).

```yaml
daemon:
  connectors:
    fleet:
      remote: git@github.com:you/lrd-fleet.git
      poll: 30
      max_depth: 1                 # hops a piece of work may travel
      readdress_after: 1800        # offer silent work to another peer after this long
      import_hook: "/usr/local/bin/shape-peer-work"   # optional, see below
      import_hook_timeout: 30
```

**The import hook** gives an instance its own say over peer work before it is queued. It
runs after every other check (verified, trusted, needs met, depth, deadline and meta in
limits), so it can shape or refuse work but never admit work trust refused. It reads one
JSON object on stdin (`from`, `fingerprint`, `trust` and the `message`) and prints one:
`{"goal": …, "context": …, "executor": …}` to rewrite any of those, `{"action": "refuse",
"reason": …}` to decline, or nothing to accept unchanged. A hook that fails imports and
refuses nothing; the message is offered again on the next poll, and the daemon prints
the error once. A hook past its timeout is killed with everything it started. A refused
message is not shown to the hook again. The contract is in
`lrd/federation/import_hook.py`.

An idle fleet costs one `git ls-remote` per poll: the fetch runs only when a ref moved.

Design: [DESIGN.md](DESIGN.md#fleet).

### Dreaming

Off by default (`dream_every: 0`); `lrd memory dream` queues one by hand. A dream is an
ordinary goal on a worktree of the memory branch (`workspace/memory-jobs/`) that rewrites
memory from recent transcripts. It merges only after two gates:

1. **Admission** — the result is well-formed, no pinned entry is lost, and no entry a run
   used within `forget_after` runs is removed.
2. **Trial** — the admitted dream moves to `mem/trial`, and every ordinary task runs one
   extra arm with the dream's memory. After `dream_trial_pairs` (20) pairs a rule fixed in
   advance decides: any loss on verified tasks discards it; a significant win merges it;
   otherwise it merges only if tool calls rise no more than 5%. `lrd memory trial` shows
   where it stands. Discarded dreams are kept as `archive/mem-<stamp>`.

It is off because, measured, admitted dreams taught habits that cost 14–30% more tool
calls at no gain in correctness ([DESIGN.md](DESIGN.md#dreaming)).

### Self-repair

Every failed task — and every success that cost a multiple of the recent median tool
calls — is triaged by a judge: did the harness cause this, and what command shows it?
The verdict is `defect` (something broken), `gap` (something missing), `investigate`
(real, but the fix is a guess) or `none`. A defect or gap is filed only if its
reproduction command **fails now**; it is then an ordinary task against `framework_repo`
with that command as its verifier. An investigation produces a finding, never a change,
and at most `max_open_investigations` (1) are open at a time. You can file one yourself:

```bash
lrd bbs submit data "memory search crashes on an empty query" \
    --kind defect --verifier "lrd memory search ''"
```

`--kind defect|gap` refuses a verifier that already passes.

### Evolution (the harness improves itself)

What evolves is *state, not the binary*: persona, skills, prompts, tool policy (under
`tools:` in `agent.md`) — never framework code.

1. **Check** — a proposal's own verifier is `lrd evolution check <name>`: skills that
   would not load, a persona that does not parse, code that does not compile, always-on
   text past 4,000 characters.
2. **Propose** — on cadence (`evolution_every`), a goal edits harness files in a worktree
   on `evolve/<name>`; its commit subject is the recorded hypothesis. One experiment at a
   time.
3. **Pair** — every ordinary goal runs on the baseline and on the experiment, same task,
   same minute (`evolution_paired`). Only the baseline delivers.
4. **Judge** — after 47 pairs the review reads the paired difference in tool calls (an
   anytime-valid interval) and the paired verified rate, and rules **merge / kill /
   continue**. An experiment that cannot win is stopped without a judge.
5. **Probation** — a merge is watched for another 47 goals against the pre-merge
   baseline and reverted by commit if it scores worse.

With `evolution_auto_merge: false`, a merge verdict waits for `lrd evolution merge|kill`.
Mechanical limits, never judged: the **immutable base** (a diff outside the harness paths
is killed), one branch, a 7-day expiry. A change to `config.yaml` is not measured — no arm
runs its branch's config — and the review is told so. Retired branches are renamed
`archive/<name>`.

### Managing a repository

Set `target_repo` and each task runs in its own worktree of that repo on an
`lrd/<task-id>` branch. The branch is the deliverable — PR-ready, never auto-merged. A
task that commits nothing fails the **deliverable check** regardless of what its summary
claims (a task that legitimately needs no change records an empty `chore:` commit).

### Audit trail

The **durable record** is `.bbs/`, the instance repo's `state` branch: each
task, its result and evaluation, the trust and people files, and the **structured run
log** (`runlog/<day>.jsonl`, one line per lifecycle event). The daemon commits it every 30
seconds when something changed, and once more on shutdown. Uncommitted, in
`data/workspace/`: **transcripts** in two forms — the adapter's raw stream and a normalized,
executor-agnostic turn-by-turn trace. `lrd bbs tasks show [--transcript]` stitches them;
`lrd bbs tasks stats` aggregates tokens, cost and tool calls per executor.

### Instances and lineage

One instance per project. Instances are created from a parent (`lrd create`), inherit
its skills and framework via git subtree, carry an Ed25519 identity, and track lineage.
`lrd update --check|--pull` pulls framework updates; `lrd contribute` pushes
improvements upward; `lrd lineage --tree` shows the family.

An instance is one git repository: the harness on `main`, memory on `memory`, and the
board, run log and registries on `state`. To keep a copy elsewhere, point it at a
**private** remote:

```yaml
daemon:
  instance_remote: git@github.com:you/my-agent-instance.git
  push_transcripts: 200   # recent transcripts that travel with it; 0 for none
```

The daemon then pushes 30 seconds after the last change (at most 5 minutes apart) and on
shutdown; `lrd push` pushes now. Never use the fleet remote here: peers read it, and
this carries memory and transcripts.

**Moving an instance to another host:**

```bash
# once, on the old host: keep the identity key in the vault (vault init does it too)
lrd vault keep-identity

# on the old host: finish, commit, push, and confirm the remote has it all
lrd daemon --stop

# on the new host (LRD_MNEMONIC set, or typed at the prompt)
lrd clone git@github.com:you/my-agent-instance.git my-agent
cd my-agent && lrd daemon
```

The clone restores the identity key from the vault and checks its fingerprint. Host-only
settings (paths, the sandbox, executor binaries) go in `config.local.yaml` next to
`config.yaml`. It is merged on top and never committed, and the clone lists the paths
from the old host that need one. The executor logs in once per host.

### Vault

Secrets encrypted at rest with SOPS + age in `data/private/secrets.sops.yaml`, keyed from a
BIP39 mnemonic — no key file on disk; the 24 words are the backup. `lrd vault
init|set|show|export`.

The age identity is derived deterministically (`core/vault.py`): PBKDF2-HMAC-SHA512 over
the normalised mnemonic with salt `"mnemonic" + passphrase` (2,048 rounds, 64 bytes, as in
BIP39), then HKDF-SHA256 (empty salt, info `age-encryption.org/v1/identity`) to 32 bytes,
Bech32-encoded as `AGE-SECRET-KEY-1…`. Same words and passphrase, same key.

### Federation (optional)

Covered in [Fleet](#fleet-instances-federating-with-each-other) above.

---

## 5. Configuration

Everything lives under `daemon:` in `config.yaml`. Unknown keys are ignored; every field
below maps 1:1 to `DaemonConfig`.

```yaml
agent:
  name: my-agent

daemon:
  # Executor
  executor: claude_code        # claude_code | pi
  executor_config:             # passed to the adapter
    model: sonnet              #   claude_code: model, permission_mode, max_turns, max_budget_usd
    permission_mode: bypassPermissions  # plan/acceptEdits cannot run commands or commit
  task_timeout: 1800           # hard kill per run (seconds)

  # Execution
  max_concurrent: 3            # parallel tasks
  max_gate_retries: 2          # re-runs when a verifier fails
  target_repo: ""              # repo to manage → per-task worktrees on lrd/<task-id>
  max_followup_depth: 3        # evaluator follow-up chain limit

  # Evaluation
  enable_evaluation: true

  # Memory maintenance (dreaming)
  enable_maintenance: true
  dream_every: 0               # goals between dreams; 0 = never (the default)
  forget_after: 100            # an unpinned entry unused for N runs may be forgotten
  dream_trial_pairs: 20        # paired tasks a dream is tried on before it merges

  # Self-repair
  enable_self_repair: true
  framework_repo: ""           # where repairs go; default: the lrd/ subtree
  max_open_investigations: 1

  # Harness evolution
  enable_evolution: true
  evolution_every: 50          # goals between proposals
  evolution_paired: true       # co-run every goal on both arms (leave on)
  evolution_auto_merge: true   # false → merges wait for `lrd evolution merge`

  # Inputs
  connectors:
    webhook: {port: 8080}
    cron:                      # needs the cron extra: lrd[cron]
      schedules:
        - {schedule: "0 * * * *", goal: "hourly maintenance"}
```

A schedule carries what a submitted task does. Only `schedule` and `goal` are needed;
an unknown key or a bad value leaves that schedule out with a warning. The daemon
re-reads the schedules when `config.yaml` changes.

```yaml
        - task_id: nightly-sweep        # names the schedule; its tasks come from cron:nightly-sweep
          schedule: "0 2 * * *"
          goal: "Run the sweep playbook"
          timezone: UTC                 # the zone the expression and the day are read in; default local
          executor: pi-fast             # profile to run on
          verifier: "python3 /srv/checks/sweep.py"
          kind: sweep
          context: {scope: all}         # becomes the task context, with the firing's facts under `cron`
          metadata: {owner: ops}        # copied into context.cron.metadata
          overlap: skip                 # or skip_if_running: true; skip while the last run is unfinished
          max_per_day: 1                # 0, the default, is no cap
          priority: normal
          enabled: true
```

A skipped firing is logged as a `cron_skipped` run-log event with the reason.

---

## 6. CLI reference

Every command takes `--data-path`, defaulting to `$LRD_DATA_PATH` and then to `./data`.
LRD exports `LRD_DATA_PATH` (and puts its own `bin` on `PATH`) for every subprocess it
spawns, so a plain `lrd ...` inside a task works from that task's working directory —
which is a worktree, never the instance root. This is what lets skills document commands
instead of code.

### Shell completion

Worth enabling — it completes the things nobody types from memory: **task ids**,
experiment names, skill names and memory addresses, read live from the instance at
`--data-path`.

```bash
lrd completion zsh    # prints the snippet; also: bash, fish
eval "$(lrd completion zsh)"          # try it now
echo 'eval "$(lrd completion zsh)"' >> ~/.zshrc   # keep it
```

```
$ lrd bbs tasks show <TAB>
task-20260825-183401-b32e1867  task-20260825-175419-2e1061f1
$ lrd evolution merge auto-<TAB>
auto-20260825-181203  auto-20260825-182319
```

`approve`/`reject` complete only *pending* tasks — the ones they actually accept.

If TAB shows file names instead of commands, ask LRD why:

```bash
lrd completion --check
# ✓ `lrd` on PATH: …/.venv/bin/lrd
# ✓ argcomplete is installed for the interpreter running this command
# ✓ completion protocol answers: … → 8 candidates for 'lrd bbs …'
```

The shell runs whichever `lrd` is on **PATH** when you press TAB — not the one you
typed `lrd completion` with. A stale or broken install there answers nothing and the
shell silently falls back to files. If all three checks pass, the backend is fine and
the shell just hasn't registered it: run the `eval` in *that* shell (after
oh-my-zsh/compinit, not before), then `hash -r`. If a setup attempt failed earlier in
that same session, **open a fresh terminal** — a half-applied attempt can leave the
completion system in a state no amount of re-running fixes.

To keep it, add to `~/.zshrc` *after* oh-my-zsh loads:

```zsh
command -v lrd >/dev/null && eval "$(lrd completion zsh)"
```

### Commands

Generated from the command registry; `lrd <command> --help` has the details.

```
lrd answer <message_id> <value> [--as …]   # Answer a question a task asked
lrd ask <question> [--options …] [--to …]   # Ask a person a question from inside a task, then end your turn
lrd bbs connector add cron <schedule> <goal> [--task-id …] [--executor …] [--verifier …] [--timezone …] [--overlap …] [--max-per-day …]   # Add cron schedule
lrd bbs connector add webhook [--port …] [--host …] [--secret …]   # Add webhook connector
lrd bbs connector list   # List configured connectors
lrd bbs connector remove <connector_name>   # Remove a connector
lrd bbs init   # Initialize BBS and publish BotCard
lrd bbs results   # Show task results
lrd bbs submit <target> <goal> [--context …] [--priority …] [--verifier …] [--repro-cwd …] [--kind …] [--needs …] [--executor …] [--compete …]   # Submit a task to another agent
lrd bbs tasks approve <task_id>   # Approve a pending task
lrd bbs tasks list [--state …] [--source …] [--from …] [--json]   # List tasks
lrd bbs tasks move <task_id> <move>   # Move a queued task up, down, to the top or the bottom of the queue
lrd bbs tasks reject <task_id> [--reason …]   # Reject a pending task
lrd bbs tasks show <task_id> [--transcript] [--full]   # Inspect a task: record, result, evaluation, timeline, transcript
lrd bbs tasks stats [--json]   # Usage and outcome totals across tasks, per executor
lrd bbs trust add <agent_id> <fingerprint> [--level …] [--note …]   # Add trust for an agent
lrd bbs trust list   # List trusted agents
lrd bbs trust remove <agent_id>   # Remove trust for an agent
lrd completion [shell] [--check]   # Shell completion setup (bash, zsh, fish)
lrd contribute [--target …] [--branch …]   # Contribute to parent/root
lrd create <name> [--role …] [--parent …] [--output …] [--skip-persona]   # Create new LRD instance
lrd daemon [--connectors …] [--max-goals …] [--executor …] [--max-concurrent …] [--no-evaluation]   # Run in daemon mode
lrd evolution check [name]   # Check that a harness will load: skills, persona, code, size, leaks
lrd evolution kill <name> [--reason …]   # Kill an experiment, recording why
lrd evolution list [--json]   # List active experiments
lrd evolution merge <name> [--force]   # Merge an experiment into the harness (applies a parked verdict)
lrd evolution show <name> [--point …] [--history …]   # Show one experiment's hypothesis, stats, and diff
lrd executors   # List executor profiles and how tasks are routed
lrd fleet adopt <peer> [procedure]   # Take a peer's procedures into memory, attributed to them
lrd fleet await <task_id> [--timeout …] [--interval …]   # Wait for a peer's answer to work this agent addressed
lrd fleet card   # Show the card this instance publishes
lrd fleet flow [--peer …]   # Work crossing the fleet boundary, both directions
lrd fleet import-skill <peer> [path]   # Take a peer's skill onto an evolution branch
lrd fleet peers [--fetch]   # List discovered peers
lrd fleet roster add <agent_id> <fingerprint> [--level …] [--note …]   # Admit an agent to the fleet
lrd fleet roster list   # Show the roster in force
lrd fleet roster remove <agent_id>   # Remove a member
lrd fleet send [--peer …] <goal> [--needs …] [--context …] [--verifier …] [--kind …] [--priority …] [--intent …]   # Address a goal to a peer (or let capability choose one)
lrd fleet sync   # One cycle: fetch, import peers' work, publish state
lrd gateway [--port …]   # Serve people's surfaces: tasks, questions, approvals, notifications
lrd inbox [--since …] [--as …] [--all] [--json]   # Notifications for you: questions, approvals, results
lrd lineage [--tree]   # Show lineage info
lrd memory add <text> [--file …] [--pin] [--source …] [--force]   # Record one lesson (for what a person asked to remember)
lrd memory check [--json] [--dir …]   # Check memory's shape: budget, links, sources
lrd memory dream   # Queue a dream now (memory maintenance, admitted by checks)
lrd memory index [--json]   # Print MEMORY.md — what every run is given
lrd memory migrate   # Convert node-format memory (entities/patterns/events) once
lrd memory remove <file> <text> [--reason …]   # Remove one entry
lrd memory search <query> [--limit …] [--json]   # Search memory entries
lrd memory show <file>   # Show one memory file
lrd memory trial [--json]   # Show the dream under trial, and how its pairs stand
lrd note <task_id> <text> [--as …]   # Add context to a task; its next attempt is given it
lrd people add <name> [--role …] [--may-approve …]   # Add a person, or change their role
lrd people code <account>   # Issue a one-time link code for a surface account
lrd people link <code> <name>   # Approve a link code: the account becomes this person's
lrd people list [--json]   # Who is known here, their role and linked accounts
lrd people remove <name>   # Remove a person and their linked accounts
lrd policy episodes [--point …] [--history …] [--json]   # One row per recorded decision, and what each option did
lrd policy replay [--candidate …] [--point …] [--history …] [--delivery-value …] [--hour-value …] [--json] [--token-price …]   # Score a policy against recorded history
lrd policy show [--json]   # Which policy is in force
lrd run [goal]   # Run engine with a goal
lrd skills create <name> [--description …] [--content …] [--triggers …] [--category …] [--requires …] [--license …] [--compatibility …]   # Create a skill with correct frontmatter
lrd skills install [name]   # Install a skill that ships with LRD but is not a default
lrd skills list [--category …]   # List available skills
lrd skills show <skill_name>   # Show a skill's content
lrd status   # Show status
lrd surface owui [--once]   # Bridge an Open WebUI channel to the board (not yet verified live)
lrd survey [--limit …] [--critic] [--json]   # What a window of runs spent its effort on
lrd tui [task_id] [--interval …]   # Live board and transcript browser (requires the `tui` extra)
lrd update [--check] [--pull] [--source …]   # Check/pull framework updates
lrd vault export   # Export decrypted vault (for debugging)
lrd vault init   # Initialize a new vault
lrd vault set <key> <value>   # Set a secret (dot notation: llm.api_key)
lrd vault show   # Show vault structure (keys only)
```

Global flags: `--data-path` (default `data`), `--config` (default `config.yaml`).

---

## 7. On disk

```
my-agent/                     # the instance repo — this is what evolves
├── config.yaml
├── lineage.yaml
└── data/
    ├── agent.md              # identity and persona
    ├── skills/               # SKILL.md capabilities
    ├── memory/               # `memory` branch worktree: MEMORY.md, procedures/, world/
    ├── policies/             # Tier 1 decision rules (Rego bundle)
    ├── .bbs/                 # `state` branch worktree: board, trust, people, runlog/
    ├── private/keys/         # Ed25519 identity (gitignored)
    └── workspace/            # ephemeral, gitignored
        ├── tasks/<id>/       # per-task working dir (or target-repo worktree)
        ├── transcripts/      # raw + normalized execution traces
        ├── memory-jobs/      # dream worktrees
        └── evolution/        # experiment registry + worktrees
```

One repo, three branches, three speeds: `main` (the harness) changes through gated
evolution branches; `memory` changes through cheap continuous commits; `state`
(`.bbs/`) is snapshotted by the daemon on a cadence. The branches share no history, and
each is checked out as a worktree at the path shown above.

---

## 8. What LRD deliberately doesn't build

Its own executor · vector search and embeddings (keyword retrieval first, and measure its
misses before replacing it) · memory swarms · self-modifying framework code (the immutable
base is enforced, not requested; framework fixes go through self-repair as gated tasks).
Federation stays optional.

---

## Further reading

- [DESIGN.md](DESIGN.md): how LRD is put together, and why
- [STATUS.md](STATUS.md): what is built, what is off by default, and the roadmap
