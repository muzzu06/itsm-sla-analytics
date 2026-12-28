#!/usr/bin/env python3
"""ITSM SLA analytics for ticket CSV exports.

Standard-library only. Reads a ticket CSV, applies configurable SLA targets
by priority, and produces a JSON summary plus a standalone HTML report with
inline SVG charts (no external assets, no JavaScript).

Expected CSV columns (header names are case-insensitive):

    id, created, resolved, priority, category, assignee, status,
    first_response[, reopened]

``resolved`` and ``first_response`` may be empty. ``reopened`` is optional;
when present it may be true/false, yes/no, 1/0, or a reopen count.
Timestamps may be ISO 8601 (``2026-01-05T09:30:00``, with ``Z`` or an
offset), ``2026-01-05 09:30``, or a bare date.

Example:
    python3 sla_analytics.py data/sample_tickets.csv \
        --config config/sla_targets.json \
        --html reports/sample_report.html \
        --json reports/sample_summary.json \
        --dataset-label "Synthetic sample data (deterministic, seed 42)"
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any, Iterable, Optional

DEFAULT_TARGETS: dict[str, dict[str, float]] = {
    "P1": {"response_hours": 1.0, "resolution_hours": 8.0},
    "P2": {"response_hours": 4.0, "resolution_hours": 24.0},
    "P3": {"response_hours": 8.0, "resolution_hours": 72.0},
    "P4": {"response_hours": 24.0, "resolution_hours": 120.0},
}

PRIORITY_ALIASES = {
    "p1": "P1", "1": "P1", "critical": "P1", "urgent": "P1",
    "p2": "P2", "2": "P2", "high": "P2",
    "p3": "P3", "3": "P3", "medium": "P3", "normal": "P3",
    "p4": "P4", "4": "P4", "low": "P4",
}

CLOSED_STATUSES = {"resolved", "closed", "completed", "done"}
CANCELLED_STATUSES = {"cancelled", "canceled", "withdrawn"}

REQUIRED_COLUMNS = {
    "id", "created", "resolved", "priority", "category",
    "assignee", "status", "first_response",
}


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def parse_datetime(value: str) -> Optional[datetime]:
    """Parse an ISO-ish timestamp; return None for empty input."""
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    for candidate in (text, text.replace(" ", "T", 1)):
        try:
            parsed = datetime.fromisoformat(candidate)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"unrecognised timestamp: {value!r}")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def normalize_priority(value: str) -> str:
    key = (value or "").strip().lower()
    return PRIORITY_ALIASES.get(key, (value or "Unknown").strip().upper() or "Unknown")


def parse_reopened(value: Optional[str]) -> Optional[bool]:
    """True/False if the cell carries reopen information, else None."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"true", "yes", "y", "reopened"}:
        return True
    if text in {"false", "no", "n"}:
        return False
    try:
        return int(float(text)) > 0
    except ValueError:
        return None


@dataclass
class Ticket:
    id: str
    created: datetime
    resolved: Optional[datetime]
    priority: str
    category: str
    assignee: str
    status: str
    first_response: Optional[datetime]
    reopened: Optional[bool] = None

    @property
    def is_cancelled(self) -> bool:
        return self.status.strip().lower() in CANCELLED_STATUSES

    @property
    def is_open(self) -> bool:
        return not self.is_cancelled and self.resolved is None and \
            self.status.strip().lower() not in CLOSED_STATUSES

    @property
    def response_hours(self) -> Optional[float]:
        if self.first_response is None:
            return None
        return (self.first_response - self.created).total_seconds() / 3600

    @property
    def resolution_hours(self) -> Optional[float]:
        if self.resolved is None:
            return None
        return (self.resolved - self.created).total_seconds() / 3600


