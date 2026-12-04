You are looking at how one agent spent its effort over many runs, and your job
is to find what the **harness** is costing it.

## What the runs did
{{ survey }}

## How to read this

Each row is a command *shape* — the same step across different tasks, with the
task-specific parts removed. `runs` is how many separate runs it appeared in,
and that is the number that matters: a shape in one run is that task, a shape
in most runs is the harness.

**`calls` is tool calls, and a row is one call however much it does.**
`pytest | tail` is a single call that happens to pipe; `git add && git commit`
is a single call that happens to chain. Neither spends a call on the second
half, and `|` in particular costs nothing — it is how a command is written,
not a step the agent took. Do not add up the halves of a shape and call the
total effort. A previous run of this prompt did exactly that and proposed
removing 60 calls that did not exist.

## Your task

Name the **systematic** causes of effort that did not go into the work.

Rules, and the first two are what make this worth asking at all:

- **No task-specific fixes.** "Handle the empty-string case in titlecase" is
  about one task and is not an answer here. You are looking for things true of
  every run of this shape.
- **Propose structure, not exhortation.** Measured on this instance: an
  instruction demanding eight extra steps per task changed behaviour by one
  and a third steps, and a carefully written skill telling the agent to be
  more careful made it **13.7% more expensive**. Telling a model to try
  harder is the weakest available intervention. Changing what the harness
  *makes possible*, provides, or no longer asks for is the strong one.
- **A repeated workaround is a harness defect, not a habit.** If the agent
  does the same unprompted thing before every commit, something made the
  direct route impossible. Say what, if the data shows it.
- **Say what you would expect to change.** A claim with no predicted
  direction and rough size cannot be tested, and an untestable claim is an
  opinion however well argued.
- **If nothing systematic is here, say so.** A survey of a harness with
  little waste should return little. Inventing a finding to fill the field is
  the failure this prompt is designed around.

Write `reasoning` first.

```json
{
  "reasoning": "what the distribution shows, before you decide what it means",
  "findings": [
    {
      "observation": "what repeats, with the numbers from above",
      "cause": "what about the harness produces it",
      "change": "the structural change, specific enough to implement",
      "expected": "which number moves, which direction, roughly how much"
    }
  ]
}
```

Return `"findings": []` rather than something you do not believe.
