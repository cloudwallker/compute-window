import sqlite3
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from compute_window import CapacityStore, DomainError


MAINT = {"pool_id": "lumen-c", "label": "计算节点风扇检修", "start": "11:00", "end": "13:00", "gpus": 8}
TASK = {"team_id": "vision", "label": "训练评测", "model": "L40S", "gpus": 8, "duration_slots": 4,
        "earliest": "11:00", "deadline": "13:00"}


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "schedule.sqlite"
        self.store = CapacityStore(self.path)

    def schedule_args(self, key, **changes):
        window = {**MAINT, **changes}
        preview = self.store.preview_maintenance(window)
        return {**window, "idempotency_key": key, "preview_id": preview["preview_id"]}

    def claim_args(self, key, **changes):
        task = {**TASK, **changes}
        option = self.store.plan(task)["options"][0]
        return {**task, "idempotency_key": key, "option_id": option["id"]}

    def error(self, status, method, *args):
        with self.assertRaises(DomainError) as exc:
            method(*args)
        self.assertEqual(status, exc.exception.status)

    def race(self, calls):
        barrier = Barrier(len(calls))

        def invoke(call):
            method, arg = call
            barrier.wait(timeout=10)
            try:
                return method(arg)
            except DomainError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=len(calls)) as workers:
            return list(workers.map(invoke, calls))

    def test_preview_counts_all_occupants_at_short_slots_only(self):
        first = self.store.confirm(self.claim_args("one", earliest="11:00", deadline="12:00",
                                                   gpus=2, duration_slots=2))["reservation"]
        second = self.store.confirm(self.claim_args("two", earliest="11:00", deadline="12:00",
                                                    gpus=3, duration_slots=2))["reservation"]
        late = self.store.confirm(self.claim_args("late", earliest="12:00", deadline="13:00",
                                                  gpus=1, duration_slots=2))["reservation"]
        before = self.store.board()
        plan = self.store.preview_maintenance({**MAINT, "gpus": 4})
        self.assertEqual("blocked", plan["status"])
        self.assertEqual([(3, 1), (3, 1), (7, 0), (7, 0)],
                         [(s["free_gpus"], s["shortfall"]) for s in plan["slots"]])
        self.assertEqual(sorted([first["id"], second["id"]]), [c["id"] for c in plan["conflicts"]])
        self.assertNotIn(late["id"], [c["id"] for c in plan["conflicts"]])
        self.assertEqual({"start": "12:00", "end": "14:00"}, plan["alternative"])
        self.assertEqual(before, self.store.board())

    def test_validation_and_unattainable_windows(self):
        for field, value in [("gpus", True), ("gpus", 0), ("start", "08:15"),
                             ("end", "21:00"), ("end", "11:00"), ("label", ""), ("pool_id", 42)]:
            with self.subTest(field=field, value=value):
                self.error(400, self.store.preview_maintenance, {**MAINT, field: value})
        self.error(404, self.store.preview_maintenance, {**MAINT, "pool_id": "missing"})
        draft = {**MAINT, "gpus": 9, "start": "19:00", "end": "20:00"}
        plan = self.store.preview_maintenance(draft)
        self.assertEqual(("blocked", [], None), (plan["status"], plan["conflicts"], plan["alternative"]))
        self.error(409, self.store.schedule_maintenance, {**draft, "preview_id": plan["preview_id"],
                                                         "idempotency_key": "oversize"})

    def test_hash_changes_for_edited_request_and_even_if_target_counts_recover(self):
        draft = self.schedule_args("draft", gpus=4)
        self.error(409, self.store.schedule_maintenance, {**draft, "label": "未经预览的修改"})
        half = self.store.confirm(self.claim_args("user", gpus=2))["reservation"]
        self.error(409, self.store.schedule_maintenance, draft)
        self.store.release(half["id"])
        self.error(409, self.store.schedule_maintenance, draft)
        latest = self.schedule_args("draft", gpus=4)
        self.assertNotEqual(draft["preview_id"], latest["preview_id"])
        self.assertFalse(self.store.schedule_maintenance(latest)["replayed"])

    def test_unrelated_pools_and_adjacent_intervals_preserve_fingerprint(self):
        draft = self.schedule_args("target", gpus=4)
        self.store.confirm(self.claim_args("other-pool", model="A100", gpus=4))
        self.store.confirm(self.claim_args("adjacent", earliest="13:00", deadline="13:30", gpus=1, duration_slots=1))
        self.assertEqual(draft["preview_id"], self.store.preview_maintenance(draft)["preview_id"])
        self.assertFalse(self.store.schedule_maintenance(draft)["replayed"])
        blocked = {**MAINT, "pool_id": "atlas-a", "start": "12:30", "end": "13:30", "gpus": 8}
        prior = self.store.preview_maintenance(blocked)
        self.assertEqual({"start": "14:00", "end": "15:00"}, prior["alternative"])
        self.store.schedule_maintenance(self.schedule_args("external", pool_id="atlas-a", start="14:00", end="15:00"))
        changed = self.store.preview_maintenance(blocked)
        self.assertNotEqual(prior["alternative"], changed["alternative"])
        self.assertEqual(prior["preview_id"], changed["preview_id"])

    def test_partial_maintenance_separate_namespaces_and_restart(self):
        before = self.store.board()
        submitted = self.schedule_args("shared", gpus=3)
        maintenance = self.store.schedule_maintenance(submitted)["maintenance"]
        changed = self.store.board()
        self.assertEqual(before["teams"], changed["teams"])
        self.assertEqual(before["reservations"], changed["reservations"])
        self.assertEqual([maintenance], changed["maintenance_windows"])
        pool = next(p for p in changed["pools"] if p["id"] == "lumen-c")
        interval = next(b for b in pool["bookings"] if b["id"] == maintenance["id"])
        self.assertEqual(("maintenance", 3, None, False),
                         (interval["kind"], interval["gpus"], interval["team_id"], interval["cancellable"]))
        self.error(409, self.store.release, maintenance["id"])
        self.assertTrue(self.store.schedule_maintenance(submitted)["replayed"])
        self.error(409, self.store.schedule_maintenance, {**submitted, "preview_id": "different"})
        booked = self.store.confirm(self.claim_args("shared", gpus=5))["reservation"]
        self.error(409, self.store.finish_maintenance, booked["id"])
        self.error(409, self.store.finish_maintenance, "sample-a2")
        self.error(404, self.store.finish_maintenance, "unknown-id")
        queued = self.store.join_waitlist({**TASK, "idempotency_key": "shared"})["entry"]
        reopened = CapacityStore(self.path)
        self.assertEqual([maintenance], reopened.board()["maintenance_windows"])
        ended = reopened.finish_maintenance(maintenance["id"])
        self.assertEqual("finished", ended["maintenance"]["status"])
        self.assertEqual([], ended["promotions"])
        self.assertEqual([queued["id"]], [e["id"] for e in reopened.release(booked["id"])["promotions"]])
        self.assertEqual(ended["maintenance"], reopened.schedule_maintenance(submitted)["maintenance"])
        self.assertEqual([ended["maintenance"]], reopened.board()["maintenance_windows"])

    def test_fixed_maintenance_cannot_make_structurally_blocked_job_eligible(self):
        plan = self.store.plan({**TASK, "model": "A100", "earliest": "13:30", "deadline": "14:00",
                                "duration_slots": 1, "gpus": 2})
        self.assertEqual(("blocked", False), (plan["status"], plan["waitlist_eligible"]))

    def test_two_maintenance_windows_can_be_finished_independently(self):
        a = self.store.schedule_maintenance(self.schedule_args("a", gpus=3))["maintenance"]
        b = self.store.schedule_maintenance(self.schedule_args("b", gpus=3))["maintenance"]
        self.assertTrue(self.store.plan(TASK)["waitlist_eligible"])
        queue = self.store.join_waitlist({**TASK, "idempotency_key": "queue"})["entry"]
        self.assertEqual([], self.store.finish_maintenance(a["id"])["promotions"])
        award, = self.store.finish_maintenance(b["id"])["promotions"]
        self.assertEqual((queue["id"], b["id"]), (award["id"], award["trigger_reservation_id"]))
        self.store.release(award["reservation_id"])
        reopened = CapacityStore(self.path)
        self.assertEqual([award], reopened.finish_maintenance(b["id"])["promotions"])
        self.assertEqual([], reopened.finish_maintenance(a["id"])["promotions"])

    def test_racing_maintenance_and_direct_booking_do_not_overbook(self):
        preview, direct = self.schedule_args("maint"), self.claim_args("direct")
        replies = self.race([(self.store.schedule_maintenance, preview), (self.store.confirm, direct)])
        self.assertEqual(1, replies.count(409))
        board = self.store.board()
        self.assertEqual(1, len(board["maintenance_windows"]) + sum(r["cancellable"] for r in board["reservations"]))

    def test_concurrent_replays_and_finish_handoff(self):
        direct = self.claim_args("direct")
        preview = self.schedule_args("maint")
        receipts = self.race([(self.store.schedule_maintenance, preview)] * 8)
        self.assertEqual(1, sum(not r["replayed"] for r in receipts))
        mid = receipts[0]["maintenance"]["id"]
        queue = self.store.join_waitlist({**TASK, "idempotency_key": "waiting"})["entry"]
        replies = self.race([(self.store.finish_maintenance, mid)] * 8 + [(self.store.confirm, direct)])
        self.assertEqual(409, replies[-1])
        finishes = replies[:-1]
        self.assertEqual(1, sum(not r["replayed"] for r in finishes))
        self.assertEqual([queue["id"]], [e["id"] for e in finishes[0]["promotions"]])
        self.assertTrue(all(r["promotions"] == finishes[0]["promotions"] for r in finishes))

    def test_failure_during_promotion_rolls_back_finish(self):
        mid = self.store.schedule_maintenance(self.schedule_args("maint"))["maintenance"]["id"]
        queued = self.store.join_waitlist({**TASK, "idempotency_key": "wait"})["entry"]
        before = self.store.board()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER stop_award BEFORE UPDATE OF status ON waitlist
                          WHEN NEW.status='allocated' BEGIN SELECT RAISE(ABORT,'write failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.finish_maintenance(mid)
        self.assertEqual(before, self.store.board())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER stop_award")
        self.assertEqual(queued["id"], self.store.finish_maintenance(mid)["promotions"][0]["id"])

    def test_failed_maintenance_receipt_rolls_back_capacity_booking(self):
        before = self.store.board()
        draft = self.schedule_args("retry")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER stop_receipt BEFORE INSERT ON maintenance_window
                          BEGIN SELECT RAISE(ABORT,'write failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.schedule_maintenance(draft)
        self.assertEqual(before, self.store.board())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER stop_receipt")
        self.assertFalse(self.store.schedule_maintenance(draft)["replayed"])

    def test_additive_upgrade_with_active_and_waiting_work(self):
        held = self.store.confirm(self.claim_args("legacy-direct"))["reservation"]["id"]
        queue = self.store.join_waitlist({**TASK, "idempotency_key": "legacy-queue"})["entry"]
        before = self.store.board()
        # All previous tables retain their original schema. Remove only the new empty receipt table.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE maintenance_window")
        reopened = self.race([(CapacityStore, self.path)] * 4)
        self.assertTrue(all(s.board() == before for s in reopened))
        self.assertEqual(queue["id"], reopened[0].release(held)["promotions"][0]["id"])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())


if __name__ == "__main__":
    unittest.main()
