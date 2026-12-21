<div align="center">

<img src="docs/assets/social-preview.png" alt="LRD — Loop · Reflect · Delegate" width="640">

An orchestrator for long-running coding agents that checks their work,
learns from it, and improves its own harness only when a measurement says so.

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)](docs/STATUS.md)

[Guide](docs/GUIDE.md) · [Design](docs/DESIGN.md) · [Status & roadmap](docs/STATUS.md)

</div>

---

## What it is

You point an LRD **instance** at a job, such as maintaining a repository, and send it
goals. It runs each goal through a coding agent, checks the result against a command
that must pass, decides what should happen next, and keeps a small memory of what it
learned. All of it lives in git, so everything it knows or decides can be read and
reverted.

LRD does not run the model loop itself. Reading files, editing code and calling a model
are a solved problem, so LRD rents them from an **executor** behind a small interface
and owns what sits around it:

- **A verifier gate.** A goal is not done until its check passes. A failure re-runs the
  goal with the checker's output.
- **An evaluator** that judges each result and queues follow-up goals.
- **A small memory** in git, where every lesson keeps the run that taught it.
- **Gated self-improvement.** A defect is fixed only against a command that fails now.
  A harness change merges only after a paired measurement.

## How it works

```
┌────────────────────────────────────────────────────┐
│ ORCHESTRATOR                                       │
│ task board · context · verifier · memory · loops   │
└──────────┬─────────────────────────────┬───────────┘
           │ goal + context              │ result
           ▼                             ▼
┌──────────────────────┐      ┌──────────────────────┐
│ EXECUTOR             │      │ EVALUATOR            │
│ Claude Code or pi    │      │ was the goal met?    │
│ does the work        │      │ what comes next?     │
└──────────────────────┘      └──────────┬───────────┘
                                         │ follow-up goals
                                         └──▶ back to the task board
```

| Actor            | Role                                                                          |
| ---------------- | ----------------------------------------------------------------------------- |
| **Orchestrator** | Polls the board, builds context, dispatches in parallel, runs the verifier    |
| **Executor**     | [Claude Code][claude-code] or [pi][pi] (25+ providers), behind one interface  |
| **Evaluator**    | Decides whether the goal was met and what comes next. A verifier outranks it. |

Around this loop run three slower loops. Each one is an ordinary goal and passes
through the same gates:

- **Self-repair** triages failed runs. It files a defect only with a reproduction
  that fails now, and that reproduction becomes the verifier of the fix.
- **Evolution** proposes a change to the agent's persona, skills or tool policy, then
  runs every goal on both harnesses until the paired difference is decided.
- **Dreaming** (off by default) rewrites memory from transcripts. A dream merges only
  if it wins a paired trial.

## Quick start

**Requirements:** [uv][uv] (it brings Python 3.12+), git, and an executor:
[Claude Code][claude-code] (the default) or
[pi][pi], installed and
authenticated.

Install the `lrd` command with [uv][uv], straight from a release tag. No clone needed:

```bash
uv tool install "lrd[tui] @ git+https://github.com/CyrilPeponnet/lrd.git@v0.8.12"

# An instance is one agent: its identity, memory and board, in a git repo of its own.
lrd create my-agent --role "Maintains the billing service" -o ~/my-agent
cd ~/my-agent

lrd run "Add a multiply(a, b) function to calc.py"    # one goal, no queue
lrd daemon                                            # the board, continuously
lrd tui                                               # watch it live
```

To try it without installing anything, prefix a command with
`uvx --from "lrd @ git+https://github.com/CyrilPeponnet/lrd.git@v0.8.12"`.
To move to another release, run `uv tool install --force` with its tag.

