"""Unit tests for sla_analytics and generate_sample.

Run from the project root:  python3 -m unittest discover -s tests -v
(or simply: python3 -m unittest)
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import generate_sample  # noqa: E402
import sla_analytics as sla  # noqa: E402

HEADER = "id,created,resolved,priority,category,assignee,status,first_response,reopened\n"

# T1: P1, response 0.5h (ok), resolution 4h (ok)
# T2: P1, response 2h (breach >1h), resolution 10h (breach >8h), reopened
# T3: P3, response 4h (ok), still open, aged past 72h by as_of (breach)
# T4: P4 cancelled - excluded from SLA evaluation
SAMPLE = HEADER + (
    "T1,2026-01-05T09:00:00,2026-01-05T13:00:00,P1,Network,agent-01,Closed,2026-01-05T09:30:00,false\n"
    "T2,2026-01-05T09:00:00,2026-01-05T19:00:00,Critical,Hardware,agent-01,Resolved,2026-01-05T11:00:00,true\n"
    "T3,2026-01-06T09:00:00,,P3,Software,agent-02,In Progress,2026-01-06T13:00:00,false\n"
    "T4,2026-01-06T09:00:00,,P4,Printer,agent-02,Cancelled,,false\n"
)


def write_csv(text: str) -> Path:
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".csv", delete=False, encoding="utf-8")
    handle.write(text)
    handle.close()
    return Path(handle.name)


class ParsingTests(unittest.TestCase):
    def test_parse_and_priority_alias(self):
        tickets, errors = sla.parse_tickets(write_csv(SAMPLE))
        self.assertEqual(errors, [])
        self.assertEqual(len(tickets), 4)
        self.assertEqual(tickets[1].priority, "P1")  # "Critical" -> P1
        self.assertTrue(tickets[1].reopened)
        self.assertTrue(tickets[2].is_open)
        self.assertTrue(tickets[3].is_cancelled)

    def test_bad_rows_are_skipped_and_reported(self):
        text = HEADER + (
            "OK,2026-01-05T09:00:00,2026-01-05T10:00:00,P2,VPN,agent-01,Closed,2026-01-05T09:30:00,false\n"
            "BAD,not-a-date,,P2,VPN,agent-01,Open,,false\n"
            "EARLY,2026-01-05T09:00:00,2026-01-05T08:00:00,P2,VPN,agent-01,Closed,,false\n"
        )
        tickets, errors = sla.parse_tickets(write_csv(text))
        self.assertEqual([t.id for t in tickets], ["OK"])
        self.assertEqual(len(errors), 2)

    def test_missing_column_raises(self):
        with self.assertRaises(ValueError):
            sla.parse_tickets(write_csv("id,created\nT1,2026-01-05\n"))

    def test_datetime_formats(self):
        self.assertEqual(sla.parse_datetime("2026-01-05 09:30"),
                         datetime(2026, 1, 5, 9, 30))
        self.assertEqual(sla.parse_datetime("2026-01-05T09:30:00Z"),
                         datetime(2026, 1, 5, 9, 30))
        self.assertIsNone(sla.parse_datetime(""))

    def test_reopened_variants(self):
        self.assertTrue(sla.parse_reopened("2"))     # reopen count
        self.assertFalse(sla.parse_reopened("0"))
        self.assertTrue(sla.parse_reopened("yes"))
        self.assertIsNone(sla.parse_reopened(""))
        self.assertIsNone(sla.parse_reopened(None))


class ConfigTests(unittest.TestCase):
    def test_load_targets_with_word_priorities(self):
        path = write_csv(json.dumps(
            {"Critical": {"response_hours": 1, "resolution_hours": 8}}))
        targets = sla.load_targets(path)
        self.assertEqual(targets["P1"]["resolution_hours"], 8.0)

    def test_invalid_config_raises(self):
        path = write_csv(json.dumps({"P1": {"response_hours": 1}}))
        with self.assertRaises(ValueError):
            sla.load_targets(path)

    def test_default_targets(self):
        self.assertEqual(sla.load_targets(None)["P1"]["response_hours"], 1.0)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tickets, _ = sla.parse_tickets(write_csv(SAMPLE))
        self.summary = sla.analyze(
            self.tickets, sla.load_targets(None),
            as_of=datetime(2026, 1, 20, 9, 0))

    def test_breach_detection(self):
        sla_block = self.summary["sla"]
        self.assertEqual(sla_block["response"]["evaluated"], 3)   # T4 cancelled
        self.assertEqual(sla_block["response"]["breached"], 1)    # T2
        self.assertEqual(sla_block["resolution"]["breached"], 2)  # T2 + open T3
        self.assertEqual(sla_block["tickets_breaching_either"], 2)
        self.assertEqual(sla_block["resolution"]["compliance_percent"], 33.33)

    def test_metrics(self):
        metrics = self.summary["metrics_hours"]
        self.assertEqual(metrics["mttr_mean_time_to_resolve"], 7.0)   # (4+10)/2
        self.assertEqual(metrics["mttf_mean_time_to_fix_closed_only"], 7.0)
        self.assertEqual(metrics["first_response_avg"], 2.17)         # (0.5+2+4)/3
        self.assertEqual(metrics["median_resolution"], 7.0)

    def test_reopen_rate(self):
        reopen = self.summary["reopen"]
        self.assertTrue(reopen["field_available"])
        self.assertEqual(reopen["reopened_tickets"], 1)
        self.assertEqual(reopen["reopen_rate_percent"], 25.0)

    def test_reopen_absent_field(self):
        text = ("id,created,resolved,priority,category,assignee,status,first_response\n"
                "T1,2026-01-05T09:00:00,2026-01-05T10:00:00,P2,VPN,agent-01,Closed,2026-01-05T09:30:00\n")
        tickets, _ = sla.parse_tickets(write_csv(text))
        summary = sla.analyze(tickets, sla.load_targets(None))
        self.assertFalse(summary["reopen"]["field_available"])
        self.assertIsNone(summary["reopen"]["reopen_rate_percent"])

    def test_weekly_trends_and_workload(self):
        weeks = self.summary["weekly_trends"]
        self.assertEqual(len(weeks), 1)
        self.assertEqual(weeks[0]["week_start"], "2026-01-05")  # Monday
        self.assertEqual(weeks[0]["total"], 4)
        self.assertEqual(weeks[0]["by_priority"], {"P1": 2, "P3": 1, "P4": 1})
        workload = {r["name"]: r["tickets"]
                    for r in self.summary["assignee_workload"]}
        self.assertEqual(workload, {"agent-01": 2, "agent-02": 2})

    def test_exactly_on_target_is_not_a_breach(self):
        text = HEADER + (
            "T1,2026-01-05T09:00:00,2026-01-05T17:00:00,P1,Network,agent-01,Closed,2026-01-05T10:00:00,false\n")
        tickets, _ = sla.parse_tickets(write_csv(text))
        summary = sla.analyze(tickets, sla.load_targets(None))
        self.assertEqual(summary["sla"]["tickets_breaching_either"], 0)


class ReportTests(unittest.TestCase):
    def test_html_is_standalone_with_svg_and_label(self):
        tickets, _ = sla.parse_tickets(write_csv(SAMPLE))
        summary = sla.analyze(tickets, sla.load_targets(None),
                              dataset_label="Synthetic sample data")
        page = sla.render_html(summary)
        self.assertIn("<svg", page)
        self.assertIn("Synthetic sample data", page)
        self.assertNotIn("http://", page.replace("http://www.w3.org/2000/svg", ""))
        self.assertNotIn("https://", page)
        self.assertNotIn("<script", page)

    def test_html_escapes_category_names(self):
        text = HEADER + (
            "T1,2026-01-05T09:00:00,2026-01-05T10:00:00,P2,<b>VPN</b>,agent-01,Closed,2026-01-05T09:30:00,false\n")
        tickets, _ = sla.parse_tickets(write_csv(text))
        page = sla.render_html(sla.analyze(tickets, sla.load_targets(None)))
        self.assertIn("&lt;b&gt;VPN&lt;/b&gt;", page)
        self.assertNotIn("<b>VPN</b>", page)


class GeneratorTests(unittest.TestCase):
    def test_deterministic_and_sized(self):
        first = generate_sample.generate(200, seed=42)
        second = generate_sample.generate(200, seed=42)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 200)
        self.assertNotEqual(first, generate_sample.generate(200, seed=7))

    def test_generated_rows_parse_cleanly(self):
        rows = generate_sample.generate(200, seed=42)
        text = HEADER + "".join(
            ",".join(row[key] for key in
                     ["id", "created", "resolved", "priority", "category",
                      "assignee", "status", "first_response", "reopened"]) + "\n"
            for row in rows)
        tickets, errors = sla.parse_tickets(write_csv(text))
        self.assertEqual(errors, [])
        self.assertEqual(len(tickets), 200)


if __name__ == "__main__":
    unittest.main()
