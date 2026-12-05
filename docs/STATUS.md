# Status and roadmap

LRD is **alpha**: built, tested and running, but not yet proven at scale.

## Built and on by default

| Area            | What                                                                    |
| --------------- | ----------------------------------------------------------------------- |
| Orchestrator    | Board → context → executor → gate → evaluator → follow-ups, in parallel |
| Executors       | Claude Code and pi; profiles, racing, `resolve:` launchers              |
| Verifier gate   | Retry with the check's output; warnings for gates that leak or wander   |
| Memory          | `MEMORY.md` plus sourced one-line entries; usage-based forgetting       |
| Self-repair     | Triage, reproduction check, repair as a gated task                      |
| Evolution       | Paired co-running, one experiment, anytime-valid interval, probation    |
| Policy          | Rego bundle, replay gate, framework-side guard                          |
| Tasks and trust | Signed tasks, auto-approval of the instance's own work only             |
| Fleet           | Cards, offers, ledger, delegation with parking                          |
| People          | `lrd people`, `lrd ask`, inbox, HTTP gateway                            |
| Tools           | `lrd tui`, `lrd survey`, vault                                          |
| One repo        | Harness, memory and state as branches; state snapshotted every 30 s     |

## Built, off by default

| Feature                  | Switch                                     | Why it is off                                          |
| ------------------------ | ------------------------------------------ | ------------------------------------------------------ |
| Dreaming                 | `dream_every: 0`                           | Admitted dreams cost 14–30% more tool calls at no gain |
| Sandbox                  | `daemon.sandbox`                           | Needs per-host settings                                |
| Open WebUI bridge        | `lrd surface owui`                         | Tested against a fake channel only                     |
| Scoped proposals         | `evolution_scopes: false`                  | Not measured yet                                       |
| Parallel gate candidates | `gate_strategy: contrast` / `best_of`      | Lost to plain retry                                    |
| Explore / race-to-first  | `explore_every: 0`, `race_to_first: false` | Opt-in policy behaviour                                |
| Survey critic            | `lrd survey --critic`                      | One real finding in three when scored                  |

## Roadmap

### Build

- **Portability**: an instance is a git URL plus 24 words (see
  [DESIGN.md, "Portability"](DESIGN.md#portability)). Built: one repository
  with `main`, `memory` and `state` branches, the debounced push (`lrd push`),
  `lrd clone`, `lrd daemon --stop`, the identity key kept in the vault,
  `config.local.yaml`, and the two-host checks (a stale copy refuses to start,
  a host that loses a push stops taking work). No lease, by decision.
- **Control center:** confirm-before-run, reopen, reminders, and stopping a run
  in progress. `stop` only cancels queued or parked work today.
- **A daily idle dream.** Today only the goal-count cadence exists.
- **Pin the Claude Code version** the adapter is tested against, as pi does.

### Verify live

- **The Open WebUI bridge** against a real server. Does an API key work on the
  channel routes?

### Measure

- `evolution_scopes`, on a real evolution run.
- How often keyword retrieval misses a paraphrase, before considering embeddings.
- The placeholder numbers: dream cadence (20 goals), `forget_after` (100 runs),
  reminder cadence (24 h, then daily).
- The gate on a mixed task stream in which most tasks have no verifier.
- A task world below 90% correct, so that a correctness gain is findable at all.
- Whether an overwhelming cost win may merge before 47 pairs.
