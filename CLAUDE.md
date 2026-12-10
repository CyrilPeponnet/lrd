# CLAUDE.md

Guidance for Claude Code (and anyone else) working in this repository. It says
how the code is built and which rules it depends on. The reasons behind the rules
are in `docs/DESIGN.md`.

## Build, test, lint

```bash
pip install -e ".[dev]"     # editable install with dev dependencies (or: uv sync)
make lint                   # ruff + flake8 (lrd/ only)
make format                 # isort, black, ruff --fix
make typecheck              # mypy -p lrd
make test                   # full suite with coverage (~9 min)
make test-fast              # no coverage, stop on first failure
pytest tests/path/test_file.py::TestClass::test_method
```

```bash
python -m lrd run "goal"    # one goal through the executor
python -m lrd daemon        # queue → execute → evaluate → follow-ups
python -m lrd status
```

## Where things stand

- `docs/STATUS.md` lists what is built, what is on or off by default, and the
  roadmap. **Read it before assuming a feature exists.**
- `docs/DESIGN.md` explains the design. **Read "Measuring a harness change"
  before changing how an experiment is measured.**

## Architecture

LRD does not build an execution engine. It is an **orchestrator** that drives
commodity executors behind a generic interface, plus an **evaluator** that scores
results and proposes follow-up goals.

- **Orchestrator**: `runtime/daemon.py` is the composition root (construction,
  run loop, claiming). `AgentDaemon` is assembled from one mixin per subsystem in
  `runtime/orchestration/`: `executors`, `tasks`, `competition`, `evolution_loop`,
  `repair`, `fleet`, `context` and `results`, plus `config` (`DaemonConfig`). Mixin
  methods are typed `self: AgentDaemon`, so mypy checks calls between mixins.
  **Put a new method in the module of its subsystem, not in `daemon.py`.**
- **Executor**: `engine/base.py` defines the `Executor` ABC and `ExecutorResult`.
  Adapters live in `engine/executors/` (`claude_code.py`, `pi.py`, `command.py`)
  and register in that package's `EXECUTORS` dict.
- **Evaluator**: `engine/evaluator.py`. It makes a one-turn judgement of each
  result and emits follow-up goals. **It writes no memory.**

### Packages, lowest first

```
lrd/core/          config, git, process, frontmatter, keywords, vault, Result, runlog, capability
lrd/identity/      agent.md loading, SSH signing
lrd/capabilities/  memory, skills, evolution, harness_check, maintenance (dreaming), create, lineage, update, index
lrd/engine/        Executor ABC + adapters, evaluator, pool/selection, sandbox
lrd/federation/    task board (bbs, queue), fleet, ledger, routing, people, commands, notify, connectors
lrd/runtime/       daemon + orchestration/, policy, rego, replay, verifier, survey, audit, gateway
lrd/cli/           registry, app, ui, commands/*  (one module per command group)
lrd/surfaces/      chat bridges (owui)
lrd/tui/           `lrd tui` (optional `textual` extra)
```

A package imports only from packages below it. There are known lazy exceptions:
`capabilities/create.py` imports engine and federation, `capabilities/evolution.py`
imports `runtime.audit`, and `runtime/gateway.py` imports `tui.data`. Don't add more.

**Dead code is removed, not parked.** A module or function that nothing imports
has no test by definition and drifts from the code around it. Git keeps the
history.

Deleted, do not recreate: the v0.4 engine (`bootstrap.py`, `runtime/loop.py`,
`runtime/llm.py`, `capabilities/spawn.py`, `core/sandbox.py`, action-block
parsing), the memory graph and map, `persona.py`, Matrix, `runtime/state.py` and
`runtime/errors.py`. LRD never parses `<execute>`/`<python>` blocks: that
is the executor's job.

## Key patterns

```python
from lrd.core.result import Result      # no exceptions for control flow
result = Result.ok(value)               # or Result.fail(error)
if result.success:
    use(result.value)
```

