"""Measure maintenance capacity decisions and atomic handoffs through real HTTP requests."""
import argparse
import json
import tempfile
from itertools import product
from pathlib import Path

from acceptance import clock, http, minute, ok, running
from waitlist_acceptance import A100, L40S, claim_request, race, release_path, reserve, usage

MAINT = {"pool_id": "atlas-b", "label": "互联固件巡检", "start": "10:00", "end": "12:00", "gpus": 4}
PREVIEW = "/api/maintenance/preview"
SCHEDULE = "/api/maintenance"


def overlap(bookings, start, end):
    return [b for b in bookings if minute(b["start"]) < end and minute(b["end"]) > start]


def oracle(pool, start, length, cards):
    """Enumerate occupancy from the public board and independently search all later starts."""
    def free(tick):
        return pool["capacity"] - sum(b["gpus"] for b in overlap(pool["bookings"], tick, tick + 30))
    rows, conflicts = [], set()
    for tick in range(start, start + 30 * length, 30):
        available = free(tick)
        shortfall = max(cards - available, 0)
        rows.append((clock(tick), clock(tick + 30), available, shortfall))
        if shortfall:
            conflicts.update(b["id"] for b in overlap(pool["bookings"], tick, tick + 30))
    blocked = any(row[-1] for row in rows)
    alternative = None
    if blocked:
        for later in range(start + 30, minute("20:00") - length * 30 + 1, 30):
            if all(free(tick) >= cards for tick in range(later, later + length * 30, 30)):
                alternative = {"start": clock(later), "end": clock(later + length * 30)}
                break
    return ("blocked" if blocked else "ready"), rows, conflicts, alternative


def preview_matrix(database):
    with running(database) as base:
        reserve(base, dict(A100, label="视觉向量回归"), "matrix-holder-a")
        reserve(base, dict(L40S, gpus=2, label="分词器对照组"), "matrix-holder-l")
        board = ok(base, "/api/board")
        ready = blocked = alternatives = rows_checked = 0
        for pool, length, cards in product(board["pools"], (1, 2, 4), (1, 2, 4, 6, 8)):
            for start in range(minute("08:00"), minute("20:00") - length * 30 + 1, 30):
                task = dict(MAINT, pool_id=pool["id"], start=clock(start), end=clock(start + length * 30), gpus=cards)
                expected, rows, conflicts, later = oracle(pool, start, length, cards)
                preview = ok(base, PREVIEW, task)
                measured = [(r["start"], r["end"], r["free_gpus"], r["shortfall"]) for r in preview["slots"]]
                assert preview["status"] == expected and measured == rows and preview["alternative"] == later, task
                reported = [r["id"] for r in preview["conflicts"]]
                assert set(reported) == conflicts and len(reported) == len(conflicts), task
                for item in preview["conflicts"]:
                    booked = next(b for b in pool["bookings"] if b["id"] == item["id"])
                    assert all(item[k] == booked[k] for k in ("kind", "label", "start", "end", "gpus"))
                ready += expected == "ready"
                blocked += expected == "blocked"
                alternatives += later is not None
                rows_checked += len(measured)
        assert ok(base, "/api/board") == board
    return {"proposals": ready + blocked, "ready": ready, "blocked": blocked, "blocked_with_later_window": alternatives,
            "half_hour_rows_verified": rows_checked, "board_unchanged": True}


def submit(task, preview, key):
    return {**task, "preview_id": preview["preview_id"], "idempotency_key": key}


def review_changes(database):
    with running(database) as base:
        task = dict(MAINT, pool_id="lumen-c", start="09:00", end="11:00", gpus=2)
        first = ok(base, PREVIEW, task)
        assert first["status"] == "ready"
        reserve(base, dict(L40S, gpus=1, label="中途插入的校准"), "overlap")
        second = ok(base, PREVIEW, task)
        assert second["status"] == "ready" and first["preview_id"] != second["preview_id"]
        stale, _ = http(base, SCHEDULE, submit(task, first, "first-review"))
        assert stale == 409 and ok(base, "/api/board")["maintenance_windows"] == []
        reserve(base, dict(A100, label="另一池的预留"), "unrelated-pool")
        reserve(base, dict(L40S, earliest="12:00", deadline="14:00", duration_slots=1, gpus=1), "disjoint-time")
        still_valid = ok(base, PREVIEW, task)
        assert still_valid["preview_id"] == second["preview_id"]
        receipt = ok(base, SCHEDULE, submit(task, second, "revised"))
        assert receipt["maintenance"]["status"] == "scheduled"
    return {"same_window_changed_but_still_fits_http": stale, "writes_from_stale_schedule": 0,
            "other_pool_and_disjoint_time_preserved_preview": True}


