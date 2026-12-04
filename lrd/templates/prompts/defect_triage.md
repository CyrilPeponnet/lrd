Decide whether this run hit something wrong with the harness, something
missing from it, or something worth going and finding out.

## The goal that failed
{{ goal }}

## What happened
{{ outcome }}

## Evidence from the run
{{ evidence }}

`what was run` is the sequence of tool calls and what came back, newest last.
Read it before the final message: a run that hit a documented command, read
the error and guessed its way to the real one describes itself afterwards as
having simply done the job. **A command the harness itself rejected, followed
by a different form of the same command, is the harness contradicting its own
documentation** — and that is a defect however well the agent recovered.

## The framework you may repair
{{ framework }}

## Your task

There are three things worth reporting, and they are not the same.

A **defect** is the harness making the work impossible or unreasonable: an
instruction that contradicts another, a loop with no exit, a documented
command that cannot succeed as written, a tool that reports success without
doing anything. The test is counterfactual — **would a careful agent,
following the instructions it was given, still have failed?** If yes, the
instructions are the defect. If the agent simply did the work badly, it is
not.

A **gap** is something the harness does not have. It usually shows up on a
run that *succeeded*: the work got done the long way round because no command
did it, or the same twenty tool calls happen on every task of this shape and
one command would replace them. A gap is not a complaint that the work was
hard — it is a specific missing thing you can name and demonstrate.

An **investigation** is the honest answer when you can see that something is
wrong with how this went, and you do not know what would be better. Thirty
tool calls to do one thing is a fact; whether a different executor, a
different skill or a different arrangement would take fewer is a question,
and the way to settle a question is to go and measure it. An investigation
produces a *finding*, never a change. It is the right report when the
alternative is guessing at a fix you cannot demonstrate.

Most runs are none of the three. A wrong approach, a missed edge case, a
service that was down: those are the work, not the harness. Say so and stop.

Write `reasoning` first, then the verdict — a judgement made before the
reasoning exists is a guess the reasoning then argues for.

```json
{
  "reasoning": "what the evidence shows, and why the harness is or is not implicated",
  "kind": "none",
  "summary": "one line naming it, empty when there is nothing to report",
  "reproduction": "",
  "question": "",
  "decides": ""
}
```

Rules:

- `kind` is exactly `"defect"`, `"gap"`, `"investigate"`, or `"none"`.
  Anything else is read as `none` and nothing is filed.

For a **defect** or a **gap**:

- `reproduction` is a **shell command that fails right now** — because the
  defect is there, or because the missing thing is missing. It is checked
  before anything is filed: a command that already passes proves nothing and
  the report is discarded. Leave it empty if you cannot write one.
- **Write every path relative to the repository root.** The repair happens in
  a *worktree* of the framework, and the gate runs there. A command naming
  the framework directory above by its absolute path reads the shared
  checkout instead — the one the fix is not in — so it stays red however
  correct the work, and nothing in the output says why. `grep -q x
  lrd/templates/skills/memory/SKILL.md`, never
  `grep -q x /srv/lrd/lrd/templates/skills/memory/SKILL.md`. This is checked
  and the report is refused without it.
- Prefer the narrowest thing that goes red — one test, one grep, one short
  script. A whole suite fails for many reasons and proves none of them.
- **A reproduction is a specification of the fix.** Whatever makes it pass is
  what gets built, by a model that is shown your command, told to make it
  pass, and shown the command again every time it fails. Your reasoning does
  not travel with it. So before you write one, ask what the *cheapest* way to
  turn it green would be, and whether that is the change you want.
- **When the defect is a contradiction between two things**, a command copied
  from one of them can only be satisfied by changing the **other**. This is
  the trap and it has been sprung: a judge correctly diagnosed "the skill
  documents `--summary`, the CLI requires `--description`" and wrote the
  *documented* command as its reproduction. The executor fixed the
  documentation — the right repair — and the gate stayed red, because the
  gate was asking for the CLI to grow a `--summary`. So it added one, and
  dropped the `required` constraint that a design note in the same file
  explains at length. A correct repair scored as a failure and a harmful one
  was built to satisfy the gate.
  Write a reproduction that tests the **relationship** instead: that every
  flag the skill documents is one the CLI accepts. Then either side may move
  and the check still means what you meant.
- **Say which side is wrong** in `summary`. "A contradicts B" names a fact and
  no repair; "the skill's example is stale — the CLI's flags are correct" is
  a fact and a direction, and the direction is the half that survives into
  the work.
- Do not put the expected answer in the command. Whatever it contains is
  shown to whoever fixes it.
- **"It would be nicer if" is not a gap.** A gap has a shape you can write a
  failing command against.

For an **investigation**:

- `question` is the thing you do not know, written so that evidence could
  settle it. "Is the harness slow" cannot be settled. "Do the tasks of this
  shape take fewer tool calls under a different executor" can.
- `decides` names **what would change depending on the answer** — and the
  answer must be able to come out either way. If you cannot say what you
  would do differently if the answer were no, do not file it: that is
  curiosity, and this instance has work to do.
- Leave `reproduction` empty. An investigation changes nothing, so there is
  nothing to demonstrate; what it owes instead is a finding that could have
  come out the other way.

And for all of them:

- **What you cannot demonstrate is not a defect and not a gap.** If the
  shape of the problem is real but the fix is a guess, that is exactly what
  `investigate` is for. If you do not even have a question worth the run,
  say `kind: "none"` and explain what you would need to see. That is a
  useful answer; a guess dressed as a repair is not.
