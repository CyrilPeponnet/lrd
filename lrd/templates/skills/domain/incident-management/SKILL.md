---
name: incident-management
description: |
  Run an incident from alert to resolution — track state, keep a timeline, escalate, and write the postmortem. Use when handling alerts, investigating outages, or closing out an incident.
license: MIT
compatibility: Requires the lrd CLI; the examples use kubectl
metadata:
  version: "3.0"
  author: lrd
  lrd-triggers: incident, alert response, investigate alert, outage, issue tracking, escalate, resolve incident, postmortem
  lrd-requires: memory
---

# Incident Management

An incident is a **timeline file** that grows as you work, and it is the
task's deliverable: `incidents/<id>.md` in your working directory. One file per
root cause — several alerts can belong to the same incident. Memory gets only
what a later incident needs: the lesson.

## 1. Check what is already known

```bash
lrd memory search "api-server oom connection pool"
lrd bbs tasks list --state completed --json | grep -i api-server
```

The fix that worked last time is usually the fix that works now.

## 2. Open it

```bash
mkdir -p incidents && cat > incidents/inc-20260827-1430.md <<'EOF2'
# High memory - api-server

State: INVESTIGATING
Source: alertmanager · Severity: warning · Target: app-prod/api-server

## Timeline
- 14:30 alert received
EOF2
```

Keep the **state and the one-line symptom at the top** so an open incident is
visible at a glance.

## 3. Investigate, appending as you go

```bash
kubectl -n app-prod describe pod api-server-xyz
kubectl -n app-prod logs api-server-xyz --tail=100
echo "- 14:41 connection pool holds 4k idle conns; leak confirmed" >> incidents/inc-20260827-1430.md
```

Append in real time. A timeline written afterwards is a reconstruction, and
reconstructions lose the detail that makes the postmortem worth reading.

## States

```
OPEN → INVESTIGATING → MITIGATED → RESOLVED
  └──────→ ESCALATED ──────┘
```

| State | Meaning | What to do |
|---|---|---|
| **OPEN** | Received, not yet looked at | Acknowledge, start investigating |
| **INVESTIGATING** | Active work | Gather evidence, find root cause |
| **ESCALATED** | Needs other expertise | Say who and why in the timeline |
| **MITIGATED** | Impact stopped, cause not fixed | Watch for recurrence |
| **RESOLVED** | Root cause fixed | Write the postmortem |

Move state by appending the transition and its reason, and update the `State:`
line so a resolved incident does not read as open.

| Severity | Impact | Response |
|---|---|---|
| critical | Service down, data at risk | Immediate |
| warning | Degraded performance | Within 30 minutes |
| info | Anomaly detected | Within 4 hours |

## 4. Close it with a lesson, not just a resolution

```bash
echo "- 15:20 RESOLVED: set max_idle_time=30s" >> incidents/inc-20260827-1430.md
lrd memory add "Pools without max_idle_time grow idle conns until the pod OOMs; set it, alert on pool size" \
  --file procedures/incidents
```

The lesson is the part that pays off — it is what a future task is given when
the same symptom appears. An incident record without one teaches nothing the
second time.
