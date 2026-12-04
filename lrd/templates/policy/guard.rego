# Invariants every answer must satisfy, whoever produced it. Tier 0: no
# evolved policy can edit this, which is the entire point — the same reason
# the replay scorer and the test suite are Tier 0.
#
# This replaces five ad-hoc lambdas scattered through daemon.py, three of them
# identical copies of the same `choice in eligible` check.
package lrd.guard

import rego.v1

deny contains msg if {
	input.point in {"competitors", "attempts"}
	some step in input.choice
	name := profile_name(step)
	not name in input.profiles
	msg := sprintf("%s: unknown profile %q", [input.point, name])
}

deny contains msg if {
	input.point == "attempts"
	count(input.choice) > input.max_attempts
	msg := sprintf(
		"attempts: plan of %d exceeds max_attempts %d",
		[count(input.choice), input.max_attempts],
	)
}

deny contains msg if {
	input.point == "competitors"
	count(input.choice) > input.max_compete
	msg := sprintf(
		"competitors: %d exceeds max_compete %d",
		[count(input.choice), input.max_compete],
	)
}

deny contains msg if {
	input.point == "peer"
	input.choice != ""
	not input.choice in {p.agent_id | some p in input.peers}
	msg := sprintf("peer: %q is not a peer of this instance", [input.choice])
}

deny contains msg if {
	input.point == "peer"
	input.choice != ""
	input.choice in object.get(input, "declined", [])
	msg := sprintf("peer: %q already declined this goal", [input.choice])
}

# An invariant nothing expresses today: a credential must not leave this host
# because a policy decided it should.
deny contains msg if {
	input.point == "peer"
	input.choice != ""
	some need in object.get(input, "needs", [])
	startswith(need, "env:")
	msg := sprintf("peer: refusing to delegate work needing %q", [need])
}

profile_name(step) := step if is_string(step)

profile_name(step) := step.profile if is_object(step)
