Run LRD's harness evolution proposal.

Your current working directory is a dedicated git worktree of this agent's
instance repository, on an experiment branch. Changes you commit here do NOT
take effect immediately — the branch will be exercised by live traffic and an
LLM judge decides later whether to merge or kill it, comparing outcomes
against the current harness. Work ONLY in this directory.

{% if survey %}## Where this harness's recent runs spent their effort

Counted from the live harness's own transcripts, no model involved. Each row
is a call *shape* — the same step across different tasks. `runs` is how many
separate runs it appears in (a shape in most runs is the harness, not a task),
and `per run` is how often a run makes it.

```
{{ survey }}
```

Start here rather than re-deriving it from raw transcripts. Read transcripts
to find out *why* a shape repeats — not to count it again.

{% endif %}{% if scope %}## Your scope

This proposal changes only {{ scope }}

{% endif %}Steps:

1. Decide which surface to change.
{% if decisions %}   A *policy* change needs nothing but the decision record below — go
   straight to it. Any other change means reading what is here first:
{% endif %}   `{{ data_rel }}/agent.md` (persona),
   `{{ data_rel }}/skills/` (SKILL.md capabilities), `config.yaml`. Only these
   files and this directory; nothing outside it is yours.
{% if decisions %}
### What this agent has been deciding, and how it turned out

{{ decisions }}

### Policies

A policy is **data**, not code: `{{ data_rel }}/policies/rules.json`. The
framework ships the rules that read it, so what you write is a table from a
goal's `kind` to a choice, plus a `default`. Anything you leave out keeps
today's behaviour, so a policy is a diff against the status quo rather than a
rewrite of it.

**A policy decides and never acts.** It cannot read files, run commands or
call anything — Rego has no way to. The worst a bad policy can do is choose
badly, and the framework's guard refuses a choice that breaks an invariant.

#### The smallest policy that does anything

```json
{"lrd": {"rules": {"attempts": {"default": ["fast", "base"]}}}}
```

That says: try `fast`; if it fails its verifier, try `base`. It is a complete,
valid policy. Most policies that have ever merged here look like this.

#### Routing by kind

```json
{"lrd": {"rules": {
  "attempts": {
    "algorithm": ["fast"],
    "robustness": ["deep"],
    "default": ["base"]
  }
}}}
```

A `kind` with no entry falls to `default`. A task submitted with no kind at
all also falls to `default`.

#### Giving a profile a deadline

```json
{"lrd": {"rules": {"attempts": {
  "default": [{"profile": "fast", "budget": 90}, "deep"]
}}}}
```

A profile that passes its budget is stopped and counted as not delivering, and
the next entry takes over. This is what makes escalation pay: a cheap profile
that fails *slowly* costs more than the capable one it was meant to save.

#### The three decision points

- **`attempts`** — profiles to try IN ORDER, stopping at the first that
  delivers. Pays only as far as it had to go: a later entry runs only if every
  earlier one failed its verifier. Omit it, or return `[]`, to keep the
  default — the chosen profile, retried with the verifier's own output.
  Context: `goal`, `kind`, `profiles`, `default_profile`, `max_attempts`.

- **`competitors`** — profiles to RACE in parallel. All of them run and the
  best result is kept, so this pays for every profile named. Omit it to keep
  the default profile. Context: `goal`, `kind`, `profiles`, `requested`,
  `default_profile`, `max_compete`.

  You are **not** asked whether to explore. The daemon races the whole pool on
  its own schedule whatever you say here, because a policy that stopped
  exploring would score well once and leave nothing to score after that.

- **`peer`** — which fleet peer gets this goal. The peers in the context
  arrive **already ranked**, best first, so picking is enough and ranking is
  not yours to redo. Rarely worth changing.

#### Prove it before you commit — it takes 10ms

```bash
opa check --strict {{ data_rel }}/policies/     # does it compile?
opa test {{ data_rel }}/policies/               # do your own tests pass?
```

Ship tests beside the rules, in `{{ data_rel }}/policies/rules_test.rego`.
They are the cheapest gate there is, and a bundle that fails them never
reaches replay:

```rego
package lrd_test

import rego.v1

import data.lrd

test_algorithm_goes_to_fast if {
	lrd.attempts == ["fast"] with input as {"point": "attempts", "kind": "algorithm"}
}

test_an_unknown_kind_falls_to_the_default if {
	lrd.attempts == ["base"] with input as {"point": "attempts", "kind": "nonsense"}
}

test_a_task_with_no_kind_falls_to_the_default if {
	lrd.attempts == ["base"] with input as {"point": "attempts"}
}
```

That last test matters more than it looks: a task submitted without a `kind`
has no such key at all, which is a different case from an unknown one.

#### If a table genuinely cannot express it

Write `{{ data_rel }}/policies/extra.rego` in package `lrd`. Rego is
declarative and its parser is strict; `opa check --strict` will name the fix
("`if` keyword is required before rule body"), so iterate against it rather
than guessing. But reach for this only if you have a hypothesis a table cannot
hold — none of the policies that have merged here needed one.

#### How it will be judged

Before it sees any traffic, a proposed policy is **replayed over the episodes
above** and must beat what it replaces by a margin. So a hypothesis about
scheduling is cheap to test and fast to refute — and a policy that cannot be
justified from the record above will simply lose.

Replay scores your choice on an episode **only where every profile you name
actually ran there**. The per-profile rates are aggregates across all the races
a profile happened to be in; they are not permission to pair any two. Check the
"raced together" list: a combination absent from it scores as no evidence, not
as an improvement, however good the rates make it look. If the pairing you want
has never been run, choose among the ones that have.

