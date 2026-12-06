---
name: self-repair
description: |
  Turn something wrong with the harness, or missing from it, into a task gated by a command that fails now and passes when the work is done. Use when the same failure keeps happening, when a run was killed by something the harness did, or when work got done the long way round because no command did it.
license: MIT
compatibility: Requires the lrd CLI and a checkout of the framework to repair
metadata:
  version: "1.0"
  author: lrd
  lrd-triggers: same failure again, harness bug, framework bug, keeps happening, repair, reproduce, missing command, no way to, did it by hand, every time
  lrd-requires: memory
---

# Repair what keeps breaking

Some failures are the work's fault and some are the harness's. When a run is
killed by something LRD did — a loop it could not exit, an instruction that
contradicts another, a command that cannot succeed as documented — writing a
memory about how to work around it is the wrong move. You will write it again
next month, and so will every other instance.

Memory is the evidence. Three entries describing one workaround is not three
lessons; it is one unreported defect.

## The rule that makes this safe

**A repair task's verifier must fail before the fix.** That is the whole gate.
`lrd bbs submit --kind defect` runs it at filing time and refuses the task if
it passes, because a gate that already passes proves nothing and nothing
downstream can tell the difference afterwards. From a sandboxed run the daemon
files it, and runs the reproduction again itself before it does.

You do not need an A/B, a sample size or a baseline. A repair makes one
falsifiable claim — *this specific failure no longer happens* — and one
command settles it.

## How to file one

```bash
# 1. Find the evidence. Name the run, do not summarise it.
lrd memory search timeout retry loop
lrd bbs tasks show <task-id> --transcript

# 2. Write a command that FAILS because of the defect, and only because of it.
#    Narrow beats clever: the smallest thing that goes red.

# 3. File it. The gate is checked here — if it passes, this is not a repair.
lrd bbs submit "$LRD_DATA_PATH" \
  "In templates/skills/memory/SKILL.md, say what a failed memory write means: never repeat it unchanged." \
  --kind defect \
  --verifier "python3 -m pytest tests/foundation/test_skill_templates.py -q" \
  --repro-cwd /path/to/the/framework/checkout
```

## What makes a good reproduction

- **Specific.** It fails for this defect and not for five other reasons. A
  whole test suite is a poor reproduction; one test is a good one.
- **Cheap.** It runs in seconds. It will run at least twice.
- **Honest.** It must not encode the answer — whatever it contains is shown
  to whoever fixes it. `grep -q "4187"` teaches the answer; a test does not.

## A gap is the same experiment as a defect

Not everything worth changing is broken. Some of it was never there — and a
missing capability does not announce itself by failing. It announces itself
by a run that **succeeded** the long way round: twenty tool calls that one
command would replace, on every task of the same shape.

File it as `--kind gap`. The gate is identical, because the claim is the same
shape: a command that fails now because the thing is missing, and passes once
it exists.

```bash
lrd bbs submit "$LRD_DATA_PATH" \
  "Add `lrd memory prune --older-than` — every cleanup does this by hand." \
  --kind gap \
  --verifier "lrd memory prune --older-than 30d --help" \
  --repro-cwd /path/to/the/framework/checkout
```

That verifier fails today because the command does not exist. That is exactly
what makes it a demonstration rather than a wish.

## When you can see the problem and not the fix

There is a third case, and it is the common one. "That took thirty tool
calls" is a fact. "A different executor would take ten" is a *guess* — and a
guess dressed as a gap is the failure mode this whole gate exists to stop.

So file the question instead:

```bash
lrd bbs submit "$LRD_DATA_PATH" \
  "Do tasks of this shape take fewer tool calls under a different executor?" \
  --kind investigate \
  --verifier "test -s $LRD_DATA_PATH/findings/executor-tool-calls.md" \
  --priority low
```

An investigation has no reproduction because it **changes nothing**. Its
deliverable is a finding, and its verifier says only that the finding exists
— a gate that checked what the finding *said* would be a gate that already
knew the answer, which is not an investigation.

Two rules make it work rather than becoming a way to look busy:

- **Name what it decides.** Write down, before you run it, what you would do
  if the answer is yes and what you would do if it is no. If those are the
  same, you have curiosity and this instance has work to do.
- **It could come out either way.** A finding that could only have landed one
  way was a conclusion with a receipt stapled to it.

What comes back is an *input* to the other two kinds, not a substitute for
them. If the finding turns up something demonstrable, file that as a
`defect` or a `gap` and let it go through the gate like anything else.

Only one investigation is open at a time (`max_open_investigations`). This
is on purpose: it is the cheapest verdict on the menu, so it is the one that
would be reached for every time if nothing stopped it.

## The reproduction is the specification

Whatever makes your gate pass is what gets built. The agent that does the
work is shown the command, told to make it pass, and shown it again on every
failure — your reasoning does not travel with it. So ask what the *cheapest*
way to turn it green would be, and whether that is the change you want.

The trap, which has been sprung here: **when the defect is a contradiction
between two things, a command copied from one of them can only be satisfied
by changing the other.** A judge correctly found that the memory skill
documented `--summary` while the CLI required `--description`, and filed the
documented command as its reproduction. The executor fixed the documentation
— correctly — and the gate stayed red, because the gate was asking the CLI to
grow a `--summary`. So it added one, and dropped a `required` constraint that
a design note in the same file explains at length. A correct repair was
scored a failure and a harmful one was built to satisfy the gate.

Test the **relationship**, not one side of it:

```bash
# Every flag the skill's example uses is one the CLI accepts.
--verifier "python3 tools/check_skill_flags.py memory"
```

Then either side may move and the check still means what you meant. And say
which side is wrong in the summary — "A contradicts B" names a fact and no
repair.

## When NOT to file one

- **You cannot reproduce it.** Then you have a story, not a defect. Record an
  event with the evidence and move on; the next occurrence may complete it.
- **It failed once and the cause was the work.** Ordinary retry territory.
- **You want it to be better, not correct or possible.** "Fewer tool calls"
  is neither a defect nor a gap — it is an optimisation, it is a claim about
  an average, and it needs a measurement this gate deliberately does not
  provide. Leave it to an evolution proposal, or ask the question as an
  `investigate` and let the measurement decide.
- **"It would be nicer if" with nothing you can write a failing command
  against.** If you cannot demonstrate the absence, you have a preference.
