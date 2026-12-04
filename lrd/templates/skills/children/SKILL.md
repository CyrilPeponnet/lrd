---
name: children
description: |
  Create persistent child agents — full LRD instances with their own repository, identity and memory. Use when a domain needs a long-running specialist, or when independent work should run on its own queue. Use when the goal mentions create child, specialist, spawn agent, or delegate permanently.
license: MIT
compatibility: Requires the lrd CLI and git (runs inside an LRD instance)
metadata:
  version: "2.0"
  author: lrd
  lrd-triggers: create child, specialist, spawn agent, create instance, delegate permanently, child agent
  lrd-requires: memory
---

# Children

A child is a full LRD instance: its own repository, identity, queue and
memory. It inherits the framework and skills, and nothing else.

```bash
lrd create atlas-k8s --role "kubernetes deployment and monitoring specialist"
lrd lineage --tree          # the family tree, from here down
```

The `--role` text drives persona generation, so write it as a job description,
not a name. `--skip-persona` skips the LLM call when you only need the scaffold.

## When a child is the right answer

| Situation | Child? |
|---|---|
| A domain with sustained volume and weak results | **Yes** — a specialist with its own memory |
| Long-running independent work on its own schedule | **Yes** |
| Steps within the task you are doing now | No — do them |
| One-off delegation | No — submit a task, or use your own sub-agent tooling |

A child is a permanent thing with its own memory to maintain. If what you
actually need is a procedure written down, that is a skill; if it is knowledge,
that is a memory entry. Both are cheaper and neither needs supervising.

## What a child inherits

| | Inherited |
|---|---|
| Framework code | Yes — via git subtree, so it can pull updates |
| Skills | Yes — copied at creation |
| Identity | No — a new keypair |
| Memory | No — starts empty |
| API keys | **No** — never written to a child's config |

## Secrets

A child's `config.yaml` carries placeholders, never values.

```bash
cd atlas-k8s
lrd vault init                    # prints a mnemonic ONCE — save it
lrd vault set llm.api_key sk-ant-xxxxx
export LRD_MNEMONIC="word1 word2 ..."
```

Environment variables work too, but the vault survives a reboot and a
misplaced shell history.

## Running it

```bash
cd atlas-k8s
lrd run "your goal"      # one goal
lrd daemon               # claim from its own queue continuously
lrd update --check       # framework updates from the parent
lrd update --pull --source parent
```

Send it work from here with `lrd bbs submit <its-data-path> "goal"`, and let it
send results back — see the `scheduling` skill.
