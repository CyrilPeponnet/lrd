---
name: scheduling
description: |
  Queue work for later or on a recurring schedule, and manage the task queue. Use when work should happen after this task, at an interval, or in response to an external event. Use when the goal mentions schedule, cron, periodic, recurring, daemon, later, or follow up.
license: MIT
compatibility: Requires the lrd CLI (runs inside an LRD instance)
metadata:
  version: "2.0"
  author: lrd
  lrd-triggers: schedule, cron, periodic, recurring, daemon, later, remind, follow up
  lrd-requires: memory
---

# Scheduling

Work reaches the agent as **tasks** on a queue. The daemon claims approved
tasks, runs them, and records the outcome. Anything you cannot finish now
belongs on the queue, not in a note.

## Queue a task

```bash
lrd bbs submit "$LRD_DATA_PATH" "Check the deployment status of api-server"
lrd bbs submit "$LRD_DATA_PATH" "Refactor the parser" --priority high --context "See entities/parser-debt"
lrd bbs submit "$LRD_DATA_PATH" "Add retries to the client" --verifier "pytest tests/ -q"
```

`target` is the receiving instance's data path. Use `"$LRD_DATA_PATH"` for
this agent: the relative `data` resolves against the current directory, and
you are running in a task's work dir, not the instance folder. A
`--verifier` turns the task into a gated one: the command runs after execution
and the task only succeeds if it passes. Gate your own follow-ups whenever a
command can prove the work.

Choosing a harness is optional and usually better left to policy:

```bash
lrd bbs submit "$LRD_DATA_PATH" "Tidy the changelog" --executor fast
lrd bbs submit "$LRD_DATA_PATH" "Design the cache layer" --compete fast,deep   # race, judge picks
```

## Work the queue

```bash
lrd bbs tasks list --state pending
lrd bbs tasks approve <task-id>
lrd bbs tasks reject <task-id> --reason "duplicate of task-..."
lrd bbs results
```

Approving and rejecting are a person's. Inside a sandboxed run the board is
not writable: `bbs submit` is filed by the daemon after the run's turn, and
waits for a person's approval like all work a run asks for.

Tasks from a `DELEGATED` submitter are approved automatically; everything else
waits for a human. `lrd bbs trust add <agent-id> <fingerprint> --level delegated`
grants that.

Approving, rejecting and granting trust are administration: run from inside a
task they work only when an operator asked for that task, and are refused
otherwise — work that waits for a human is meant to wait.

## Recurring work

```bash
lrd bbs connector add cron "0 9 * * *" "Morning health check"
lrd bbs connector add cron "0 * * * *" "Check for alerts"
lrd bbs connector add cron "0 2 * * *" "Nightly sweep" --task-id sweep \
    --timezone UTC --overlap skip --max-per-day 1 --executor <profile> --verifier "<check command>"
lrd bbs connector list
lrd bbs connector remove <name>
```

`minute hour day month weekday` — `*/5 * * * *` every five minutes, `0 9 * * 1-5`
weekdays at nine. `--overlap skip` holds a firing while the last run is unfinished
and `--max-per-day` caps the runs per day; skipped firings are logged as
`cron_skipped`.

## External triggers

```bash
lrd bbs connector add webhook --port 8080
```

```bash
curl -X POST http://localhost:8080/webhook \
  -H "Content-Type: application/json" \
  -d '{"goal": "deploy staging", "priority": "high"}'
```

## Running the daemon

```bash
lrd daemon                          # claim, execute, evaluate, follow up
lrd daemon --max-goals 5            # bounded run, for testing
lrd daemon --connectors webhook,cron
```

Cadence, concurrency, executors and evaluation are configured in `config.yaml`
under `daemon:` — `config.yaml.example` in the instance root documents every
key with its default. Scheduling only needs `connectors:`; the rest is the
operator's.

## Before you schedule

- **Is it a follow-up?** The evaluator already generates follow-up goals from
  each run. Queue something only if it is not already implied by what you did.
- **Is it recurring, or just later?** Recurring goes to a cron connector; once
  goes to `lrd bbs submit`.
- **Is the goal self-contained?** The task runs with no memory of this
  conversation. Put the addresses it needs in `--context`.