def parse_tickets(path: str | Path) -> tuple[list[Ticket], list[str]]:
    """Parse a ticket CSV. Bad rows are skipped and reported, not fatal."""
    tickets: list[Ticket] = []
    errors: list[str] = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("CSV has no header row")
        headers = {name.strip().lower(): name for name in reader.fieldnames if name}
        missing = REQUIRED_COLUMNS - headers.keys()
        if missing:
            raise ValueError(
                "CSV is missing required column(s): " + ", ".join(sorted(missing))
            )

        def cell(row: dict, name: str) -> str:
            return (row.get(headers[name]) or "").strip()

        for line_no, row in enumerate(reader, start=2):
            try:
                created = parse_datetime(cell(row, "created"))
                if created is None:
                    raise ValueError("empty 'created'")
                ticket = Ticket(
                    id=cell(row, "id") or f"row-{line_no}",
                    created=created,
                    resolved=parse_datetime(cell(row, "resolved")),
                    priority=normalize_priority(cell(row, "priority")),
                    category=cell(row, "category") or "Uncategorised",
                    assignee=cell(row, "assignee") or "Unassigned",
                    status=cell(row, "status") or "Unknown",
                    first_response=parse_datetime(cell(row, "first_response")),
                    reopened=parse_reopened(
                        row.get(headers["reopened"]) if "reopened" in headers else None
                    ),
                )
                if ticket.resolved is not None and ticket.resolved < ticket.created:
                    raise ValueError("resolved before created")
                if ticket.first_response is not None and ticket.first_response < ticket.created:
                    raise ValueError("first_response before created")
            except ValueError as exc:
                errors.append(f"line {line_no}: {exc}")
                continue
            tickets.append(ticket)
    return tickets, errors


