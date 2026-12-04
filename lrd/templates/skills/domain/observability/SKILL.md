---
name: observability
description: |
  Query and interact with Prometheus, AlertManager, and Grafana APIs. Use when working with metrics, alerts, monitoring dashboards, or observability systems. Use when user mentions prometheus, alertmanager, grafana, metrics, PromQL, or monitoring.
license: MIT
compatibility: Requires network access to Prometheus, Alertmanager or Grafana, and httpx (not an LRD dependency — pip install httpx)
metadata:
  version: "1.0"
  author: lrd
  lrd-triggers: prometheus, alertmanager, grafana, metrics, promql, monitoring, alert, query metrics, check alerts
---

# Observability

Query Prometheus, AlertManager, and Grafana APIs for metrics and alerts.

## Quick Reference

| System | Default Port | Health Check |
|--------|--------------|--------------|
| Prometheus | 9090 | `/-/healthy` |
| AlertManager | 9093 | `/-/healthy` |
| Grafana | 3000 | `/api/health` |

## Prometheus API

Base URL: `http://prometheus:9090/api/v1`

### Instant Query

```python
import httpx

r = httpx.get("http://prometheus:9090/api/v1/query", params={"query": "up"})
result = r.json()
if result["status"] == "success":
    for series in result["data"]["result"]:
        print(f"{series['metric']}: {series['value'][1]}")
```

### Range Query

```python
import httpx
from datetime import datetime, timedelta

end = datetime.utcnow()
start = end - timedelta(hours=1)

r = httpx.get(
    "http://prometheus:9090/api/v1/query_range",
    params={
        "query": "rate(http_requests_total[5m])",
        "start": start.isoformat() + "Z",
        "end": end.isoformat() + "Z",
        "step": "60"
    }
)
print(r.json())
```

### Common PromQL Queries

| What | Query |
|------|-------|
| CPU usage | `100 - (avg(irate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)` |
| Memory usage | `(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100` |
| Pod memory | `container_memory_usage_bytes{pod=~"api-.*"}` |
| Request rate | `rate(http_requests_total[5m])` |
| Error rate | `rate(http_requests_total{status=~"5.."}[5m])` |
| Latency p99 | `histogram_quantile(0.99, rate(http_request_duration_seconds_bucket[5m]))` |

## AlertManager API

Base URL: `http://alertmanager:9093/api/v2`

### List Active Alerts

```python
import httpx

r = httpx.get("http://alertmanager:9093/api/v2/alerts", params={"active": "true"})
alerts = r.json()

for alert in alerts:
    print(f"Alert: {alert['labels']['alertname']}")
    print(f"  Severity: {alert['labels'].get('severity', 'unknown')}")
    print(f"  Started: {alert['startsAt']}")
```

### Filter Alerts

```python
import httpx

# By alertname
r = httpx.get(
    "http://alertmanager:9093/api/v2/alerts",
    params={"filter": "alertname=HighMemoryUsage"}
)

# By severity
r = httpx.get(
    "http://alertmanager:9093/api/v2/alerts",
    params={"filter": "severity=critical"}
)
```

### Create Silence

```python
import httpx
from datetime import datetime, timedelta

silence = {
    "matchers": [
        {"name": "alertname", "value": "HighMemoryUsage", "isRegex": False}
    ],
    "startsAt": datetime.utcnow().isoformat() + "Z",
    "endsAt": (datetime.utcnow() + timedelta(hours=2)).isoformat() + "Z",
    "createdBy": "lrd-agent",
    "comment": "Silenced during maintenance"
}

r = httpx.post(
    "http://alertmanager:9093/api/v2/silences",
    json=silence,
)
print(f"Silence ID: {r.json().get('silenceID')}")
```

## Grafana API

Base URL: `http://grafana:3000/api`

Requires API key: `Authorization: Bearer <api_key>`

### List Dashboards

```python
import httpx

GRAFANA_URL = "http://grafana:3000"
API_KEY = "your-api-key"

r = httpx.get(
    f"{GRAFANA_URL}/api/search",
    headers={"Authorization": f"Bearer {API_KEY}"},
    params={"type": "dash-db"}
)
for dash in r.json():
    print(f"{dash['uid']}: {dash['title']}")
```

## Investigation Workflow

### 1. Get Alert Details

```python
import httpx

alert_name = "HighMemoryUsage"
r = httpx.get(
    "http://alertmanager:9093/api/v2/alerts",
    params={"filter": f"alertname={alert_name}"}
)

for alert in r.json():
    print(f"Alert: {alert['labels']['alertname']}")
    print(f"Instance: {alert['labels'].get('instance', 'unknown')}")
    print(f"Started: {alert['startsAt']}")
    if alert.get('annotations'):
        print(f"Summary: {alert['annotations'].get('summary', '')}")
```

### 2. Query Related Metrics

```python
import httpx

instance = "api-server:8080"
query = f'container_memory_usage_bytes{{instance="{instance}"}}'

r = httpx.get(
    "http://prometheus:9090/api/v1/query",
    params={"query": query}
)

result = r.json()
if result["status"] == "success":
    for series in result["data"]["result"]:
        value = float(series["value"][1])
        print(f"{series['metric'].get('pod', 'unknown')}: {value / 1024 / 1024:.1f} MB")
```

## PromQL Cheat Sheet

### Operators

| Operator | Example |
|----------|---------|
| `=` | `job="prometheus"` |
| `!=` | `job!="prometheus"` |
| `=~` | `job=~"prom.*"` (regex) |
| `!~` | `job!~"prom.*"` |

### Aggregations

| Function | Example |
|----------|---------|
| `sum()` | `sum(rate(http_requests_total[5m]))` |
| `avg()` | `avg(node_cpu_seconds_total)` |
| `max()` | `max(container_memory_usage_bytes) by (pod)` |
| `topk()` | `topk(5, rate(http_requests_total[5m]))` |

### Functions

| Function | Use |
|----------|-----|
| `rate()` | Per-second rate over time range |
| `irate()` | Instant rate (last two samples) |
| `increase()` | Total increase over time range |
| `histogram_quantile()` | Calculate percentiles |
| `absent()` | Returns 1 if no series match |

### Time Ranges

| Syntax | Meaning |
|--------|---------|
| `[5m]` | Last 5 minutes |
| `[1h]` | Last 1 hour |
| `[1d]` | Last 1 day |
| `offset 1h` | 1 hour ago |

## Best Practices

1. **Always check target health first** - `up == 0` means scraping is failing
2. **Use rate() for counters** - Counters only increase
3. **Add timeouts** - API calls can hang if Prometheus is overloaded
4. **Use labels wisely** - Filter early to reduce data transfer
