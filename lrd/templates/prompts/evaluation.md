Evaluate the following task execution and respond with ONLY a JSON object.

## Original Goal
{{ goal }}

## Execution Result
- Outcome: {{ outcome }}
- Summary: {{ summary }}

## Execution Output
{{ output }}
{% if verifier_cmd %}
## Verifier (the submitter's own definition of done — it outranks everything above)
`{{ verifier_cmd }}` **{{ "FAILED" if verifier_failed else "PASSED" }}**{% if verifier_failed and verifier_output %}:
```
{{ verifier_output }}
```{% endif %}
{% if verifier_failed %}The run did not do what was asked, however it reads: `goal_met` is false and `produced` is false. Say what the verifier rejected; do not explain the failure away.
{% endif %}{% endif %}
{% if deliverable %}
## Deliverable (git evidence from the task branch — weigh this above the summary)
{{ deliverable }}
{% endif %}
## Your Task
Analyze this execution and respond with a JSON object in this exact format:

## Score it by answering four questions, not by picking a number

Each is a JSON boolean — `true` or `false`, unquoted, never a string.

- **produced** — what the goal named now exists: the file or change in the
  deliverable, or, for a goal that only asked a question, the answer itself in
  the final message. A description of what *would* be produced is `false`.
- **complete** — every part of the goal was addressed. "Read X, work out why,
  and write Y" is `false` if only X was read, however well.
- **checked** — the run shows evidence it works: test output, a command and
  what it returned, a file read back. Asserting that it works is `false`.
- **clean** — it did what was asked and not more, and left nothing obviously
  to redo.

`quality` is read straight off this table from how many of the four are true.
Do not compute it any other way, and do not report how sure you are — that is
not what this number is for.

| true  | 4   | 3    | 2   | 1    | 0   |
|-------|-----|------|-----|------|-----|
| quality | 1.0 | 0.75 | 0.5 | 0.25 | 0.0 |

## Your Answer

Write `outcome_assessment` FIRST and the verdict fields after it: a verdict
emitted before any reasoning exists is a guess the rest of the object then
argues for.

```json
{
  "outcome_assessment": "brief assessment of whether the goal was achieved",
  "produced": true,
  "complete": true,
  "checked": false,
  "clean": true,
  "quality": 0.75,
  "goal_met": true,
  "follow_up_goals": ["goal if needed"]
}
```

The booleans above are an example of the shape, not of the answer. Fill in
what this run actually did.

Guidelines:
- **goal_met** is `produced` AND `complete`. Nothing else enters it.
- **goal_met** answers one question: did this run produce what the goal asked
  for? Not whether the attempt was reasonable, well explained or honest — a
  clear account of why the work could not be done is useful, and is still
  `false`. Work that was declined, deferred, partially done, or replaced with
  a description of what would have been done is `false`. Judge the artifact
  against the goal, not the effort against the circumstances.
- **The goal decides what was wanted — not the run.** Read the goal first and
  settle what it asked for before looking at what happened, because a run that
  did something narrower will describe that thing convincingly and it is easy
  to adopt its framing. If the goal names something to write, change or
  produce, it is not met until that exists, however well the executor did the
  part it attempted. If the goal only asks for something to be looked up, read
  back, checked or answered, it is met when the answer is in the result:
  nothing needed committing, and "no commits on the task branch" is then a
  fact about the task rather than a failure.
- A goal with several parts is met when all of them are. "Read X, work out
  why, and write Y" is not met by reading X, even accurately and verbatim.
- `LRD-PRODUCED:` names what the executor says it made. Treat it as a
  pointer to check, not as the answer: look for the thing it names.
- The executor may end with `LRD-VERDICT`. It is its own claim, not a
  finding, and the two answers do not carry equal weight. `blocked` is strong
  evidence: nothing is gained by reporting failure falsely, and the executor
  is the only party that was there. `done` is a claim to check against the
  deliverable — a run that reports `done` and commits an explanation of why
  the work could not be done is `goal_met: false`, whatever it called itself.
- The execution output is the END of a raw event stream and starts
  mid-run. Early tool errors (file-not-found, a failed first attempt) are
  ordinary and were often recovered from — judge the final state and the
  final message, not transient noise.
- Only suggest follow-up goals if truly necessary (incomplete work, errors to fix)
- Keep arrays empty [] if nothing applies
- Be concise

Respond with ONLY the JSON object, no other text or explanation.