```python
@dataclass
class MyType(Serializable):             # lrd.core.serializable: from_dict/to_dict,
    name: str                           # datetime and enum handled
    created: datetime
```

Storage is Markdown with YAML frontmatter (`core/frontmatter.py`).

### Adding an executor adapter

Subclass `Executor` in `lrd/engine/executors/<name>.py`. Implement
`async execute(goal, work_dir, task_id, system_prompt, **kwargs) -> ExecutorResult`
and register the class in `EXECUTORS`. `Executor.launch` is the one place a
command is resolved (`resolve:` in a profile) and wrapped in the sandbox. A launch
failure raises `LaunchError` and does not spend the task. Use `no_tools=True` for
judgement calls: a judge that has tools investigates instead of judging.

### Adding a CLI command

A command is one function in one file. The parser, the coloured `--help`, the
group usage text and shell completion are all derived from the declaration:

```python
# lrd/cli/commands/weather.py
@command("weather", help="Report the weather",
         args=[arg("--city", default="here", help="Where to look")])
def weather(args: Namespace) -> int:
    ok(f"it is fine in {args.city}")
    return 0
```

- `load_commands()` (`cli/app.py`) walks `cli/commands/`, so nothing else needs editing.
- Declare groups with `group("bbs tasks", help=...)`. `validate()` (run by the
  tests) rejects an empty group and a command whose parent group is undeclared.
- If one handler serves several commands, stack several `@command`s that differ
  in `defaults={...}`.
- Output goes through `cli/ui.py` only. Machine-readable output uses `json_out`,
  which bypasses rich because wrapped JSON is not JSON. Diagnostics go to stderr.
- Completers (`cli/_complete.py`) run on every TAB. They must never raise, never
  touch the network and never print. Offer only values the command will accept
  (e.g. `approve` completes *pending* ids).

### Skills

Skills follow the **Agent Skills standard**. Frontmatter has six fields only
(`name`, `description`, `license`, `compatibility`, `metadata`, `allowed-tools`).
LRD's extras go in `metadata` as `lrd-triggers` / `lrd-requires` / `lrd-needs`
strings, because compliant harnesses reject unknown top-level keys.

- Shipped skills document LRD operations as **CLI calls, never the Python API**.
  `test_skill_templates.py` enforces that, and `test_skills_document_real_commands.py`
  checks that **every flag a skill documents is one the CLI accepts**. Run the
  latter after changing any CLI flag.
- Five skills install by default: `memory`, `skills`, `self-improvement`,
  `scheduling` and `self-repair`. `fleet` installs only when a remote is
  configured. `children` and the domain examples need `lrd skills install <name>`.
  Every installed skill's description costs tokens in every run, so don't add to
  the default set lightly.

## Memory

The design is `docs/DESIGN.md`, "Memory".

- A run gets `MEMORY.md` verbatim (≤ 2,000 chars, enforced) plus the entries its
  goal retrieves (≤ 1,500 chars). Entries live in `procedures/` (shared with
  peers) and `world/` (local).
- An entry is one line with its source:
  `- <lesson> [source: task:<id>; added: <date>]`, optionally with `pin: true` /
  `seen: <n>`. A re-learned fact bumps `seen` on the existing entry and adds the
  new source rather than becoming a duplicate (keyword Jaccard ≥ 0.3).
- **No events in memory.** Run history lives in the run log (`core/runlog.py`,
  `.bbs/runlog/<day>.jsonl` on the `state` branch),
  transcripts and results.
- **Runs do not write notes.** `lrd memory add` is for what a person asked to
  remember. Everything else is the job of dreaming. Under the sandbox memory
  is not writable: `memory add` leaves a request in the run's outbox, which
  the daemon records through `add_entry` (`memory.record_request`), and a
  dream's worktree is committed by the daemon (see "Executor confinement").