An instance created this way runs on the installed `lrd`, and `lrd create` says so.
Created from inside a clone instead, it carries the framework as a git subtree, which
`lrd update` and `lrd contribute` need (see [Development](#development)).

To hand it real work, give the goal a check that must pass:

```bash
lrd bbs submit data "Fix the rounding bug in invoice totals" --verifier "pytest -q tests/test_invoice.py"
lrd bbs tasks approve <task-id>
```

The [guide](docs/GUIDE.md) walks through a complete example, from an empty repository to
a merged change.

## Features

| Feature                                                                   | What it gives you                                                                    |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| [Swappable executors](docs/GUIDE.md#executors-swappable)                  | Claude Code or pi behind one interface; profiles, racing, `resolve:` launchers       |
| [Task board](docs/GUIDE.md#task-queue)                                    | File-based, signed, with explicit approval; input from you, webhooks, cron, peers    |
| [Verifier gate](docs/GUIDE.md#the-gate-verifiers)                         | A goal is done when its check passes, not when the agent says so                     |
| [Repository management](docs/GUIDE.md#managing-a-repository)              | Each task in its own worktree on `lrd/<task-id>`; the branch is the pull request     |
| [Memory](docs/GUIDE.md#memory)                                            | `MEMORY.md` plus one-line lessons, each traceable to the run that taught it          |
| [Self-repair](docs/GUIDE.md#self-repair)                                  | Failures triaged, defects filed only with a failing reproduction, fixed as tasks     |
| [Evolution](docs/GUIDE.md#evolution-the-harness-improves-itself)          | One experiment at a time, every goal co-run on both arms, probation after a merge    |
| [Dreaming](docs/GUIDE.md#dreaming)                                        | Memory rewritten from transcripts, merged only after a paired trial (off by default) |
| [Policy](docs/GUIDE.md#policy-the-decisions-lrd-can-improve-about-itself) | Its decisions as a Rego bundle, gated by replay over recorded history                |
| [Fleet](docs/GUIDE.md#fleet-instances-federating-with-each-other)         | Instances publish signed A2A cards on a git remote and hand each other work          |
| [Audit trail](docs/GUIDE.md#audit-trail)                                  | Transcripts, a structured run log, and tokens, cost and tool calls per task          |
| [Vault](docs/GUIDE.md#vault)                                              | SOPS + age secrets derived from a BIP39 mnemonic; no key file on disk                |

## Configuration

An instance reads `config.yaml`. Everything below has a default, and
[`config.yaml.example`](config.yaml.example) lists the rest.

```yaml
daemon:
  executor: claude_code          # or: pi
  executor_config:
    model: sonnet
  max_concurrent: 3
  target_repo: ~/src/billing     # the repository it maintains
  evolution_auto_merge: false    # harness changes wait for `lrd evolution merge`
  connectors:
    webhook: {port: 8080}
```

## Project status

LRD is **alpha**. The orchestrator, gate, memory, self-repair, evolution, policy and fleet
are built and tested. [docs/STATUS.md](docs/STATUS.md) lists what is on, what is off and
why, and what comes next.

What has been measured:

- The evolution loop has merged two changes it wrote to its own tools. They cut tool
  calls by **39.7%** and **59.3%** in two task worlds, with correctness unchanged.
- **No correctness gain has been shown yet.** Every measured null result held up.

[docs/DESIGN.md](docs/DESIGN.md#measuring-a-harness-change) explains how a harness change
is measured, and why each rule is there.

## Documentation

| Document                         | Read it for                                             |
| -------------------------------- | ------------------------------------------------------- |
| [docs/GUIDE.md](docs/GUIDE.md)   | The walkthrough and every feature, with examples        |
| [docs/DESIGN.md](docs/DESIGN.md) | How LRD is put together, and why                        |
| [docs/STATUS.md](docs/STATUS.md) | What is built, what is off by default, what comes next  |
| [CLAUDE.md](CLAUDE.md)           | Conventions for working on the code (agents and people) |

## Development

```bash
git clone https://github.com/CyrilPeponnet/lrd.git && cd lrd
uv sync --extra dev                # or: pip install -e ".[dev]"
make lint         # ruff + flake8
make typecheck    # mypy
make test         # the full suite, with coverage
make test-fast    # stop at the first failure
```

The suite runs by layer, from `tests/primitives/` up to `tests/smoke/`. A smoke test
drives the real CLI against a real instance and checks an observable effect.

## How it was built

The specification was written by Claude through an iterative conversation with a human,
and the implementation by Claude Code under the same guidance.

## License

[MIT](LICENSE)

[claude-code]: https://code.claude.com
[pi]: https://www.npmjs.com/package/@earendil-works/pi-coding-agent
[uv]: https://docs.astral.sh/uv/