def load_targets(path: Optional[str | Path]) -> dict[str, dict[str, float]]:
    """Load SLA targets JSON, falling back to built-in defaults.

    Format: {"P1": {"response_hours": 1, "resolution_hours": 8}, ...}
    Priority keys may also be words such as "Critical" or "High".
    """
    if path is None:
        return {key: dict(value) for key, value in DEFAULT_TARGETS.items()}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise ValueError("SLA config must be a non-empty JSON object keyed by priority")
    targets: dict[str, dict[str, float]] = {}
    for priority, spec in raw.items():
        if not isinstance(spec, dict):
            raise ValueError(f"SLA config for {priority!r} must be an object")
        try:
            targets[normalize_priority(str(priority))] = {
                "response_hours": float(spec["response_hours"]),
                "resolution_hours": float(spec["resolution_hours"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"SLA config for {priority!r} needs numeric "
                "'response_hours' and 'resolution_hours'"
            ) from exc
    return targets


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


def _mean(values: list[float]) -> Optional[float]:
    return mean(values) if values else None


def _percentile(values: list[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * (pct / 100)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _pct(part: int, whole: int) -> Optional[float]:
    return round(100 * part / whole, 2) if whole else None


@dataclass
class SlaResult:
    response_evaluated: int = 0
    response_breached: int = 0
    resolution_evaluated: int = 0
    resolution_breached: int = 0
    breached_ticket_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "response": {
                "evaluated": self.response_evaluated,
                "breached": self.response_breached,
                "compliance_percent": _pct(
                    self.response_evaluated - self.response_breached,
                    self.response_evaluated),
            },
            "resolution": {
                "evaluated": self.resolution_evaluated,
                "breached": self.resolution_breached,
                "compliance_percent": _pct(
                    self.resolution_evaluated - self.resolution_breached,
                    self.resolution_evaluated),
            },
            "tickets_breaching_either": len(self.breached_ticket_ids),
            "breached_ticket_ids": self.breached_ticket_ids,
        }


def evaluate_sla(
    tickets: Iterable[Ticket],
    targets: dict[str, dict[str, float]],
    as_of: datetime,
) -> SlaResult:
    """Breach = elapsed time strictly greater than the priority target.

    Open tickets are aged against ``as_of``: a still-open ticket already
    past its resolution target (or with no first response past its response
    target) counts as breached. Cancelled tickets and priorities with no
    configured target are not evaluated.
    """
    result = SlaResult()
    for ticket in tickets:
        target = targets.get(ticket.priority)
        if ticket.is_cancelled or target is None:
            continue
        age_hours = (as_of - ticket.created).total_seconds() / 3600
        breached = False

        result.response_evaluated += 1
        response = ticket.response_hours
        if (response is not None and response > target["response_hours"]) or (
            response is None and age_hours > target["response_hours"]
        ):
            result.response_breached += 1
            breached = True

        result.resolution_evaluated += 1
        resolution = ticket.resolution_hours
        if (resolution is not None and resolution > target["resolution_hours"]) or (
            resolution is None and age_hours > target["resolution_hours"]
        ):
            result.resolution_breached += 1
            breached = True

        if breached:
            result.breached_ticket_ids.append(ticket.id)
    return result


def analyze(
    tickets: list[Ticket],
    targets: dict[str, dict[str, float]],
    as_of: Optional[datetime] = None,
    errors: Optional[list[str]] = None,
    dataset_label: str = "",
) -> dict[str, Any]:
    if not tickets:
        raise ValueError("no valid tickets to analyse")
    if as_of is None:
        stamps = [t.created for t in tickets]
        stamps += [t.resolved for t in tickets if t.resolved]
        stamps += [t.first_response for t in tickets if t.first_response]
        as_of = max(stamps)

    overall_sla = evaluate_sla(tickets, targets, as_of)
    breached_ids = set(overall_sla.breached_ticket_ids)

    resolution_times = [t.resolution_hours for t in tickets
                        if t.resolution_hours is not None and not t.is_cancelled]
    fix_times = [t.resolution_hours for t in tickets
                 if t.resolution_hours is not None
                 and t.status.strip().lower() in CLOSED_STATUSES]
    response_times = [t.response_hours for t in tickets
                      if t.response_hours is not None and not t.is_cancelled]

    def group_stats(key) -> list[dict[str, Any]]:
        groups: dict[str, list[Ticket]] = defaultdict(list)
        for ticket in tickets:
            groups[key(ticket)].append(ticket)
        rows = []
        for name in sorted(groups, key=lambda n: (-len(groups[n]), n)):
            members = groups[name]
            res = [t.resolution_hours for t in members if t.resolution_hours is not None]
            rows.append({
                "name": name,
                "tickets": len(members),
                "share_percent": _pct(len(members), len(tickets)),
                "open": sum(1 for t in members if t.is_open),
                "resolved": sum(1 for t in members if t.resolved is not None),
                "breached": sum(1 for t in members if t.id in breached_ids),
                "avg_resolution_hours": _round(_mean(res)),
            })
        return rows

    by_priority = []
    for priority in sorted({t.priority for t in tickets}):
        members = [t for t in tickets if t.priority == priority]
        sla = evaluate_sla(members, targets, as_of).as_dict()
        by_priority.append({
            "priority": priority,
            "tickets": len(members),
            "open": sum(1 for t in members if t.is_open),
            "targets": targets.get(priority),
            "response_compliance_percent": sla["response"]["compliance_percent"],
            "resolution_compliance_percent": sla["resolution"]["compliance_percent"],
            "response_breaches": sla["response"]["breached"],
            "resolution_breaches": sla["resolution"]["breached"],
            "avg_first_response_hours": _round(_mean(
                [t.response_hours for t in members if t.response_hours is not None])),
            "avg_resolution_hours": _round(_mean(
                [t.resolution_hours for t in members if t.resolution_hours is not None])),
        })

    # Weekly trends, weeks starting Monday, keyed by created date.
    weeks: dict[str, dict[str, Any]] = {}
    for ticket in tickets:
        monday = ticket.created.date() - timedelta(days=ticket.created.weekday())
        bucket = weeks.setdefault(monday.isoformat(), {
            "week_start": monday.isoformat(), "total": 0,
            "by_category": Counter(), "by_priority": Counter(),
        })
        bucket["total"] += 1
        bucket["by_category"][ticket.category] += 1
        bucket["by_priority"][ticket.priority] += 1
    weekly_trends = [
        {
            "week_start": week["week_start"],
            "total": week["total"],
            "by_category": dict(sorted(week["by_category"].items())),
            "by_priority": dict(sorted(week["by_priority"].items())),
        }
        for _, week in sorted(weeks.items())
    ]

    reopen_known = [t for t in tickets if t.reopened is not None]
    reopened = sum(1 for t in reopen_known if t.reopened)

    return {
        "dataset_label": dataset_label,
        "generated_from": {
            "tickets": len(tickets),
            "period_start": min(t.created for t in tickets).isoformat(),
            "period_end": max(t.created for t in tickets).isoformat(),
            "as_of": as_of.isoformat(),
        },
        "sla_targets": targets,
        "overview": {
            "total_tickets": len(tickets),
            "open": sum(1 for t in tickets if t.is_open),
            "resolved_or_closed": sum(
                1 for t in tickets
                if t.resolved is not None or t.status.strip().lower() in CLOSED_STATUSES),
            "cancelled": sum(1 for t in tickets if t.is_cancelled),
            "status_counts": dict(sorted(Counter(t.status for t in tickets).items())),
        },
        "sla": overall_sla.as_dict(),
        "metrics_hours": {
            # MTTR: mean created -> resolved over tickets with a resolved time.
            "mttr_mean_time_to_resolve": _round(_mean(resolution_times)),
            # MTTF here = mean time to fix, over tickets whose status is
            # resolved/closed. It is NOT reliability "mean time to failure",
            # which cannot be derived from a ticket export alone.
            "mttf_mean_time_to_fix_closed_only": _round(_mean(fix_times)),
            "median_resolution": _round(median(resolution_times) if resolution_times else None),
            "p90_resolution": _round(_percentile(resolution_times, 90)),
            "first_response_avg": _round(_mean(response_times)),
            "first_response_median": _round(median(response_times) if response_times else None),
            "first_response_p90": _round(_percentile(response_times, 90)),
        },
        "by_priority": by_priority,
        "by_category": group_stats(lambda t: t.category),
        "assignee_workload": group_stats(lambda t: t.assignee),
        "weekly_trends": weekly_trends,
        "reopen": {
            "field_available": bool(reopen_known),
            "tickets_with_reopen_data": len(reopen_known),
            "reopened_tickets": reopened if reopen_known else None,
            "reopen_rate_percent": _pct(reopened, len(reopen_known)) if reopen_known else None,
        },
        "data_quality": {
            "rows_skipped": len(errors or []),
            "errors": errors or [],
            "missing_first_response": sum(1 for t in tickets if t.first_response is None),
            "missing_resolved": sum(1 for t in tickets if t.resolved is None),
            "priorities_without_sla_target": sorted(
                {t.priority for t in tickets} - set(targets)),
        },
    }


# --------------------------------------------------------------------------
# Inline SVG charts + standalone HTML report
# --------------------------------------------------------------------------

def svg_bar_chart(title: str, labels: list[str], values: list[float],
                  unit: str = "", max_value: Optional[float] = None) -> str:
    """Horizontal bar chart as inline SVG. Values are labelled on the bars."""
    width, row_h, label_w, pad = 720, 30, 190, 16
    height = pad * 2 + 28 + max(len(labels), 1) * row_h
    peak = max_value if max_value is not None else (max(values) if values else 1)
    peak = peak or 1
    bar_max = width - label_w - 90
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="{html.escape(title)}" xmlns="http://www.w3.org/2000/svg">',
        f'<text x="{pad}" y="{pad + 14}" font-size="16" font-weight="bold" '
        f'fill="#1f2937">{html.escape(title)}</text>',
    ]
    for i, (label, value) in enumerate(zip(labels, values)):
        y = pad + 28 + i * row_h
        bar_w = max(2.0, bar_max * value / peak)
        shown = f"{value:g}{unit}"
        parts.append(
            f'<text x="{label_w - 8}" y="{y + 16}" font-size="13" text-anchor="end" '
            f'fill="#374151">{html.escape(str(label))}</text>'
            f'<rect x="{label_w}" y="{y + 3}" width="{bar_w:.1f}" height="18" '
            f'rx="3" fill="#2563eb"/>'
            f'<text x="{label_w + bar_w + 8:.1f}" y="{y + 17}" font-size="13" '
            f'fill="#111827">{html.escape(shown)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def svg_weekly_chart(title: str, weeks: list[dict[str, Any]]) -> str:
    """Vertical bar chart of tickets created per week."""
    width, height, pad = 720, 280, 44
    peak = max((w["total"] for w in weeks), default=1) or 1
    plot_h = height - pad - 40
    slot = (width - pad * 2) / max(len(weeks), 1)
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="{html.escape(title)}" xmlns="http://www.w3.org/2000/svg">',
        f'<text x="{pad}" y="24" font-size="16" font-weight="bold" '
        f'fill="#1f2937">{html.escape(title)}</text>',
    ]
    for i, week in enumerate(weeks):
        bar_h = plot_h * week["total"] / peak
        x = pad + i * slot + 3
        y = 40 + (plot_h - bar_h)
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(slot - 6, 4):.1f}" '
            f'height="{bar_h:.1f}" rx="3" fill="#0e7490"/>'
            f'<text x="{x + slot / 2 - 3:.1f}" y="{y - 5:.1f}" font-size="12" '
            f'text-anchor="middle" fill="#111827">{week["total"]}</text>'
            f'<text x="{x + slot / 2 - 3:.1f}" y="{height - 18}" font-size="11" '
            f'text-anchor="middle" fill="#374151">{html.escape(week["week_start"][5:])}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _fmt(value: Any, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value}{suffix}"


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def render_html(summary: dict[str, Any]) -> str:
    """Render the summary as one self-contained HTML file (inline CSS/SVG)."""
    overview, sla, metrics = summary["overview"], summary["sla"], summary["metrics_hours"]
    label = summary.get("dataset_label") or ""
    banner = f'<p class="banner">{html.escape(label)}</p>' if label else ""

    priority_chart = svg_bar_chart(
        "Tickets by priority",
        [row["priority"] for row in summary["by_priority"]],
        [row["tickets"] for row in summary["by_priority"]])
    compliance_chart = svg_bar_chart(
        "Resolution SLA compliance by priority (%)",
        [row["priority"] for row in summary["by_priority"]],
        [row["resolution_compliance_percent"] or 0 for row in summary["by_priority"]],
        unit="%", max_value=100)
    category_chart = svg_bar_chart(
        "Tickets by category",
        [row["name"] for row in summary["by_category"]],
        [row["tickets"] for row in summary["by_category"]])
    workload_chart = svg_bar_chart(
        "Assignee workload (tickets)",
        [row["name"] for row in summary["assignee_workload"]],
        [row["tickets"] for row in summary["assignee_workload"]])
    weekly_chart = svg_weekly_chart(
        "Tickets created per week (week starting)", summary["weekly_trends"])

    priority_rows = [[
        row["priority"], row["tickets"], row["open"],
        _fmt(row["targets"]["response_hours"], "h") if row["targets"] else "n/a",
        _fmt(row["targets"]["resolution_hours"], "h") if row["targets"] else "n/a",
        _fmt(row["response_compliance_percent"], "%"),
        _fmt(row["resolution_compliance_percent"], "%"),
        _fmt(row["avg_first_response_hours"], "h"),
        _fmt(row["avg_resolution_hours"], "h"),
    ] for row in summary["by_priority"]]

    group_rows = lambda rows: [[  # noqa: E731 - small local formatter
        r["name"], r["tickets"], _fmt(r["share_percent"], "%"), r["open"],
        r["resolved"], r["breached"], _fmt(r["avg_resolution_hours"], "h"),
    ] for r in rows]

    reopen = summary["reopen"]
    reopen_line = (
        f"{reopen['reopened_tickets']} of {reopen['tickets_with_reopen_data']} "
        f"tickets reopened ({_fmt(reopen['reopen_rate_percent'], '%')})."
        if reopen["field_available"]
        else "No reopen field in this export, so reopen rate is not available."
    )

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ITSM SLA Analytics Report</title>
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:2rem auto;
max-width:880px;padding:0 1rem;color:#111827;line-height:1.5}}
h1{{font-size:1.6rem}} h2{{margin-top:2rem;font-size:1.2rem}}
.banner{{background:#fef3c7;border:1px solid #f59e0b;border-radius:8px;padding:.6rem 1rem}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.8rem}}
.card{{background:#f3f4f6;border-radius:10px;padding:1rem}}
.card b{{display:block;font-size:1.5rem}}
table{{border-collapse:collapse;width:100%;margin:.6rem 0}}
th,td{{border:1px solid #d1d5db;padding:.4rem .6rem;text-align:left;font-size:.92rem}}
th{{background:#eef2ff}} svg{{background:#fff;border:1px solid #e5e7eb;
border-radius:10px;margin:.6rem 0}} footer{{color:#6b7280;font-size:.85rem;margin-top:2rem}}
</style></head><body>
<h1>ITSM SLA Analytics Report</h1>
{banner}
<p>{overview['total_tickets']} tickets created
{html.escape(summary['generated_from']['period_start'][:10])} to
{html.escape(summary['generated_from']['period_end'][:10])};
open tickets aged as of {html.escape(summary['generated_from']['as_of'][:16])}.</p>

<div class="cards">
<div class="card"><b>{overview['total_tickets']}</b>Total tickets</div>
<div class="card"><b>{overview['open']}</b>Still open</div>
<div class="card"><b>{_fmt(sla['response']['compliance_percent'], '%')}</b>Response SLA compliance</div>
<div class="card"><b>{_fmt(sla['resolution']['compliance_percent'], '%')}</b>Resolution SLA compliance</div>
<div class="card"><b>{_fmt(metrics['mttr_mean_time_to_resolve'], 'h')}</b>MTTR (mean time to resolve)</div>
<div class="card"><b>{_fmt(metrics['first_response_avg'], 'h')}</b>Average first response</div>
</div>

<h2>SLA breaches</h2>
<p>Response breaches: {sla['response']['breached']} of {sla['response']['evaluated']}
evaluated. Resolution breaches: {sla['resolution']['breached']} of
{sla['resolution']['evaluated']} evaluated.
{sla['tickets_breaching_either']} tickets breached at least one target.</p>
{compliance_chart}
{_table(["Priority", "Tickets", "Open", "Response target", "Resolution target",
         "Response compliance", "Resolution compliance", "Avg first response",
         "Avg resolution"], priority_rows)}

<h2>Volume</h2>
{priority_chart}
{category_chart}
{weekly_chart}

<h2>Categories</h2>
{_table(["Category", "Tickets", "Share", "Open", "Resolved", "Breached",
         "Avg resolution"], group_rows(summary["by_category"]))}

<h2>Assignee workload</h2>
{workload_chart}
{_table(["Assignee", "Tickets", "Share", "Open", "Resolved", "Breached",
         "Avg resolution"], group_rows(summary["assignee_workload"]))}

<h2>Resolution &amp; response times (hours)</h2>
{_table(["Metric", "Hours"], [
    ["MTTR - mean time to resolve", _fmt(metrics["mttr_mean_time_to_resolve"])],
    ["MTTF - mean time to fix (resolved/closed status only)",
     _fmt(metrics["mttf_mean_time_to_fix_closed_only"])],
    ["Median resolution", _fmt(metrics["median_resolution"])],
    ["p90 resolution", _fmt(metrics["p90_resolution"])],
    ["First response average", _fmt(metrics["first_response_avg"])],
    ["First response median", _fmt(metrics["first_response_median"])],
    ["First response p90", _fmt(metrics["first_response_p90"])],
])}
<p><strong>Reopen rate:</strong> {html.escape(reopen_line)}</p>
<p><strong>Data quality:</strong> {summary['data_quality']['rows_skipped']} row(s)
skipped, {summary['data_quality']['missing_first_response']} ticket(s) missing a
first response, {summary['data_quality']['missing_resolved']} missing a resolved time.</p>

<footer>Generated by sla_analytics.py (Python standard library only).
SLA clocks are wall-clock hours; business-hours calendars are not applied.
See the project README for metric definitions and limitations.</footer>
</body></html>
"""


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyse a ticket CSV against configurable SLA targets.")
    parser.add_argument("csv", help="ticket CSV export to analyse")
    parser.add_argument("--config", help="SLA targets JSON (default: built-in targets)")
    parser.add_argument("--html", help="write standalone HTML report to this path")
    parser.add_argument("--json", help="write JSON summary to this path")
    parser.add_argument("--as-of", help="age open tickets against this ISO timestamp "
                                        "(default: latest timestamp in the CSV)")
    parser.add_argument("--dataset-label", default="",
                        help='banner shown in outputs, e.g. "Synthetic sample data"')
    args = parser.parse_args(argv)

    try:
        targets = load_targets(args.config)
        tickets, errors = parse_tickets(args.csv)
        as_of = parse_datetime(args.as_of) if args.as_of else None
        summary = analyze(tickets, targets, as_of=as_of, errors=errors,
                          dataset_label=args.dataset_label)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for warning in errors:
        print(f"warning: skipped {warning}", file=sys.stderr)

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote JSON summary: {args.json}")
    if args.html:
        Path(args.html).parent.mkdir(parents=True, exist_ok=True)
        Path(args.html).write_text(render_html(summary), encoding="utf-8")
        print(f"Wrote HTML report: {args.html}")
    if not args.json and not args.html:
        print(json.dumps(summary, indent=2))

    sla = summary["sla"]
    print(f"Tickets: {summary['overview']['total_tickets']} "
          f"(open {summary['overview']['open']}) | "
          f"response compliance {_fmt(sla['response']['compliance_percent'], '%')} | "
          f"resolution compliance {_fmt(sla['resolution']['compliance_percent'], '%')} | "
          f"MTTR {_fmt(summary['metrics_hours']['mttr_mean_time_to_resolve'], 'h')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