- **The lessons are kept in a hive** (`capabilities/memory_hive.py`): one item
  per lesson under `lessons/<file>/`, one topic page per file. The files runs
  and dreams read (`procedures/`, `world/`, `people/`) are **rendered from it
  and never committed**; `MEMORY.md` stays a tracked file. Every commit reads
  edited files back into the hive, three-way against what was last rendered
  (the hand wins on the same lesson). Write items with `save_node`, never
  Hive's `save`, which rewrites `[[ref]]` in a lesson's text. A dream may
  change the files and `MEMORY.md` only: its edits to `lessons/` are undone
  before admission, which reads the files. A confined run's reads render
  nothing. `ensure_repo` moves a pre-hive memory into a hive once, and
  renders the files (a fresh clone has only the hive).
- **The daemon handles a dream's worktree unconfined, so nothing in it is
  followed**: a link, a hard link, a special file, or a file git does not
  track outside the view refuses the dream (`maintenance._unsafe_dream`,
  `memory_hive.unsafe`). Every file written there is a new temp file put in
  place by rename. Never take Hive's own lock (`hive.core.store.writer`): it
  sits at a predictable name in the temp dir, which every run can write.
- An entry's words carry no `[key: value]` metadata and do not open with a
  link (`add_entry`): either would forge provenance or dodge forgetting.
- Forgetting needs usage, and usage is a `memory_used` run-log event, never a
  field in memory. A dream may remove an unpinned entry only if no run in
  `forget_after` used it.
- **Dreaming is off by default (`dream_every: 0`).** An admitted dream runs as a
  paired trial on `mem/trial` before it merges (`decide_trial`). No second dream
  starts while one is on trial.

The system prompt is rebuilt and re-sent on every turn of every task, so
**prompt size is the main cost** (prefill outweighs generation by about 259:1).
Keep always-on text small and in a stable order, because a stable prefix is
served from cache.

## Two loops, two gates

**Repair** asks "is this specific failure gone?" **Optimisation** asks "is this
harness better on average?" Don't use one loop's instrument on the other.

|          | repair (`--kind defect` / `gap`) | optimisation (evolution)            |
| -------- | -------------------------------- | ----------------------------------- |
| evidence | one reproduction                 | N paired goals per arm              |
| gate     | the verifier flips fail → pass   | replay → canary → judge → probation |

- `lrd bbs submit --kind defect|gap` **requires a verifier that fails now** and
  checks it at filing time. A gate that already passes proves nothing.
- Triage (`defect_triage.md`) returns `defect`, `gap`, `investigate` or `none`.
  `_maybe_file_repair` runs the proposed reproduction and files nothing unless
  it fails. `gap` also covers runs that succeeded at a multiple of the median
  tool-call count.
- `investigate` produces a finding, never a change. It is bounded by
  `max_open_investigations` (default 1) and must state a `question` and what it
  `decides`; `_file_investigation` enforces both. A finding is filed as a defect
  or gap if it turns into one.
- A reproduction specifies the fix: whatever turns it green gets built.
  `critique`, `grades_another_tree` and `names_a_missing_path` refuse the
  shapes that can be decided mechanically.
- `repair:` and `investigate:` are in `SELF_SOURCES`, so the loop approves its
  own work.
- An unconfined executor can edit the framework directly. Only `daemon.sandbox`
  prevents that. `_report_framework_drift` reports when the framework's HEAD
  moved during a non-repair task, and `framework_repo` routes repair work
  without confining it.

### Evolution tiers

- **Tier 2, state** (persona, skills, prompts, tool policy, config): branch
  experiments that pass the gates. Never edit `agent.md` on main directly.
- **Tier 1, policy** (`data/policies/`): a Rego bundle. `opa check --strict` and
  `opa test` run first, then replay over recorded history. A policy **decides
  and never acts**. `input.peers` arrives already ordered by `routing.rank`.
- **Tier 0, framework** (`lrd/`) is immutable to evolution. It changes through
  ordinary gated tasks, `make test` and a human merge. The scorer, ranker, tests
  and `templates/policy/` (contract plus guard) are Tier 0 so that a policy
  cannot influence what measures it.

