"""Verify the GPU waitlist through HTTP, including admission, atomic handoffs and restart."""
import argparse
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path

from acceptance import DEFAULT, http, ok, reference, running

A100 = dict(DEFAULT, earliest="10:00", deadline="12:00")
L40S = dict(DEFAULT, model="L40S", earliest="09:00", deadline="11:00")


def claim_request(base, task, key):
    option = ok(base, "/api/plans", task)["options"][0]
    return dict(task, option_id=option["id"], idempotency_key=key)


def reserve(base, task, key):
    return ok(base, "/api/reservations", claim_request(base, task, key))["reservation"]


def release_path(booking):
    return "/api/reservations/" + booking["id"] + "/release"


def race(base, calls):
    barrier = threading.Barrier(len(calls))
    def send(call):
        barrier.wait(timeout=20)
        return http(base, *call)
    with ThreadPoolExecutor(max_workers=len(calls)) as workers:
        return list(workers.map(send, calls))


def usage(board, team):
    return next(t["used_gpu_hours"] for t in board["teams"] if t["id"] == team)


def check_admission(base, fixed):
    occupied = ok(base, "/api/board")
    count = ready = capacity_only = quota_only = both = permanent = 0
    restore_cards = dict(occupied, pools=fixed["pools"])
    restore_quota = dict(occupied, teams=fixed["teams"])
    periods = [("08:00", "10:00"), ("10:00", "12:00"), ("09:00", "17:00"), ("16:00", "20:00")]
    for team, model, gpus, slots, (first, last) in product(
        ("vision", "nlp", "platform"), ("A100", "L40S"), (1, 2, 4, 8, 12), (1, 2, 3, 4, 8), periods
    ):
        task = dict(DEFAULT, team_id=team, model=model, gpus=gpus, duration_slots=slots,
                    earliest=first, deadline=last)
        available, _ = reference(occupied, task)
        after_all_releases, _ = reference(fixed, task)
        expected = not available and bool(after_all_releases)
        plan = ok(base, "/api/plans", task)
        assert plan["waitlist_eligible"] is bool(expected) and (plan["status"] == "ready") == bool(available)
        count += 1
        if available:
            ready += 1
        elif expected:
            if reference(restore_cards, task)[0]:
                capacity_only += 1
            elif reference(restore_quota, task)[0]:
                quota_only += 1
            else:
                both += 1
        else:
            permanent += 1
    assert ok(base, "/api/board") == occupied
    return {"requests_checked": count, "ready": ready, "eligible_with_capacity_alone_restored": capacity_only,
            "eligible_with_quota_alone_restored": quota_only, "eligible_only_if_both_restored": both,
            "infeasible_even_after_all_user_releases": permanent}


