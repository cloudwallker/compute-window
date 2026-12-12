import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from compute_window import CapacityStore, DomainError


REQUEST = {"team_id": "vision", "label": "视觉训练", "model": "A100", "gpus": 4,
           "duration_slots": 4, "earliest": "09:00", "deadline": "17:00"}


class CapacityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "schedules.sqlite"
        self.store = CapacityStore(self.path)

    def choice(self, key, **criteria):
        request = {**REQUEST, **criteria}
        first = self.store.plan(request)["options"][0]
        return {**request, "option_id": first["id"], "idempotency_key": key}

    def test_bottleneck_marks_first_tight_slot_within_each_pool(self):
        from scheduler import Request, ranked_windows

        request = Request.parse({**REQUEST, "earliest": "10:00", "deadline": "12:00"})
        pools = [{"id": name, "model": "A100", "name": name, "capacity": 8} for name in ("A", "B")]
        bookings = [{"pool_id": "A", "start_slot": 5, "end_slot": 7, "gpus": 4},
                    {"pool_id": "B", "start_slot": 0, "end_slot": 3, "gpus": 3}]
        rows, count = ranked_windows(request, pools, bookings)
        self.assertEqual(count, 2)
        self.assertEqual([(row["pool_id"], row["remaining_gpus"], row["bottleneck_start"])
                          for row in rows], [("A", 0, "10:30"), ("B", 4, "10:00")])

    def test_quota_balance_tracks_reservation_and_release(self):
        def remaining():
            return next(t["remaining_gpu_hours"] for t in self.store.board()["teams"] if t["id"] == "vision")
        initial = remaining()
        self.store.confirm(self.choice("balance"))
        self.assertEqual(initial - 8, remaining())
        reservation = next(b for b in self.store.board()["reservations"] if b["label"] == REQUEST["label"] and b["cancellable"])
        self.store.release(reservation["id"])
        self.assertEqual(initial, remaining())

    def rejected(self, status, method, *args):
        with self.assertRaises(DomainError) as error:
            method(*args)
        self.assertEqual(status, error.exception.status)

    def race(self, requests, method):
        barrier = Barrier(len(requests))

        def caller(request):
            barrier.wait(timeout=10)
            try:
                return method(request)
            except DomainError as error:
                return error.status

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(caller, requests))

    def test_seed_is_idempotent_and_matches_daily_inventory(self):
        baseline = self.store.board()
        self.assertEqual([8, 4, 8], [pool["capacity"] for pool in baseline["pools"]])
        vision = next(team for team in baseline["teams"] if team["id"] == "vision")
        self.assertEqual((32, 8), (vision["quota_gpu_hours"], vision["used_gpu_hours"]))
        self.assertTrue(all(not row["cancellable"] for row in baseline["reservations"]))
        self.assertEqual(baseline, CapacityStore(self.path).board())

    def test_read_only_plan_is_ranked_and_explains_decisions(self):
        before = self.store.board()
        plan = self.store.plan(REQUEST)
        self.assertEqual("ready", plan["status"])
        self.assertIsNone(plan["blocked_by"])
        self.assertEqual(["quota_check", "availability_scan", "rank_options"], [t["tool"] for t in plan["trace"]])
        self.assertEqual([("10:00", "12:00"), ("10:30", "12:30"), ("11:00", "13:00")],
                         [(w["start"], w["end"]) for w in plan["options"]])
        self.assertEqual(["atlas-b"] * 3, [w["pool_id"] for w in plan["options"]])
        self.assertEqual([0, 0, 0], [w["remaining_gpus"] for w in plan["options"]])
        self.assertEqual(self.store.plan(REQUEST), plan)
        self.assertEqual(before, self.store.board())

    def test_infeasible_due_to_maintenance_short_window_and_quota(self):
        for criteria, cause in [({"earliest": "13:30", "deadline": "14:00", "duration_slots": 1}, "capacity"),
                                ({"earliest": "12:00", "deadline": "12:30"}, "capacity"),
                                ({"gpus": 8, "duration_slots": 8}, "quota")]:
            with self.subTest(criteria=criteria):
                plan = self.store.plan({**REQUEST, **criteria})
                self.assertEqual(("blocked", []), (plan["status"], plan["options"]))
                self.assertEqual(cause, plan["blocked_by"])
                self.assertTrue(plan["reason"])

    def test_validation(self):
        for field, value in [("team_id", []), ("label", "\x00"), ("label", " "),
                             ("model", "V100"), ("gpus", True), ("gpus", 2.5),
                             ("earliest", "00:60"), ("earliest", "12:15"), ("earliest", "7:00"),
                             ("deadline", "20:30"), ("deadline", "08:30"), ("duration_slots", 0)]:
            with self.subTest(field=field, value=value):
                self.rejected(400, self.store.plan, {**REQUEST, field: value})
        self.rejected(400, self.store.plan, [])
        self.rejected(404, self.store.plan, {**REQUEST, "team_id": "unlisted"})

    def test_retries_bind_normalized_fields_and_option(self):
        request = self.choice("run-01")
        first = self.store.confirm(request)
        self.assertFalse(first["replayed"])
        again = self.store.confirm({**request, "label": "  视觉训练  ", "model": "a100"})
        self.assertEqual(first["reservation"], again["reservation"])
        self.assertTrue(again["replayed"])
        self.rejected(409, self.store.confirm, {**request, "label": "新请求"})
        self.rejected(409, self.store.confirm, {**request, "option_id": "another"})
        self.rejected(409, self.store.confirm, {**request, "idempotency_key": "run-02", "label": "新请求"})

    def test_separate_requests_competing_for_same_pool_do_not_overbook(self):
        request = self.choice("unused")
        calls = [{**request, "idempotency_key": f"competing-{i}"} for i in range(8)]
        outcomes = self.race(calls, self.store.confirm)
        self.assertEqual(7, outcomes.count(409))
        self.assertEqual(1, sum(row["cancellable"] for row in self.store.board()["reservations"]))

    def test_separate_pool_requests_check_same_quota_under_writer_lock(self):
        # The team has 24 GPU-hours left; two separate pools can each supply a 16 GPU-hour job.
        criteria = dict(gpus=8, earliest="11:00", deadline="13:00")
        requests = [self.choice(model, model=model, **criteria) for model in ["A100", "L40S"]]
        outcomes = self.race(requests, self.store.confirm)
        self.assertEqual(1, outcomes.count(409))
        teams = {team["id"]: team for team in self.store.board()["teams"]}
        self.assertEqual(24, teams["vision"]["used_gpu_hours"])

    def test_concurrent_exact_retries_and_release_after_restart(self):
        before = self.store.board()
        request = self.choice("repeat")
        confirmed = self.race([request] * 6, self.store.confirm)
        self.assertEqual(1, sum(not row["replayed"] for row in confirmed))
        ids = {row["reservation"]["id"] for row in confirmed}
        self.assertEqual(1, len(ids))
        restarted = CapacityStore(self.path)
        self.assertEqual(confirmed[0]["reservation"], restarted.confirm(request)["reservation"])
        released = self.race([ids.pop()] * 6, restarted.release)
        self.assertEqual(1, sum(not row["replayed"] for row in released))
        self.assertTrue(all(r["reservation"]["status"] == "released" for r in released))
        self.assertTrue(all(not r["reservation"]["cancellable"] for r in released))
        reopened = CapacityStore(self.path)
        retry = reopened.confirm(request)
        self.assertTrue(retry["replayed"])
        self.assertEqual(released[0]["reservation"], retry["reservation"])
        self.assertEqual(before, reopened.board())

    def test_an_unchanged_choice_may_fall_outside_top_three(self):
        held = self.store.confirm(self.choice("hold"))["reservation"]
        request = {**REQUEST, "label": "另一项训练"}
        after_hold = self.store.plan(request)["options"]
        option = next(r for r in after_hold if r["pool_id"] == "atlas-a")
        self.store.release(held["id"])
        self.assertNotIn(option, self.store.plan(request)["options"])
        result = self.store.confirm({**request, "option_id": option["id"], "idempotency_key": "new"})
        self.assertEqual(option["pool_id"], result["reservation"]["pool_id"])

    def test_half_hour_quota_and_boundary_at_close(self):
        request = self.choice("last-slot", gpus=1, duration_slots=1, earliest="19:30", deadline="20:00")
        result = self.store.confirm(request)["reservation"]
        self.assertEqual(("19:30", "20:00"), (result["start"], result["end"]))
        vision = next(t for t in self.store.board()["teams"] if t["id"] == "vision")
        self.assertEqual(8.5, vision["used_gpu_hours"])

    def test_sample_records_and_unknown_ids_cannot_be_released(self):
        before = self.store.board()
        self.rejected(409, self.store.release, "sample-a2")
        self.rejected(409, self.store.release, "sample-c1")
        self.rejected(404, self.store.release, "missing")
        self.assertEqual(before, self.store.board())


if __name__ == "__main__":
    unittest.main()