### Rules for the evolution gate

- Score on **verifiers** (`verified_goals` / `verified_rate`), not on a judge's
  rubric. A window with no gated task yields `null`, not `0.0`.
- Arms are **paired by co-running** (`evolution_paired`): every ordinary goal
  runs on the baseline and on the experiment, and only the baseline delivers.
- `EVOLUTION_MAX_BRANCHES = 1` and `EVOLUTION_MIN_GOALS = 47`. That 47 comes from
  sd 7.10 on one corpus and executor, so recompute it when either changes.
- The canary interval is an anytime-valid confidence sequence (`_cs_radius`),
  because the review re-reads it every interval.
- `evo.futile` stops an experiment that cannot win. Probation compares verified
  rate, then tool calls, against the pre-merge baseline and reverts by commit.
- `lrd evolution check <name>` (`capabilities/harness_check.py`) runs first.
  Problems that load silently (bad frontmatter, a non-compiling tool, oversized
  always-on text) would otherwise read as "no effect".
- Tool policy lives in `agent.md` under `tools:`, per adapter, and each arm runs
  its own branch's policy. `config.yaml` is **not** per-arm, so a branch editing
  it is an A/A in disguise (`UNMEASURED_PATHS`).
- Retired branches are renamed `archive/<name>`, never deleted.
- Treat any delta near the noise floor as nothing.

## Contracts between LRD and what runs under it

- **Executor → LRD**: every task ends with `LRD-VERDICT: done | delegated | blocked`,
  plus `LRD-PRODUCED:` or `LRD-BLOCKED-BY:` / `LRD-DELEGATED-TO:`, and
  `LRD-HEADLINE:` (display only, derived in `complete_task`, copied onto the task).
  `blocked` is taken as credible, while `done` is a claim that is checked. The
  contract is defined in `templates/prompts/core_system.md`.
- **Evaluator → LRD**: `goal_met: true|false`. A verifier outranks it: the gate's
  answer overwrites `goal_met` (`evaluator_overruled`), and a gated task never
  gets the no-commit waiver. A `null` falls back rather than counting as either
  answer.