**If you are changing the policy, the record above is all the evidence there
is.** Do not go reading the framework source to understand how scheduling
works — what is above is the whole contract, the implementation is not yours
to change, and time spent exploring it is time not spent on the deliverable.
Write the file, check it, test it, commit, stop. It is normally under ten
lines of JSON.
{% endif %}
2. Form ONE focused, falsifiable hypothesis, e.g.:
   - "the persona should emphasize X because recent tasks are mostly X"
   - "a SKILL.md for Y would prevent the repeated mistakes seen in Y tasks"
   - "skill Z's instructions cause the failures seen in Z-related events"
   - "this instance now does enough X to offer it to the fleet"
   - "these tasks fail because the run never checks its own work — a step
     that runs the verifier before finishing would catch them"
   - "the executor is invoked without X, and the failures all look like X"
   - "the executor keeps doing Y, which the tool could make unnecessary — a
     change to the tool in `{{ data_rel }}/tools/` removes it" (a tool change)

### The scaffolding is in scope, and it is where gains have actually come from

**Which tools the executor gets is the strongest lever you have, and it lives
in `{{ data_rel }}/agent.md`**, under `tools:`, per executor adapter:

```yaml
tools:
  pi: [--no-builtin-tools, -e, /path/to/extension.ts]
  claude_code: [--disallowedTools, Bash]
```

Those arguments are handed to the executor on every run, and an experiment
arm runs **its own branch's** `tools:` — so a tool-policy change is measured
by the paired canary like anything else. `{harness}` in an argument expands
to this harness's own directory, so **tool code can live inside the harness**
(`-e {harness}/tools/x.ts`) and a branch can change what a tool *does*, not
only which one is loaded — the same way it edits a skill.

This is the lever that has measurably worked here. When a run shows the
executor doing something the harness could make impossible or unnecessary,
changing the tool closed the gap; writing a note telling the model to behave
differently narrowed it a little and decayed. If your own memory records a
failure mode with a mechanical shape, ask what the tool could do about it
before asking what the persona should say.

**Do not put tool changes in `config.yaml`.** It is a path you may edit, but
an experiment arm does not run its branch's `config.yaml` — executors are
built once from the live one — so a change there is compared against an
identical harness and the canary measures nothing about it. The review will
be told so.

So "give the executor a tool that does X", "take away a tool it misuses",
"change what a tool returns" are all proposals you may make, through the
same gates. This is the region where self-improving systems have
measurably gained: the Darwin Gödel Machine's jump from 20% to 50% on
SWE-bench came from better editing tools, long-context management and a
peer-review step — scaffolding, not a smarter model. The model you run on is
fixed. **The whole available gain is the distance between using it badly and
using it well**, and the words in the persona are the weakest way to close it:
measured here, a persona demanding eight extra steps changed behaviour by one
and a third.

### Skills and offers are different things — do not confuse them

A **skill** (`{{ data_rel }}/skills/`) is context loaded into this instance's
own executor. Skills get finer and more numerous as the instance learns; that
is what learning looks like here, and a skill about this instance's own repo,
tooling or habits is a perfectly good skill.

An **offer** (`offers:` in `{{ data_rel }}/agent.md`) is published to other
agents in the fleet, in A2A `AgentSkill` shape:

```yaml
offers:
  - id: security-review
    name: Security review
    description: >
      Review a diff or repo for injection, authz and secret-handling defects;
      returns findings with file, line and severity.
    tags: [security, review, audit]
```

The test for an offer is **requestability**: could a peer that does not have
what you have formulate this request and get an answer back? A procedure for
your own working tree fails it — the peer would have to ship you the tree.
Know-how a peer wants is copied (`lrd fleet adopt`), not delegated, so it
belongs in `skills/` and nowhere else. Adding an offer nobody can send you
makes this instance harder to route work to, not easier.

You may add an offer you have not proved yet: peers rank on delivered work
before advertised work, so an unproven claim cannot displace someone who has
actually done the job. What it cannot be is vague — an offer with a thin
description is worse than no offer at all, because it is read by another
agent's model deciding where to send real work.

3. **Commit the change before you refine it.** You are on a wall clock, and
   a run killed mid-analysis delivers nothing — measured, not hypothetical:
   in one campaign four proposals in five produced an excellent diagnosis and
   **no commit**, one of them spending 533 seconds of a 600-second budget
   reading transcripts before it was stopped. An analysis you did not commit
   is indistinguishable from an analysis you did not do.

   So: form the hypothesis from what you have already seen, make the smallest
   change that tests it, commit, and only then go back for more evidence if
   time remains. One or two targeted reads before the commit, not a sweep.

   Make the smallest change that tests the hypothesis. You may ONLY touch:
   `{{ data_rel }}/agent.md`, `{{ data_rel }}/skills/`,
   `{{ data_rel }}/prompts/`, `{{ data_rel }}/tools/`,{% if decisions %} `{{ data_rel }}/policies/`,{% endif %} `config.yaml`.
   Touching anything else voids the experiment — the merge gate kills any
   branch whose diff leaves these paths.
4. Commit with the hypothesis as the message, in this exact shape:
   ```
   evolve: <hypothesis ≤ 50 chars>

   Goal: harness evolution proposal
   Outcome: success
   Entities: none
   Trigger: {{ trigger }}
   Evidence: <why you believe this will improve outcomes>
   ```
   The commit subject IS the recorded hypothesis — make it precise.
5. Run `lrd evolution check {{ name }}`. It lists what the executor would
   silently fail to load — a skill with no `description:`, a `name:` that
   differs from its directory, a persona that does not parse, code that does
   not compile — and always-on text grown past its cap. Fix, commit, and run
   it again until it says clean: the same check gates this task.

If you find no change worth testing, make no commits and say so — an empty
experiment is killed automatically, which is the correct outcome.
