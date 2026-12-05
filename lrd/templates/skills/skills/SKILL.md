---
name: skills
description: |
  Discover, read and author skills — the markdown files that teach reusable procedures. Use when you need to find what skills exist, read one before acting, or capture a procedure worth repeating. Use when the goal mentions skill, how to, learn how, or capability.
license: MIT
compatibility: Requires the lrd CLI (runs inside an LRD instance)
metadata:
  version: "2.0"
  author: lrd
  lrd-triggers: skill, learn how, how to, create skill, find skill, extend, capability, what can you do
  lrd-requires: memory
---

# Skills

A skill is a markdown file that teaches one procedure. Core skills ship with
the harness; domain skills are the ones this instance learns.

```bash
lrd skills list                  # everything available
lrd skills list --category core
lrd skills show memory           # read one before you act on its subject
```

## Authoring a skill

```bash
lrd skills create rollout-canary \
  --description "Ship a canary release and watch its error rate. Use when deploying risky changes." \
  --triggers "canary,rollout,deploy" \
  --compatibility "Requires kubectl and cluster access" \
  --content - <<'EOF'
# Canary Rollout

## Steps
1. Deploy to 5% of traffic
2. Watch the error rate for 10 minutes
3. Roll forward, or `kubectl rollout undo`
EOF
```

`--content -` reads stdin, which is how you pass a real multi-line body.
Skills land in `$LRD_DATA_PATH/skills/domain/<name>/SKILL.md`; the directory
is the category. Skills are part of the harness, not memory, so a run under
the daemon's sandbox cannot write them: there, record the procedure with
`lrd memory add --file procedures/<topic>`, and it becomes a skill through an
experiment that passes the gate.

## What makes a skill worth writing

Write one when a procedure is **used twice**, **generalizes** beyond the
entity you just did it for, and takes **more than one step**. Anything else
belongs in memory as a one-line lesson under `procedures/`, which dreaming
writes from your transcripts and which is searchable all the same.

The `description` decides whether the skill is ever loaded: it is matched
against incoming goals, so say **what it does and when to use it**, in the
words a goal would use. "Deploy a canary and watch it" beats "Canary helper".

## Structure

Skills follow the [Agent Skills standard](https://agentskills.io/specification),
which is why the same file works in Claude Code, Codex, pi, Cursor and 20+
other harnesses. The standard allows **exactly six frontmatter fields**, and
compliant loaders reject anything else — so LRD's extras live inside
`metadata`, whose values must be strings:

```yaml
---
name: skill-name-kebab-case        # required; must match the directory name
description: |                      # required; what it does AND when to use it
  What it does. When to use it.
license: MIT                        # optional
compatibility: Requires kubectl and cluster access   # optional, ≤500 chars
metadata:                           # optional; string values only
  version: "1.0"
  author: your-agent
  lrd-triggers: keyword, synonym
  lrd-requires: memory
---

# Skill Name

Brief overview, then the steps. Show the common case first — a skill that
opens with edge cases teaches the edge cases.
```

`lrd skills create` writes this for you. If you hand-write a `SKILL.md`, do
not add fields of your own at the top level: put them under `metadata`, or the
skill stops loading in other harnesses.

`compatibility` is the field to be honest in. A skill that needs a cluster, a
credential or a network endpoint is useless to an instance without them —
saying so is what lets it be shared safely.

Keep a skill to one capability, and the `SKILL.md` under 500 lines. Put long
detail in `references/*.md` next to it and link it, so activation stays cheap.

## Writing commands into a skill

Prefer `lrd` commands over code. They work from any directory, they are
covered by the test suite, and they hold the invariants that raw file or git
operations bypass. Reach for Python or shell only for systems LRD does not
own — an API, a cluster, a database.