- **Verifier**: runs with `cwd=work_dir` (the task's worktree), under the task's
  own confinement when the sandbox is on: it executes what the task wrote. On failure its **command string and output are
  fed back to the executor**, so a gate that contains the expected answer gives
  the answer away. Put private checks behind a script
  (`python3 /elsewhere/check.py`). `runtime/verifier.py` warns about
  `discloses` and `escapes_workdir` but never blocks. A gate killed at
  `daemon.gate_timeout` (default 300s) is reported as a timeout.
- **LRD → executor environment**: `LRD_DATA_PATH`, `LRD_CONFIG` and `LRD_TASK_ID`.
  `LRD_TASK_ID` is always the board task, also on a gate retry (which runs as
  `<task>-rN`); a CLI command given an id the board lacks refuses.
- **The prompt follows the tools**: a harness without a shell gets no commit,
  memory or fleet instructions (`identity.agent.harness_has_shell`, decided per arm).
- **A profile may resolve its launch** with `resolve: "<cmd>"`. That command runs
  outside the sandbox on every launch, from the home directory (never the work
  dir), and prints `{"args": [...], "env": {...}}`.

## Tasks, signatures, people

- **Tasks are signed** over what they ask for (`SIGNED_FIELDS` in
  `federation/queue.py`), never over their lifecycle state.
- `auto_approve_tasks` checks the signature against the fingerprint **on the
  trust record**, never the one the task carries. Only an instance's own work
  from `SELF_SOURCES` (`evolution:`, `followup:`, `maintenance:`, `repair:`,
  `investigate:`) runs without a human. Unsigned work is left pending, never rejected.
- Board order: approved work runs in manual `order`, then priority, then age.
  Listings are oldest first.
- Delegating parks a task in `AWAITING_PEER`, which holds no slot. The signal is
  the outbox message, not the verdict line. `_close_delegated` closes the task on
  the peer's answer if it has no verifier, and otherwise re-queues it with the
  answer as input (`Task.peer_result` stops it looping).
- People (`federation/people.py`, `.bbs/people.json`) are fleet members reached
  through a surface. Every action a person takes is one function in
  `federation/commands.py`, and the CLI, `lrd gateway` and the chat bridges call
  those functions and add no rules of their own. `operator_only` commands inside
  a task need an operator's signed `requested_by`.

## Fleet

The design is `docs/DESIGN.md`, "Fleet".

- An instance publishes an A2A AgentCard (`federation/fleet.py`, v1.0). The card
  holds `skills[]` = **offers** from `agent.md` (`offers:`), **never derived from
  `SKILL.md`**. LRD fields go in an `AgentExtension` under `LRD_EXTENSION_URI`,
  not top-level keys.
- The card re-reads `agent.md` every cycle, with a guard against torn reads.
  Identity comes from the running agent: evolution may change what an instance
  says it does, never who it is.
- An offer declares its reach (`offer_needs`). Peers are compared declaration
  against declaration, **not** with `capability.unmet`, which probes the local host.
- `ledger.json` is published beside the card. Only work in `EXTERNAL_SOURCES`
  counts, counted per `kind`, and a kind with no record yields nothing rather
  than the totals. `routing.preference` ranks delivered work above advertised work.
- Work whose `needs` contain an `env:` token is never delegated (enforced by the
  policy guard).
- The agent delegates by itself (the `fleet` skill: `lrd fleet peers` /
  `fleet send`). `_reflect_on_failure` is the fallback for when nobody asked.
- **The transport only moves trees** (`federation/transport.py`, contract in its
  docstring). Anything that interprets a file (card, signature, message, trust)
  belongs in `Fleet`, above it. A new backend joins `BACKENDS` in
  `tests/federation/test_fleet_transport.py` and the `remote` fixture of
  `test_fleet.py`, and passes both unchanged. `memory://<name>` is for tests.
- **`Fleet.send` settles the message id inside the write**, against the tree it
  writes and the board's `Task.used_ids()`, and returns it. Record that id
  (`note_sent`), never the one you guessed.
- **One join, `BBS.settle`**: a parked task moves on once, when everything it
  sent (`Task.fleet_sent`, asks and delegates) is answered, failed, declined
  with nowhere else to go, or past its deadline, and every question to a person
  (`Task.asks`) is answered. Every path that answers calls `settle`; don't
  resume or close per answer. Every hand-off parks and calls `note_sent`. A late
  answer is recorded on `Task.answers` and moves nothing.
- Depth is stamped and checked in `Fleet.send(message, origin_depth)`; every
  sender passes the asking task's `depth`. The recipient checks again in
  `_refusal`. The import hook (`federation/import_hook.py`) runs after trust,
  needs, depth, deadline and meta, and a failing hook refuses nothing.
- **`Peer.verified` needs `state.sig`**, a signature over the whole tree and the
  agent's id, as well as the card's. The remote is not trusted. A conflict on
  write re-applies the change to what the remote holds (`Fleet._write`), so a
  path another machine dropped stays dropped.

## Executor confinement (`daemon.sandbox`)

The sandbox is off by default. The executor then runs with the user's full
rights, and `daemon.capabilities` tokens are declarations used for routing, not
enforcement. The daemon banner says which mode is running.

- `settings:` is passed verbatim to the runtime (`srt` by default). A raw argv
  string or list selects another wrapper. LRD validates none of it.
- **Writes are an allow-list, rendered per task** (`_sandbox_for(task,
  work_dir)`, `workspace/sandbox/`): the work dir, the run's outbox, its git
  grant, temp dirs and each profile's executor config dir. **Nothing else of
  the data dir.** Don't add to it: a new thing a run must change is a new
  outbox request. An instance inside a writable root is refused at startup
  (`sandbox.instance_refusal`).
- **In git, only its own branch.** The branch comes from the layout
  (`sandbox.task_branch`), **never from `HEAD`**. It may write its worktree's
  gitdir (less its `gitdir`/`commondir` links), that one ref, and a private
  object directory (`GIT_OBJECT_DIRECTORY`); the daemon takes the objects in
  by content after the run (`executor.settle` → `git.adopt_objects`) and fails
  the run if its branch is not whole. A link or an `info/alternates` in that
  directory is never followed: objects are content, never pointers. A repository inside a writable root gets
  no grant and is denied whole. Create a denied path before denying it: srt
  on Linux stands an empty file up on the host for a missing one.
- **A run changes the instance through its outbox** (`core.outbox`,
  `LRD_OUTBOX`): `memory add`, `bbs submit`, `fleet send` and `fleet adopt`
  leave a request when `LRD_CONFINED` is set, and the daemon does it as itself
  (`orchestration/outbox.py`), attributing it to the task that owns the
  outbox, never to what the request says. A command that reads must not write
  on the side (a lock, a cache, a fetch): `tests/smoke/test_confined_commands.py`
  runs the run-facing commands through srt. Add a command there when a skill
  starts documenting it.
- Executor config dirs (`~/.claude`, `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR`)
  are writable, less what the operator's own sessions load and run: settings,
  `CLAUDE.md`, commands, agents, skills, hooks, plugins (`config_denied`).
- **Never follow what a task wrote.** The daemon reads an outbox with
  `O_NOFOLLOW` and drops links, FIFOs and directories; `fleet send` and
  `fleet adopt` from a run reach only a peer an operator trusted, with the
  key its trust record pins (`OutboxMixin._trusts`); one outbox is answered
  for 32 requests at a time and 3 reproductions per task; memory file names are
  `<area>/<topic>` (`memory._FILE_NAME`), never `..` or a link.
- **The daemon's git is pinned.** `instance_repo.trust_instance` (daemon init,
  CLI start) names the repositories; `core.git._run_git` then sets `GIT_DIR`
  from their records (`locate`) and refuses anything else, with fsmonitor,
  hooks and submodules off. Never call `git` through `subprocess` directly.
