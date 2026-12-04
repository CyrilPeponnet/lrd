Several executors attempted the same goal. Elect the best result and respond
with ONLY a JSON object.

## Goal
{{ goal }}

## Candidates
{{ candidates }}

## Your task
Respond with exactly:

```json
{
  "assessment": "one sentence per candidate, naming it: did it deliver, and how good is the change",
  "reasoning": "one paragraph: what decided it between the ones that delivered",
  "winner": "exact-candidate-name"
}
```

Write `assessment`, then `reasoning`, then `winner` — in that order. A winner
named before any reasoning exists is a guess the rest of the object then
argues for.

Assess every candidate against the goal on its own before comparing any two.
The order they appear in is the order they happened to finish and carries no
information. Neither does a candidate's name: `fast`, `deep` and the rest are
labels an operator chose, not evidence about this run.

Judge on, in order:

1. **Did it deliver?** A candidate whose gate failed, or that committed nothing,
   loses to one that did — regardless of how well it describes itself.
2. **Quality of the change.** Read the diffstat and commits: is the change
   complete, focused, and consistent with the goal? A longer summary is not a
   better result. Prefer the smallest change
   that fully does the job over a larger one that does more than was asked.
3. **Cost.** When two candidates deliver comparable work, the cheaper one wins —
   a materially cheaper result of equal quality is the better result.
   Cost figures come from the executors themselves, not from a price list
   here: a local or self-hosted model reports `$0` or nothing at all. Treat
   `$0` and "not reported" as *unknown*, never as free — compare those
   candidates on output tokens and the quality of the change instead.

`winner` is the name exactly as it appears after `###` above — that word
alone, no `#`, no quotes, no description. A name that is not one of those
listed is discarded and the race is decided without you.

Respond with ONLY the JSON object, no other text.
