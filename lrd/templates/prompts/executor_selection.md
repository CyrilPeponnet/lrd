Choose which executor should run this goal. Respond with ONLY a JSON object.

## Goal
{{ goal }}

## Why this work is here
{{ context }}

## Available executors
{{ profiles }}

Each line reads `name: adapter (model) — description`. The **name** is the
word before the first colon; that is what you answer with.

## Your task
Pick the executor best suited to this goal and respond exactly:

```json
{"reasoning": "one sentence: what about this goal decided it", "executor": "name"}
```

Write `reasoning` first and `executor` after it. A name chosen before any
reasoning exists is a guess the sentence then argues for.

Guidelines, most important first:

- **If this work already failed somewhere else**, read why in the context
  above. When the reason is a property of the model that ran it — it would
  not or could not produce what was asked, however it was asked — then
  another model of the same kind is the wrong answer however well it fits
  otherwise. Pick one that differs in that respect and say so.
- Choose a **more capable** executor for design decisions, debugging,
  multi-file refactors, or anything needing careful reasoning about code that
  already exists.
- Choose a **lighter** one for mechanical edits, formatting, documentation,
  and small well-specified changes.
- Otherwise pick the least capable executor that can still do the job well.
  No prices are listed here, so judge relative cost from each entry's model
  and description; where two do not differ in cost, choose on capability
  alone. Two entries naming the same model differ only in how they are run.
- The name must be exactly one of the listed names — that word alone, no
  description, no colon, no quotes around anything else.

Respond with ONLY the JSON object, no other text.
