import unittest
from datetime import datetime

from daily_clock import plan


def at(value):
    return datetime.fromisoformat(value + "+00:00")


def run(when, conclusion="success", status="completed"):
    return {"created_at": when + "Z", "status": status, "conclusion": conclusion}


class DailyClockTest(unittest.TestCase):
    def test_late_scheduler_recovers_the_due_collection(self):
        self.assertEqual(plan(at("2026-12-04T11:32"), [run("2026-12-03T03:53")]), (True, 15))

    def test_no_repeat_after_manual_or_automatic_publication(self):
        self.assertEqual(plan(at("2026-12-04T23:30"), [run("2026-12-04T23:17")]), (False, 1380))
        self.assertEqual(plan(at("2026-12-04T12:40"), [run("2026-12-04T11:32")]), (False, 60))

    def test_uses_the_korean_morning_boundary(self):
        history = [run("2026-12-03T23:20")]
        self.assertEqual(plan(at("2026-12-04T23:16"), history), (False, 15))
        self.assertEqual(plan(at("2026-12-04T23:17"), history), (True, 15))

    def test_active_and_recently_failed_jobs_do_not_spawn_retries(self):
        self.assertEqual(plan(at("2026-12-04T23:45"), [run("2026-12-04T23:17", None, "in_progress")]), (False, 15))
        failed = [run("2026-12-04T23:20", "failure")]
        self.assertEqual(plan(at("2026-12-04T23:45"), failed), (False, 15))
        self.assertEqual(plan(at("2026-12-05T00:21"), failed), (True, 15))