- **Nothing a run wrote is executed unconfined.** The verifier and triage's
  reproduction run inside the wrapper; prompts render in a Jinja
  `SandboxedEnvironment`; opa runs with `--capabilities` minus `http.send`,
  `net.lookup_ip_addr` and `opa.runtime` (`rego.DENIED_BUILTINS`).
- At startup the daemon probes the wrapper with `true` and refuses to start,
  printing the runtime's own error, if the wrapper fails.
- **Reads are allowed everywhere until denied.** To separate instances on one
  host, each one's `denyRead` must name the others' data dirs, plus `~/.ssh`,
  `~/.aws` and every agent harness's transcript directory (e.g. `~/.claude`).
- Writes and network are allow-lists. `srt` rejects `*` in `allowedDomains`,
  so name every host, the model endpoint above all.
- An executor denied its own config dir dies silently at startup. Smoke-test
  each adapter and each tool the work needs through the wrapper.
- Every executor signs commits with the instance's SSH key (`git_signing_env`,
  through `GIT_CONFIG_*` in its environment only; no file is changed). gpg
  cannot spawn its agent inside the sandbox, `ssh-keygen -Y sign` needs none.
  **Never turn signing off to make a commit pass**: the agent learns the
  workaround and repeats it (23.7% of tool calls once). srt forces its own
  `TMPDIR` and does not create it, so the wrapper makes it first
  (`sandbox.TMPDIR_FIRST`), or every signed commit fails.

## `lrd tui`

`textual` is an optional extra, imported only by `lrd/tui/`, and an AST test
enforces that. `tui/data.py` holds what is shown and imports no textual.

- It reads and **never writes** the board.
- `daemon_holds_lock` tries to take the flock, opening the file read-only. The
  lock file outlives the daemon.
- Content written by someone else is `rich.text.Text`, never markup.
- Bindings resolve against the Screen, so app actions need `app.quit`. A test
  checks that every advertised binding resolves.

