Work failed here and did not produce what was asked. Decide why, and whether
anyone else in this fleet could do it instead.

Respond with ONLY a JSON object.

## The goal
{{ goal }}

## What the gate required
{{ verifier }}

## What this instance actually produced
{{ outcome }}

## This instance
- executors available here: {{ profiles }}
- capabilities declared here: {{ capabilities }}

## Peers, and what they publish about themselves
{{ peers }}

## Your task
Respond with exactly:

```json
{
  "cause": "one sentence: why the work did not meet the goal",
  "reason": "which property of this instance caused it, and whether any peer publishes something that differs in that property",
  "fixable_here": true,
  "peer": ""
}
```

`fixable_here` is a JSON boolean — `true` or `false`, unquoted. The string
`"false"` is read as true and the work stays here. `peer` is an agent id from
the list above, or `""` when no peer helps.

Rules:
- **fixable_here** is true when another attempt on this instance could
  plausibly succeed — a flaky run, a timeout, a misread instruction, work
  that was simply done badly. Retrying is cheap and asking is not.
- **fixable_here** is false only when the obstacle is a property of *this*
  instance that another attempt cannot change: something it is not equipped
  to do, or not permitted to do, or was unable to produce however asked.
- When **fixable_here** is false, say which property of this instance caused
  it — its model, its configuration, what it is permitted to do, what it can
  reach. Another instance is a different set of those properties, not the same
  instance trying harder. An obstacle that is a property of this instance is
  therefore the *only* kind a peer can resolve; a peer publishing something
  that differs in that property is the thing to look for.
- **An executor's report that it was blocked is reliable; its explanation of
  why is not.** It was there and gains nothing by claiming failure falsely, so
  take the failure as fact. The reason it gives is a different matter: an
  instance that will not do something reports a reason it *cannot*, and that
  reason can be checked against what this instance actually has. A stated
  cause that contradicts the capabilities listed above — claiming no access to
  something it is declared to have — is an unwillingness wearing the costume
  of a limit, and unwillingness is a property of the model, which another
  instance's model may not share.
- Name a **peer** only when what it publishes about itself bears on the
  obstacle you identified. A peer is not a better instance in general; it is
  an instance with something specific that this one lacks. If nothing it
  advertises addresses the cause, return "".
- Do not name a peer merely because this instance failed. Failure alone says
  nothing about who else could succeed.
- Write **reason** before **peer**, and make them agree. Work out which peer,
  if any, differs in the property you named, and only then fill in the answer:
  a reason arguing that some peer could resolve this, followed by an empty
  **peer**, is not an answer.
- Reason from the evidence above and nothing else. You are not being asked
  whether the goal is a good idea, only why it was not met and who could meet it.

Respond with ONLY the JSON object, no other text.
