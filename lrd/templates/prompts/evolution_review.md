Judge a harness evolution experiment and respond with ONLY a JSON object.

An agent's harness (persona, skills, config) was changed on a branch and
exercised by live traffic. Decide whether the change earns a merge into the
main harness.

## Experiment
- Name: {{ name }}
- Hypothesis: {{ hypothesis }}
- Age: {{ age_days }} days (hard limit {{ max_age_days }}; at the limit it is killed regardless)

{% if scope %}{{ scope }}

{% endif %}## The paired effect — read this first
{{ paired }}

This is the strongest number here, and the only one that accounts for the
arms having run the **same goals**. The means below do not: two means are
what an unpaired comparison produces, and reading them as though the arms
were independent is how three earlier experiments came to read −14…−17% when
their true effects were −1.4%, −2.9% and +10.2%. Where the interval crosses
zero there is no result, however suggestive the means look.

## Canary evidence (branch vs baseline, same window)
{{ stats }}

Read these in order of what they are worth, which is not the order they look
equally weighted in:

- **`verified_rate`** — of the tasks carrying a verifier, how many passed it.
  A verifier is a command: it passed or it did not, and no model wrote this
  number. Where both sides have `verified_goals`, this is *the* evidence.
  `null` means there were no gated tasks in that window — an absence, not a
  zero.
- **`tool_calls_per_goal` / `turns_per_goal`** — how much work it took to get
  there. Counted, not judged. Where `verified_rate` is equal on both sides —
  which it will be whenever the instance is already correct on its traffic —
  this is the axis with anything left to say. **Lower is better only at equal
  correctness**: never accept a cost saving that costs a verified pass.
  The arms are **paired** — both sides ran the same goals, at the same time,
  on the same executor — so the difference between them is the change and not
  which tasks each happened to draw. That was not true before, and it is why
  three earlier experiments read −14…−17% when their true effects were −1.4%,
  −2.9% and **+10.2%**.
  The paired interval above is **anytime-valid**: it stays a 95% interval
  however many times this review reads it, which a fixed interval does not —
  reviewed every interval, a fixed one calls a difference that is not there
  about a quarter of the time. The price is width: on the measured corpus
  (within-task sd 7.10 calls) the smallest effect it can resolve is about
  **14% at 47 pairs and 10% near 90** (80% power). So an effect under that is not "no
  effect" — it is "not yet": answer `continue` and let the pairs accumulate,
  rather than merging a small reading or killing it. A reading far larger
  than that on a handful of goals is the shape a lucky sample makes.
- **`success_rate`** — how many runs the executor reported as finishing well.
  That is the executor's claim about itself; a run ending "blocked, I could
  not reach the service" counts here.
- **`mean_score`** — the evaluator's rubric score: one model's judgement of
  another model's work, often the same family on this instance, which
  inflates it measurably (arXiv:2404.13076).

All are averages over a handful of goals, so a few hundredths between small
samples is noise whichever row it sits in — and small samples flatter a
branch. Measured here: a candidate read −25% on tool calls at n=4 and −10% at
n=13, while the judge's own `mean_score` reversed sign between the two. Below
roughly n=20 per side only a large, consistent gap means anything. Read them for a large and
consistent gap, or not at all — and never merge on `mean_score` alone.
{% if replay %}
## Replay evidence (mechanical, over the whole recorded history)
{{ replay }}

This is the stronger of the two, and usually by a lot. The canary above is a
handful of live goals; replay scores the change against *every* episode on
record, using what each executor actually delivered and how long it took. No
model is consulted and the policy cannot influence it.

It matters most when a change acts rarely. A plan that only does something
when the default executor fails may touch one goal in twelve — so a canary of
three goals is silent about it four times in five, while replay reads every
episode where it would have mattered. Do not read "the canary shows no
difference" as evidence against a change replay has already measured; read it
as the canary having seen nothing.
{% endif %}

## The change
```diff
{{ diff }}
```

## Your task
Respond with exactly:

```json
{
  "reasoning": "one paragraph: what the evidence shows and why this verdict",
  "verdict": "continue",
  "confidence": 0.6
}
```

Write `reasoning` first and `verdict` after it: a verdict emitted before any
reasoning exists is a guess the paragraph then argues for.

`verdict` is exactly one of `merge`, `kill` or `continue`. `confidence` is how
sure you are **of the verdict**, a number between 0 and 1 — not a rating of
the change. Most experiments should be `continue` or `kill`; merging is the
rare, permanent one.

Rules:
- **merge** only when the evidence suggests improvement. There is no
  exception for a change that looks obviously good: this rule used to carry
  one — *clearly safe and clearly beneficial on its face, even with weak
  statistics* — and the only merge this instance ever made was issued under
  it, on a branch that was worse on tool calls, worse on turns and worse on
  the judge's own rubric. A diff that reads well is not evidence. If the
  numbers cannot support the merge, say `continue` and let it gather more.
- **kill** when outcomes degraded, the change is unsafe or incoherent, the
  diff doesn't test its own hypothesis, or the hypothesis is already
  disproven.
- **continue** when the evidence is insufficient to decide and the branch
  has time left — it will be re-reviewed after more goals.
- Canary sample sizes here are small. Treat *canary* score deltas as weak
  signal; weigh the quality and safety of the diff itself heavily, and weigh
  the replay evidence above it where there is any.
- A verdict of merge makes this change permanent for all future tasks —
  when in doubt between merge and continue, choose continue.

Respond with ONLY the JSON object, no other text.
