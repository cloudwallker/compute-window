import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from verification.acceptance import DEFAULT, ok, running


class HttpContractTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        folder = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        self.base = resources.enter_context(running(folder / "day.sqlite3"))

    def test_release_requires_an_explicit_empty_json_object(self):
        option = ok(self.base, "/api/plans", DEFAULT)["options"][0]
        confirmed = ok(self.base, "/api/reservations", dict(DEFAULT, option_id=option["id"], idempotency_key="format"))
        url = "/api/reservations/" + confirmed["reservation"]["id"] + "/release"
        board = ok(self.base, "/api/board")
        for body, media, status in ((b"", "application/json", 400), (b"{}", "text/plain", 415),
                                    (b"[]", "application/json", 400), (b'{"count":1}', "application/json", 400)):
            with self.subTest(body=body, media=media):
                req = Request(self.base + url, data=body, headers={"Content-Type": media})
                with self.assertRaises(HTTPError) as exc:
                    urlopen(req, timeout=5)
                self.assertEqual(exc.exception.code, status)
                exc.exception.close()
        self.assertEqual(ok(self.base, "/api/board"), board)
        self.assertFalse(ok(self.base, url, {})["replayed"])

    def test_smaller_count_is_feasible_maximal_and_read_only(self):
        before = ok(self.base, "/api/board")
        for desired, cause, expected in [(8, "capacity", 4), (1024, "quota", 4)]:
            original = dict(DEFAULT, earliest="10:00", deadline="12:00", gpus=desired)
            result = ok(self.base, "/api/plans", original)
            self.assertEqual(result["blocked_by"], cause)
            self.assertEqual(result["options"], [])
            suggestion = result["smaller_window"]
            self.assertNotIn("id", suggestion)
            self.assertEqual(suggestion["gpus"], expected)
            plan = ok(self.base, "/api/plans", dict(original, gpus=expected))
            self.assertIsNone(plan["smaller_window"])
            self.assertEqual({k: plan["options"][0][k] for k in suggestion}, suggestion)
            self.assertFalse(ok(self.base, "/api/plans", dict(original, gpus=expected + 1))["options"])
        unavailable = dict(DEFAULT, earliest="08:00", deadline="09:00", duration_slots=2)
        self.assertIsNone(ok(self.base, "/api/plans", unavailable)["smaller_window"])
        self.assertEqual(ok(self.base, "/api/board"), before)

    def test_shorter_window_maximizes_continuous_time_without_reducing_cards(self):
        before = ok(self.base, "/api/board")
        for original, cause, expected in [
            (dict(DEFAULT, gpus=8, earliest="10:00", deadline="12:00"), "capacity", 2),
            (dict(DEFAULT, gpus=8, model="L40S", duration_slots=8, deadline="20:00"), "quota", 6),
            (dict(DEFAULT, gpus=1, earliest="19:30", deadline="20:00"), "capacity", 1),
        ]:
            result = ok(self.base, "/api/plans", original)
            self.assertEqual(result["blocked_by"], cause)
            shorter = result["shorter_window"]
            self.assertNotIn("id", shorter)
            self.assertEqual(shorter["duration_slots"], expected)
            self.assertEqual(shorter["gpus"], original["gpus"])
            plan = ok(self.base, "/api/plans", dict(original, duration_slots=expected))
            self.assertIsNone(plan["shorter_window"])
            for key in ("start", "end", "gpus", "pool_name"):
                self.assertEqual(plan["options"][0][key], shorter[key])
            longer = dict(original, duration_slots=expected + 1)
            self.assertFalse(ok(self.base, "/api/plans", longer)["options"])
        none = dict(DEFAULT, earliest="08:00", deadline="09:00")
        self.assertIsNone(ok(self.base, "/api/plans", none)["shorter_window"])
        self.assertEqual(ok(self.base, "/api/board"), before)

    def test_reservation_lookup_preserves_released_receipts(self):
        option = ok(self.base, "/api/plans", DEFAULT)["options"][0]
        created = ok(self.base, "/api/reservations", dict(DEFAULT, option_id=option["id"], idempotency_key="receipt"))
        path = "/api/reservations/" + created["reservation"]["id"]
        self.assertEqual(ok(self.base, path), created["reservation"])
        released = ok(self.base, path + "/release", {})["reservation"]
        self.assertEqual(ok(self.base, path), released)
        with self.assertRaises(HTTPError) as missing:
            urlopen(self.base + "/api/reservations/unknown", timeout=5)
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()

    def test_suggestion_needs_a_new_plan(self):
        original = dict(DEFAULT, deadline="11:00")
        result = ok(self.base, "/api/plans", original)
        self.assertEqual(result["options"], [])
        self.assertEqual(result["next_window"]["extra_minutes"], 60)
        self.assertNotIn("id", result["next_window"])
        expanded = dict(original, deadline=result["next_window"]["suggested_deadline"])
        self.assertEqual(ok(self.base, "/api/plans", expanded)["options"][0]["start"], "10:00")
