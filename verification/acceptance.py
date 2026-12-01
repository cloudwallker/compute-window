"""Exercise the HTTP service against an independent capacity calendar and concurrent clients."""
import argparse
import json
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import make_server

DEFAULT = {"team_id": "vision", "model": "A100", "label": "多模态检索评测",
           "gpus": 4, "duration_slots": 4, "earliest": "09:00", "deadline": "17:00"}


@contextmanager
def running(database):
    with make_server(database, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def http(base, path, payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(base + path, data=body, headers={"Content-Type": "application/json"})
    try:
        response = urlopen(req, timeout=20)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response)


def ok(base, path, payload=None):
    status, body = http(base, path, payload)
    assert status in (200, 201), (path, status, body)
    return body


def minute(clock):
    hours, minutes = map(int, clock.split(":"))
    return hours * 60 + minutes


def clock(minutes):
    return f"{minutes // 60:02}:{minutes % 60:02}"


def reference(board, request):
    """Sum overlapping booking quantities directly for every half-hour of each window."""
    team = next(team for team in board["teams"] if team["id"] == request["team_id"])
    gpus, slots = request["gpus"], request["duration_slots"]
    if gpus * slots / 2 > team["quota_gpu_hours"] - team["used_gpu_hours"]:
        return [], 0
    candidates, partial_only = [], 0
    for pool in board["pools"]:
        if pool["model"] != request["model"]:
            continue
        for start in range(minute(request["earliest"]), minute(request["deadline"]) - 30 * slots + 1, 30):
            end = start + 30 * slots
            free = []
            for tick in range(start, end, 30):
                occupied = sum(b["gpus"] for b in pool["bookings"] if minute(b["start"]) <= tick < minute(b["end"]))
                free.append(pool["capacity"] - occupied)
            if min(free) >= gpus:
                candidates.append((end, min(free) - gpus, pool["id"], start))
            elif free[0] >= gpus:
                partial_only += 1
    return sorted(candidates)[:3], partial_only


def check_plans(base, board):
    count = ready = misleading = suggestions = quota_blocks = 0
    periods = [("08:00", "10:00"), ("09:00", "11:00"), ("09:00", "17:00"), ("16:00", "20:00")]
    teams = [team["id"] for team in board["teams"]]
    for team, model, gpus, slots, (first, last) in product(teams, ("A100", "L40S"), (1, 2, 4, 8, 12), (1, 2, 3, 4, 8), periods):
        request = dict(DEFAULT, team_id=team, model=model, gpus=gpus, duration_slots=slots,
                       earliest=first, deadline=last)
        plan = ok(base, "/api/plans", request)
        expected, partial_only = reference(board, request)
        actual = [(minute(o["end"]), o["remaining_gpus"], o["pool_id"], minute(o["start"])) for o in plan["options"]]
        assert actual == expected, (request, actual, expected)
        assert plan["status"] == ("ready" if expected else "blocked") and plan["trace"]
        proposed = plan.get("next_window")
        if not expected:
            team_record = next(t for t in board["teams"] if t["id"] == team)
            exceeds_quota = gpus * slots / 2 > team_record["quota_gpu_hours"] - team_record["used_gpu_hours"]
            assert plan["blocked_by"] == ("quota" if exceeds_quota else "capacity")
            if exceeds_quota:
                quota_blocks += 1
                assert all(t["tool"] != "check_later_deadline" for t in plan["trace"])
            later, _ = reference(board, dict(request, deadline=board["ends_at"]))
            assert bool(proposed) == bool(later)
            if later:
                end, _, pool_id, start = later[0]
                pool = next(p for p in board["pools"] if p["id"] == pool_id)
                assert (proposed["end"], proposed["start"], proposed["pool_name"]) == (clock(end), clock(start), pool["name"])
                assert proposed["extra_minutes"] == end - minute(last) > 0
                assert proposed["suggested_deadline"] == clock(end)
                suggestions += 1
        count += 1
        ready += bool(expected)
        misleading += partial_only
    assert ok(base, "/api/board") == board
    return {"demand_combinations": count, "ready": ready, "blocked": count - ready,
            "decisions_matching_reference": count, "blocked_with_later_window": suggestions,
            "blocked_by_quota": quota_blocks, "blocked_at_any_deadline": count - ready - suggestions,
            "request_pool_windows_passing_first_slot_only": misleading, "board_unchanged_after_planning": True}


def compete(base, candidates):
    start = threading.Barrier(len(candidates))
    def submit(payload):
        start.wait(timeout=15)
        return http(base, "/api/reservations", payload)
    with ThreadPoolExecutor(max_workers=len(candidates)) as threads:
        return list(threads.map(submit, candidates))


def run():
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "calendar.sqlite3"
        with running(db) as base:
            before = ok(base, "/api/board")
            results = check_plans(base, before)
            first = ok(base, "/api/plans", DEFAULT)["options"][0]
            assert first["remaining_gpus"] == 0
            payloads = [dict(DEFAULT, option_id=first["id"], idempotency_key=f"demand-{index}") for index in range(12)]
            replies = compete(base, payloads)
            created = [i for i, (status, _) in enumerate(replies) if status == 201]
            assert len(created) == 1 and sum(s == 409 for s, _ in replies) == len(replies) - 1
            winner = payloads[created[0]]
            reservation = replies[created[0]][1]["reservation"]
            after = ok(base, "/api/board")
            def used(board):
                return next(t["used_gpu_hours"] for t in board["teams"] if t["id"] == DEFAULT["team_id"])
            charged = used(after) - used(before)
            assert charged == 8 and len(after["reservations"]) == len(before["reservations"]) + 1
            replay = compete(base, [winner] * 12)
            assert all(s == 200 and b["replayed"] and b["reservation"]["id"] == reservation["id"] for s, b in replay)
            assert http(base, "/api/reservations", dict(winner, label="新任务"))[0] == 409
        with running(db) as base:
            assert ok(base, "/api/board") == after
            assert ok(base, "/api/reservations", winner)["reservation"]["id"] == reservation["id"]
            release_path = f"/api/reservations/{reservation['id']}/release"
            assert not ok(base, release_path, {})["replayed"]
            assert ok(base, release_path, {})["replayed"]
            assert ok(base, "/api/reservations", winner)["replayed"]
            restored = ok(base, "/api/board")
            for field in ("teams", "pools", "reservations"):
                assert restored[field] == before[field], field
            again = ok(base, "/api/plans", DEFAULT)["options"][0]
            assert (again["pool_id"], again["start"], again["end"]) == (first["pool_id"], first["start"], first["end"])
        return {"scope": "Single synthetic scheduling day, real HTTP, SQLite and independent half-hour enumeration",
                "date": before["date"], "pools": len(before["pools"]), "teams": len(before["teams"]),
                "planning": results, "reservation": {
                    "selected_pool": first["pool_id"], "start": first["start"], "end": first["end"],
                    "competing_clients": len(replies), "created": len(created), "conflicts": len(replies) - len(created),
                    "identical_retry_receipts": len(replay), "gpu_hours_charged_once": charged,
                    "gpu_hours_returned": charged, "restart_preserved_booking": True,
                    "replay_after_release_reopened_booking": False}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(run(), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
