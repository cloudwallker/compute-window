import sqlite3
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from compute_window import CapacityStore, DomainError


REQUEST = {"team_id": "vision", "label": "离线评估", "model": "L40S", "gpus": 8,
           "duration_slots": 4, "earliest": "11:00", "deadline": "13:00"}


class WaitlistTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "schedule.sqlite"
        self.store = CapacityStore(self.path)

    def confirm_args(self, key, **changes):
        request = {**REQUEST, **changes}
        chosen = self.store.plan(request)["options"][0]
        return {**request, "option_id": chosen["id"], "idempotency_key": key}

    def reserve(self, key, **changes):
        return self.store.confirm(self.confirm_args(key, **changes))["reservation"]["id"]

    def join(self, key, **changes):
        return self.store.join_waitlist({**REQUEST, "idempotency_key": key, **changes})["entry"]

    def error(self, status, method, *args):
        with self.assertRaises(DomainError) as exc:
            method(*args)
        self.assertEqual(status, exc.exception.status)

    def race(self, calls):
        barrier = Barrier(len(calls))

        def perform(call):
            method, args = call
            barrier.wait(timeout=10)
            try:
                return method(args)
            except DomainError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=len(calls)) as threads:
            return list(threads.map(perform, calls))

    def test_admission_preserves_original_constraints(self):
        self.assertFalse(self.store.plan(REQUEST)["waitlist_eligible"])
        self.error(409, self.join, "now")
        held = self.reserve("hold")
        self.assertTrue(self.store.plan(REQUEST)["waitlist_eligible"])
        impossible = [
            {"gpus": 9},  # Neither current nor baseline pool has nine L40S cards.
            {"model": "A100", "earliest": "13:30", "deadline": "14:00", "duration_slots": 1},
            {"duration_slots": 5},  # Window is shorter than the requested job.
            {"gpus": 8, "duration_slots": 8, "earliest": "08:00", "deadline": "20:00"},
        ]
        for conditions in impossible:
            with self.subTest(conditions=conditions):
                self.assertFalse(self.store.plan({**REQUEST, **conditions})["waitlist_eligible"])
                self.error(409, self.store.join_waitlist, {**REQUEST, **conditions, "idempotency_key": "impossible"})
        self.error(404, self.store.join_waitlist, {**REQUEST, "team_id": "unknown", "idempotency_key": "unknown"})
        self.assertEqual([], self.store.board()["waitlist"])
        self.assertEqual([], self.store.release(held)["promotions"])

    def test_release_fills_in_fifo_order_skipping_jobs_that_do_not_fit(self):
        held = self.reserve("hold", team_id="platform")
        first = self.join("first", gpus=4, label="先入列")
        large = self.join("large", label="八卡")
        last = self.join("last", gpus=4, label="并行四卡")
        self.assertEqual([first, large, last], self.store.board()["waitlist"])
        receipt = self.store.release(held)
        first_award, last_award = receipt["promotions"]
        self.assertEqual([first["id"], last["id"]], [r["id"] for r in receipt["promotions"]])
        for awarded in receipt["promotions"]:
            self.assertEqual(("allocated", held), (awarded["status"], awarded["trigger_reservation_id"]))
            self.assertEqual({"pool_id": "lumen-c", "pool_name": "Lumen C", "start": "11:00",
                              "end": "13:00"}, awarded["allocation"])
        self.assertEqual([], self.store.release(first_award["reservation_id"])["promotions"])
        next_release = self.store.release(last_award["reservation_id"])["promotions"]
        self.assertEqual([large["id"]], [r["id"] for r in next_release])
        self.assertEqual(last_award["reservation_id"], next_release[0]["trigger_reservation_id"])
        self.assertEqual(receipt["promotions"], self.store.release(held)["promotions"])
        self.assertEqual(first_award, self.join("first", gpus=4, label="先入列"))
        self.error(409, self.store.cancel_waitlist, large["id"])

    def test_quota_can_trigger_an_award_in_another_pool(self):
        held = self.reserve("a100-training", model="A100")
        plan = self.store.plan(REQUEST)
        self.assertEqual(("quota", True), (plan["blocked_by"], plan["waitlist_eligible"]))
        queued = self.join("needs-team-quota")
        award, = self.store.release(held)["promotions"]
        self.assertEqual(queued["id"], award["id"])
        self.assertEqual("lumen-c", award["allocation"]["pool_id"])
        vision = next(t for t in self.store.board()["teams"] if t["id"] == "vision")
        self.assertEqual(24, vision["used_gpu_hours"])

    def test_key_namespaces_and_allocated_reservation_recovery(self):
        key = "shared-key"
        held = self.reserve(key, team_id="platform")
        wait = self.join(key)
        self.assertEqual(wait, self.join(key, model="l40s", label="  离线评估  "))
        self.error(409, self.store.join_waitlist, {**REQUEST, "gpus": 4, "idempotency_key": key})
        awarded, = self.store.release(held)["promotions"]
        restarted = CapacityStore(self.path)
        self.assertEqual([awarded], restarted.release(held)["promotions"])
        self.assertTrue(next(r for r in restarted.board()["reservations"] if r["id"] == awarded["reservation_id"])["cancellable"])
        self.assertTrue(restarted.plan(REQUEST)["waitlist_eligible"])
        restarted.release(awarded["reservation_id"])
        self.assertEqual(awarded, restarted.join_waitlist({**REQUEST, "idempotency_key": key})["entry"])
        # Even an exact match to the awarded reservation ID is available as a new direct request key.
        self.assertFalse(restarted.confirm(self.confirm_args(awarded["reservation_id"]))["replayed"])

    def test_duplicate_join_cancel_and_release_retries(self):
        held = self.reserve("hold", team_id="platform")
        payload = {**REQUEST, "idempotency_key": "queue"}
        joins = self.race([(self.store.join_waitlist, payload)] * 8)
        self.assertEqual(1, sum(not result["replayed"] for result in joins))
        entry_id = joins[0]["entry"]["id"]
        self.assertTrue(all(r["entry"]["id"] == entry_id for r in joins))
        cancels = self.race([(self.store.cancel_waitlist, entry_id)] * 6)
        self.assertEqual(1, sum(not result["replayed"] for result in cancels))
        self.assertEqual("cancelled", self.store.join_waitlist(payload)["entry"]["status"])
        second = self.join("replacement")
        releases = self.race([(self.store.release, held)] * 8)
        self.assertEqual(1, sum(not result["replayed"] for result in releases))
        self.assertTrue(all(r["promotions"] == releases[0]["promotions"] for r in releases))
        self.assertEqual([second["id"]], [r["id"] for r in releases[0]["promotions"]])
        self.error(404, self.store.cancel_waitlist, "missing-entry")

    def test_release_and_direct_confirmation_cannot_steal_a_queued_window(self):
        direct = self.confirm_args("competing-direct")
        held = self.reserve("hold", team_id="platform")
        queued = self.join("queued")
        release, competitor = self.race([(self.store.release, held), (self.store.confirm, direct)])
        self.assertEqual(409, competitor)
        self.assertEqual([queued["id"]], [r["id"] for r in release["promotions"]])

    def test_failed_second_award_rolls_back_release_and_first_award(self):
        held = self.reserve("hold", team_id="platform")
        first = self.join("first", gpus=4, label="第一组")
        second = self.join("second", gpus=4, label="第二组")
        before = self.store.board()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER stop_second BEFORE INSERT ON booking
                          WHEN NEW.label='第二组' BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.release(held)
        self.assertEqual(before, self.store.board())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER stop_second")
        self.assertEqual([first["id"], second["id"]],
                         [r["id"] for r in self.store.release(held)["promotions"]])

    def test_cancellation_and_release_commit_one_consistent_outcome(self):
        held = self.reserve("hold", team_id="platform")
        queued = self.join("queue")
        release, cancelled = self.race([(self.store.release, held), (self.store.cancel_waitlist, queued["id"])])
        final, = self.store.board()["waitlist"]
        if cancelled == 409:
            self.assertEqual("allocated", final["status"])
            self.assertEqual([final], release["promotions"])
        else:
            self.assertEqual("cancelled", final["status"])
            self.assertIsNone(final["reservation_id"])
            self.assertEqual([], release["promotions"])

    def test_release_and_new_join_do_not_leave_stranded_waiting_entry(self):
        held = self.reserve("hold", team_id="platform")
        payload = {**REQUEST, "idempotency_key": "join-during-release"}
        release, join = self.race([(self.store.release, held), (self.store.join_waitlist, payload)])
        if join == 409:
            self.assertEqual([], self.store.board()["waitlist"])
            self.assertEqual([], release["promotions"])
        else:
            self.assertEqual([join["entry"]["id"]], [r["id"] for r in release["promotions"]])
            self.assertEqual("allocated", self.store.board()["waitlist"][0]["status"])

    def test_schema_upgrade_preserves_user_receipts_and_data(self):
        request = self.confirm_args("legacy")
        receipt = self.store.confirm(request)["reservation"]
        before = self.store.board()
        # Removing only the additive table recreates the complete first-release schema.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE waitlist")
            schema_before = db.execute("SELECT sql FROM sqlite_master WHERE name='booking'").fetchone()
        stores = self.race([(CapacityStore, self.path)] * 4)
        for reopened in stores:
            self.assertEqual(before, reopened.board())
            self.assertEqual(receipt, reopened.confirm(request)["reservation"])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(schema_before, db.execute("SELECT sql FROM sqlite_master WHERE name='booking'").fetchone())
            self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())
        entry = self.join("after-upgrade")
        self.assertEqual(entry["id"], stores[0].release(receipt["id"])["promotions"][0]["id"])


if __name__ == "__main__":
    unittest.main()
