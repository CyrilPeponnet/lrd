"""Formatting shared by more than one command group."""

from __future__ import annotations

from typing import Any


def _money(cost: float) -> str:
    """Dollars at two decimals, extended only as far as the value needs.

    Executor-reported spend spans orders of magnitude — $0.0049 for a haiku
    run, $12.40 for a long sonnet one — and fixed two decimals would print
    the cheap end as $0.00.
    """
    if 0 < cost < 0.0001:
        return "<$0.0001"
    whole, _, frac = f"{cost:.4f}".rstrip("0").partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


def _cost_cell(row: dict[str, Any]) -> str:
    """Cost, flagged when it covers only some of the runs (or none)."""
    if not row.get("priced"):
        return "[dim]n/a[/dim]"
    text = _money(row["cost"])
    if row["priced"] < row["runs"]:
        text += f" [dim]({row['priced']}/{row['runs']})[/dim]"
    return text


def _sum_usage(usages: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine several runs; cost only when every one of them priced itself."""
    total: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "tool_calls"):
        values = [u[key] for u in usages if u.get(key) is not None]
        if values:
            total[key] = sum(int(v) for v in values)
    costs = [u["cost_usd"] for u in usages if u.get("cost_usd") is not None]
    if costs and len(costs) == len(usages):
        total["cost_usd"] = sum(float(c) for c in costs)
    return total


def _compact_usage(usage: dict[str, Any]) -> str:
    """Usage in one narrow cell: tokens always, cost only when reported."""
    if not usage:
        return "[dim]—[/dim]"

    def tokens(value: Any) -> str:
        try:
            n = int(value)
        except (TypeError, ValueError):
            return "?"
        return f"{n / 1000:.1f}k" if n >= 1000 else str(n)

    parts = [f"{tokens(usage.get('input_tokens'))}↓ {tokens(usage.get('output_tokens'))}↑"]
    cost = usage.get("cost_usd")
    # Executors report cost; a local model reports none or zero. Say which.
    if cost is None:
        parts.append("[dim]cost n/a[/dim]")
    elif float(cost) > 0:
        parts.append(_money(float(cost)))
    else:
        parts.append("[dim]$0[/dim]")
    return " · ".join(parts)


def _format_usage(usage: dict[str, Any]) -> str:
    """One-line human summary of a normalized usage dict."""
    parts = []
    tokens_in = usage.get("input_tokens") or 0
    tokens_out = usage.get("output_tokens") or 0
    if tokens_in or tokens_out:
        parts.append(f"tokens in {tokens_in:,} · out {tokens_out:,}")
    cache = (usage.get("cache_read_tokens") or 0) + (usage.get("cache_write_tokens") or 0)
    if cache:
        parts.append(f"cache {cache:,}")
    if usage.get("cost_usd") is not None:
        parts.append(_money(float(usage["cost_usd"])))
    if usage.get("tool_calls") is not None:
        parts.append(f"{usage['tool_calls']} tool calls")
    if usage.get("turns"):
        parts.append(f"{usage['turns']} turns")
    if usage.get("duration_ms"):
        parts.append(f"{float(usage['duration_ms']) / 1000:.0f}s")
    return " · ".join(parts) or "n/a"


def _split_list(value: str | None) -> list[str]:
    """Comma-separated option to list, tolerant of spaces and empties."""
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _plural(count: int, noun: str) -> str:
    """'1 node' / '2 nodes' — footers read as prose, not as log lines."""
    return f"{count} {noun}{'' if count == 1 else 's'}"