## `lrd survey`

`runtime/survey.py` reduces each command to a skeleton and counts the shapes that
repeat across unrelated runs. That is how harness-wide waste becomes visible
when every run succeeds. The counting is the trustworthy part. `--critic` adds
an LLM reading, which is opt-in and should be treated as a candidate generator
whose claims are checked mechanically.

## Testing

```
tests/primitives/   core (git, config, keywords, vault, lineage)
tests/foundation/   memory, skills, evolution, maintenance, policy, daemon pieces
tests/federation/   board, fleet, people
tests/engine/       executor contracts, pool/selection, adapters, evaluator
tests/integration/  CLI flows, registry, completion, tui
tests/contracts/    small CLI and replay contracts (JSON output, ordering, scoring)
tests/smoke/        whole features end to end against a real instance
```

A smoke test builds a real instance, drives the real CLI through
`lrd.__main__.main` and asserts an **observable effect** (a file on disk, an entry
read back, a row in a listing). A return code alone is not enough, because
features have shipped that exited 0 while doing nothing. Each smoke test names the
defect it catches; check it by reintroducing that defect.

## Dependencies

The core dependencies are `pyyaml`, `jinja2`, `rich`, `rich-argparse`,
`argcomplete` and `hive` (memory's store, installed from its git repository;
tests put `HIVE_CACHE` in a temp dir). The default executor needs the **Claude Code CLI**, installed and
authenticated. There is no Anthropic SDK dependency. Optional dependencies are
`textual` (`lrd[tui]`), `httpx` (`lrd[surface]`, for `lrd surface owui`), `opa`
(policy checks), `age`/`sops` (vault) and `srt` (sandbox).

## Data directory

An instance is **one git repository**. The harness is `main` (the instance
root), and memory and state are orphan branches checked out as worktrees
(`core/instance_repo.py`). Each has its own index, so their commits never
contend and never mix. A `data/` outside any repo, or one its repo ignores
(a dev instance in the framework checkout), keeps standalone repos. Worktrees
are added by `lrd create`/`lrd clone` before anything writes there; `attach`
refuses a non-empty directory rather than move or overwrite it. There is no
migration from older layouts. Writers to `.bbs/` don't commit; they replace
files atomically (`staterepo.write_atomic`, and `move_task` renames) and the
daemon snapshots `state` every 30s and on shutdown. The run log is one file
per day, so a snapshot re-stores only today's. With `daemon.instance_remote`, every branch is
pushed on a debounce (`core/instance_remote.py`: 30s quiet, 5 min ceiling,
and on shutdown; `lrd push` by hand). `main`/`memory`/`state` are never
force-pushed. Don't write a run-log event on a successful push: the run log
is on `state`, so it would schedule the next push forever.

Moving an instance: `lrd daemon --stop` (graceful drain, snapshot, push, then
checks the remote), `lrd clone <url>` on the new host. The identity key is
random, so it travels inside the vault on `main` (`identity/keyring.py`); the
24 words unlock it. `config.local.yaml` is merged over `config.yaml` by
`load_config` and kept out of git by `.git/info/exclude`.

There is no lease, by decision (DESIGN.md, "Two hosts"). A daemon refuses to
start when the remote has commits this host lacks (`instance_remote.moved_on`,
`--force` to override), and a host whose push is refused stops claiming work
(`_superseded`). Never force-push `main`, `memory` or `state` to get around
either.

```
data/
├── agent.md         # identity, persona, offers, tools:
├── memory/          # `memory` branch worktree: MEMORY.md, procedures/, world/
├── skills/          # core/, domain/
├── policies/        # Tier 1 Rego bundle
├── workspace/       # per-task worktrees, transcripts (gitignored)
├── .bbs/            # `state` branch worktree: board, trust, people, runlog/,
│                    #   evolution/ (experiments, probation), dreams/, surfaces/
└── private/keys/    # SSH keys (gitignored)
```
