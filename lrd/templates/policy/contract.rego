# The decision contract. Tier 0 — shipped with the framework, never edited by
# an instance. What an instance evolves is `rules` (see rules.json), which is
# data, not code.
#
# The contract hands a policy FACTS and never asks it to compute. `peers`
# arrives already ordered best-first, ranked by `federation.routing.rank`, for
# the same reason the replay scorer is Tier 0: a policy that can rank is a
# policy that can influence what measures it.
package lrd

import rego.v1

# --- competitors: which profiles race this goal --------------------------
#
# Two sources, in order: what the instance's rules say for this kind, and —
# when they say nothing — what the submitter actually asked for with
# `--compete`. The second used to be missing, so every instance carrying a
# rules.json ignored `--compete` silently and ran one profile. The Python
# default has always honoured it; the Rego bundle wins where both exist, so
# the migration quietly removed a documented flag.
default competitors := []

# Named as a rule rather than called inline, because `not f(x)` on a function
# does not bind the way it reads: the negation was silently never true and the
# fallback below never fired.
raced_by_rule := by_kind(data.lrd.rules.competitors)

competitors := c if {
	input.point == "competitors"
	c := raced_by_rule
}

competitors := c if {
	input.point == "competitors"
	not raced_by_rule
	c := [name | some name in object.get(input, "requested", [])]
}

# --- attempts: the ordered plan, stopping at the first that delivers ------
default attempts := []

attempts := a if {
	input.point == "attempts"
	a := by_kind(data.lrd.rules.attempts)
}

# --- peer: who to delegate to, out of an already-ranked list --------------
default peer := ""

peer := id if {
	input.point == "peer"

	# Work this instance can do, it does. Delegating what you are able to run
	# costs a round trip and somebody else's capacity and buys nothing a
	# policy can measure.
	count(input.local_missing) > 0

	candidates := [p |
		some p in input.peers
		count(object.get(p, "missing", [])) == 0

		# A peer that refused this exact goal is not a candidate for it: the
		# reason it gave will not have changed by the next cycle.
		not p.agent_id in object.get(input, "declined", [])
	]
	count(candidates) > 0
	id := candidates[0].agent_id
}

# --- the one shared rule: a kind lookup with a default --------------------
#
# `kind` is resolved through object.get rather than read directly. A task
# submitted without one has no `kind` key at all, and `rules[input.kind]` on a
# missing key is undefined — which makes the whole rule undefined and returns
# the empty plan instead of the default. Found by `opa test`, not by reading.
kind := object.get(input, "kind", "")

by_kind(rules) := rules[kind] if rules[kind]

by_kind(rules) := rules.default if {
	not rules[kind]
	rules.default
}