def handoff(database):
    with running(database) as base:
        original = ok(base, "/api/board")
        rival = claim_request(base, dict(A100, label="常规训练预约"), "compete")
        impossible = dict(MAINT, pool_id="atlas-a", gpus=8)
        blocked = ok(base, PREVIEW, impossible)
        assert blocked["status"] == "blocked" and blocked["alternative"] == {"start": "11:00", "end": "13:00"}
        assert [r["shortfall"] for r in blocked["slots"]] == [8, 8, 0, 0]
        assert [r["id"] for r in blocked["conflicts"]] == ["sample-a1"]
        assert http(base, SCHEDULE, submit(impossible, blocked, "blocked"))[0] == 409
        window = submit(MAINT, ok(base, PREVIEW, MAINT), "same-upgrade")
        scheduled = race(base, [(SCHEDULE, window)] * 8)
        assert sorted(status for status, _ in scheduled) == [200] * 7 + [201]
        ids = {receipt["maintenance"]["id"] for _, receipt in scheduled}
        assert len(ids) == 1
        mid = ids.pop()
        finish = f"/api/maintenance/{mid}/finish"
        after = ok(base, "/api/board")
        assert after["teams"] == original["teams"] and after["reservations"] == original["reservations"]
        assert http(base, release_path({"id": mid}), {})[0] in (404, 409)
        assert http(base, SCHEDULE, dict(window, label="另一项维护"))[0] == 409
        assert http(base, "/api/maintenance/sample-a2/finish", {})[0] in (404, 409)
        jobs = [dict(A100, label=label, idempotency_key=f"maintenance-queue-{index}")
                for index, label in enumerate(("检索模型训练", "视觉编码评测"))]
        queued = [ok(base, "/api/waitlist", job)["entry"] for job in jobs]
        assert http(base, "/api/reservations", rival)[0] == 409
    with running(database) as base:
        assert ok(base, "/api/board")["maintenance_windows"] == after["maintenance_windows"]
        replies = race(base, [(finish, {})] * 12 + [("/api/reservations", dict(rival, idempotency_key=f"rival-{i}")) for i in range(8)])
        finished = [reply for status, reply in replies[:12] if status == 200]
        assert len(finished) == 12 and sum(not r["replayed"] for r in finished) == 1
        assert all([e["id"] for e in r["promotions"]] == [queued[0]["id"]] for r in finished)
        assert [s for s, _ in replies[12:]] == [409] * 8
        award, = finished[0]["promotions"]
        assert award["trigger_reservation_id"] == mid
        board = ok(base, "/api/board")
        booking = next(b for b in board["reservations"] if b["id"] == award["reservation_id"])
        assert (booking["pool_id"], booking["start"], booking["end"], booking["gpus"]) == ("atlas-b","10:00","12:00",4)
        charged = usage(board, "vision") - usage(original, "vision")
        assert charged == 8 and board["waitlist"][1]["status"] == "waiting"
        assert [e["id"] for e in ok(base, release_path(booking), {})["promotions"]] == [queued[1]["id"]]
        replay = ok(base, SCHEDULE, window)
        assert replay["replayed"] and replay["maintenance"]["status"] == "finished"
    with running(database) as base:
        state = ok(base, "/api/board")
        assert ok(base, finish, {})["promotions"] == [award]
        assert ok(base, "/api/board") == state
    return {"example_requested": "Atlas A 10:00-12:00, 8 GPUs", "shortfall_by_half_hour": [8,8,0,0],
            "earliest_alternative": blocked["alternative"], "schedule_clients": len(scheduled), "new_windows": 1,
            "finish_clients": len(finished), "handoffs_on_finish": 1, "competing_direct_reservations_rejected": 8,
            "gpu_hours_charged_to_team_by_maintenance": 0, "gpu_hours_charged_by_first_handoff": charged,
            "queued_jobs_allocated_after_finish_then_release": 2, "end_receipt_preserved_across_restart": True}


def run():
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        return {"scope": "One synthetic scheduling day, real HTTP, file-backed SQLite, independent board enumeration",
                "preview_matrix": preview_matrix(data / "matrix.sqlite3"),
                "stale_previews": review_changes(data / "stale.sqlite3"),
                "atomic_handoff": handoff(data / "maintenance.sqlite3")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(run(), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