def queue_case(database):
    with running(database) as base:
        fixed = ok(base, "/api/board")
        rival = claim_request(base, dict(L40S, label="并发直接预约"), "direct-contender")
        holders = [reserve(base, dict(task, team_id="platform", label=label), key)
                   for task, label, key in [(A100, "视觉基线复跑", "hold-a"), (L40S, "索引构建", "hold-l")]]
        admission = check_admission(base, fixed)
        before_join = ok(base, "/api/board")
        jobs = [dict(task, label=label, idempotency_key=key) for task, label, key in
                [(A100, "稠密模型复测", "first"), (L40S, "检索质量回归", "second"),
                 (L40S, "特征消融实验", "third"), (L40S, "取消的试验", "fourth")]]
        first = ok(base, "/api/waitlist", jobs[0])["entry"]
        joined = race(base, [("/api/waitlist", jobs[1])] * 8)
        assert sorted(s for s, _ in joined) == [200] * 7 + [201]
        assert len({reply["entry"]["id"] for _, reply in joined}) == 1
        second = joined[0][1]["entry"]
        third, fourth = [ok(base, "/api/waitlist", job)["entry"] for job in jobs[2:]]
        cancel = "/api/waitlist/" + fourth["id"] + "/cancel"
        assert not ok(base, cancel, {})["replayed"] and ok(base, cancel, {})["replayed"]
        assert http(base, "/api/waitlist", dict(jobs[0], label="另一组任务"))[0] == 409
        assert http(base, "/api/waitlist", dict(jobs[0], idempotency_key="impossible", gpus=12))[0] == 409
        enqueued = ok(base, "/api/board")
        assert enqueued["teams"] == before_join["teams"] and enqueued["pools"] == before_join["pools"]
        assert [w["id"] for w in enqueued["waitlist"]] == [first["id"], second["id"], third["id"], fourth["id"]]
    with running(database) as base:
        assert ok(base, "/api/board") == enqueued
        calls = [(release_path(holders[1]), {})] * 12 + [("/api/reservations", dict(rival, idempotency_key=f"compete-{i}")) for i in range(8)]
        replies = race(base, calls)
        receipts = [r for s, r in replies[:12] if s == 200]
        assert len(receipts) == 12 and sum(not r["replayed"] for r in receipts) == 1
        assert all([e["id"] for e in r["promotions"]] == [second["id"]] for r in receipts)
        assert [s for s, _ in replies[12:]] == [409] * 8
        first_handoff = receipts[0]["promotions"]
        mid = ok(base, "/api/board")
        assert [w["status"] for w in mid["waitlist"]] == ["waiting", "allocated", "waiting", "cancelled"]
        assert usage(mid, "vision") - usage(fixed, "vision") == 8
        allocated = first_handoff[0]
        actual = next(r for r in mid["reservations"] if r["id"] == allocated["reservation_id"])
        assert (actual["pool_id"], actual["gpus"], actual["start"], actual["end"]) == ("lumen-c", 4, "09:00", "11:00")
        assert allocated["trigger_reservation_id"] == holders[1]["id"]
        assert http(base, "/api/waitlist/" + second["id"] + "/cancel", {})[0] == 409
        assert [e["id"] for e in ok(base, release_path(holders[0]), {})["promotions"]] == [first["id"]]
        assert [e["id"] for e in ok(base, release_path(actual), {})["promotions"]] == [third["id"]]
        final = ok(base, "/api/board")
        assert [w["status"] for w in final["waitlist"]] == ["allocated"] * 3 + ["cancelled"]
        assert all(w["reservation_id"] is None for w in final["waitlist"] if w["status"] == "cancelled")
        assert usage(final, "vision") - usage(fixed, "vision") == 16
    with running(database) as base:
        assert ok(base, release_path(holders[1]), {})["promotions"] == first_handoff
        assert ok(base, "/api/waitlist", jobs[1])["entry"] == final["waitlist"][1]
        assert ok(base, "/api/board") == final
    return {"admission": admission, "fifo_with_feasibility_checks": {
        "queue_entries": len(jobs), "join_retry_clients": len(joined), "new_entries_from_join_retries": 1,
        "pending_entries_after_first_handoff": 2, "skipped_older_infeasible_requests": 1,
        "gpu_hours_allocated_at_first_handoff": 8, "competing_direct_claims_rejected": 8,
        "concurrent_release_requests": len(receipts), "distinct_first_handoff_reservations": 1,
        "successful_handoffs_after_three_releases": 3, "withdrawn_requests_allocated": 0,
        "receipts_preserved_after_restart": True}}


def cross_pool_quota(database):
    with running(database) as base:
        initial = ok(base, "/api/board")
        holder = reserve(base, dict(DEFAULT, label="晚间语料重建", model="L40S", gpus=8,
                                    duration_slots=6, earliest="17:00", deadline="20:00"), "all-quota")
        task = dict(A100, label="上午回归评估", idempotency_key="quota-wait")
        plan = ok(base, "/api/plans", task)
        assert plan["blocked_by"] == "quota" and plan["waitlist_eligible"]
        waiting = ok(base, "/api/waitlist", task)["entry"]
        promotion, = ok(base, release_path(holder), {})["promotions"]
        assert promotion["id"] == waiting["id"]
        board = ok(base, "/api/board")
        allocated = next(r for r in board["reservations"] if r["id"] == promotion["reservation_id"])
        charged = usage(board, "vision") - usage(initial, "vision")
        assert charged == 8 and allocated["pool_id"] == "atlas-b"
        return {"released_pool": holder["pool_id"], "released_gpu_hours": 24, "allocated_pool": allocated["pool_id"],
                "allocated_gpu_hours": charged, "allocated_start": allocated["start"], "allocated_end": allocated["end"]}


def run():
    with tempfile.TemporaryDirectory() as tmp:
        result = queue_case(Path(tmp) / "queue.sqlite3")
        result["cross_pool_quota"] = cross_pool_quota(Path(tmp) / "quota.sqlite3")
    return {"scope": "Synthetic 2026-12-07 capacity calendar, threaded HTTP, file-backed SQLite", **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(run(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
