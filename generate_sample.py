#!/usr/bin/env python3
"""Generate the synthetic sample ticket dataset.

Deterministic: the same seed always produces byte-identical output, so the
sample findings quoted in the README can be reproduced exactly.

This data is invented for demonstration. It is not, and does not resemble,
any employer's ticket data: assignees are agent-01..agent-05 and every
timestamp, category and duration comes from the seeded random generator
below.

Usage:
    python3 generate_sample.py                 # writes data/sample_tickets.csv
    python3 generate_sample.py --count 500 --seed 7 --out /tmp/tickets.csv
"""

from __future__ import annotations

import argparse
import csv
import random
from datetime import datetime, timedelta
from pathlib import Path

# (category, relative weight, typical resolution hours before priority scaling)
CATEGORIES = [
    ("Hardware", 16, 30),
    ("Software", 18, 20),
    ("Network", 12, 18),
    ("Microsoft 365", 16, 14),
    ("Account & Access", 14, 8),
    ("Printer", 8, 16),
    ("VPN", 8, 12),
    ("Email", 8, 10),
]

# (priority, weight, response scale hours, resolution scale hours)
PRIORITIES = [
    ("P1", 6, 0.35, 4),
    ("P2", 24, 1.5, 12),
    ("P3", 45, 3.0, 32),
    ("P4", 25, 8.0, 55),
]

ASSIGNEES = ["agent-01", "agent-02", "agent-03", "agent-04", "agent-05"]
ASSIGNEE_WEIGHTS = [26, 24, 20, 17, 13]  # deliberately uneven workload

START = datetime(2026, 1, 5, 8, 0)  # a Monday
SPAN_DAYS = 84  # 12 weeks


def generate(count: int = 200, seed: int = 42) -> list[dict[str, str]]:
    rng = random.Random(seed)
    rows: list[dict[str, str]] = []
    for index in range(1, count + 1):
        created = START + timedelta(
            days=rng.randrange(SPAN_DAYS),
            minutes=rng.randrange(0, 10 * 60),  # 08:00-18:00 arrivals
        )
        # Weekends get fewer tickets: nudge Sat/Sun arrivals to Monday.
        if created.weekday() >= 5 and rng.random() < 0.8:
            created += timedelta(days=7 - created.weekday())

        category, _, category_hours = rng.choices(
            CATEGORIES, weights=[c[1] for c in CATEGORIES])[0]
        priority, _, response_scale, resolution_scale = rng.choices(
            PRIORITIES, weights=[p[1] for p in PRIORITIES])[0]
        assignee = rng.choices(ASSIGNEES, weights=ASSIGNEE_WEIGHTS)[0]

        # Log-normal-ish durations give the long right tail real queues have,
        # so a minority of tickets breach while the median stays healthy.
        response_hours = max(0.05, rng.lognormvariate(0, 0.9) * response_scale)
        # Priority sets the pace; category nudges it (Hardware slowest).
        base = resolution_scale * (0.75 + category_hours / 80)
        resolution_hours = max(response_hours + 0.1,
                               rng.lognormvariate(0, 0.65) * base)

        first_response = created + timedelta(hours=response_hours)
        resolved = created + timedelta(hours=resolution_hours)

        # ~8% still open (no resolved time), biased to recent tickets.
        age_days = (START + timedelta(days=SPAN_DAYS) - created).days
        still_open = rng.random() < (0.35 if age_days < 7 else 0.04)
        if still_open:
            status = rng.choice(["Open", "In Progress", "Pending"])
            resolved_text = ""
            reopened = "false"
        else:
            status = rng.choice(["Resolved", "Resolved", "Closed"])
            resolved_text = resolved.strftime("%Y-%m-%dT%H:%M:%S")
            reopened = "true" if rng.random() < 0.07 else "false"

        rows.append({
            "id": f"TKT-{index:04d}",
            "created": created.strftime("%Y-%m-%dT%H:%M:%S"),
            "resolved": resolved_text,
            "priority": priority,
            "category": category,
            "assignee": assignee,
            "status": status,
            "first_response": first_response.strftime("%Y-%m-%dT%H:%M:%S"),
            "reopened": reopened,
        })
    rows.sort(key=lambda r: (r["created"], r["id"]))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default="data/sample_tickets.csv")
    args = parser.parse_args()

    rows = generate(args.count, args.seed)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} synthetic tickets (seed {args.seed}) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
