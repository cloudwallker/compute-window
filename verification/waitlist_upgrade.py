"""Exercise an existing Compute Window database using the previous public source revision."""
import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from acceptance import ROOT, ok, running

BASE = "266c7f2ebfcd478318852f629f4825c5e1003456"
LEGACY_FIXTURE = """
import json, sys
sys.path.insert(0, sys.argv[1])
from compute_window import CapacityStore
store = CapacityStore(sys.argv[2])
request = dict(team_id="vision", model="A100", gpus=4, duration_slots=4,
               earliest="10:00", deadline="12:00", label="原有预约")
def book(key):
    option = store.plan(request)["options"][0]
    payload = dict(request, option_id=option["id"], idempotency_key=key)
    return payload, store.confirm(payload)["reservation"]
old, cancelled = book("legacy-returned")
store.release(cancelled["id"])
active, holding = book("legacy-active")
print(json.dumps(dict(board=store.board(), old=old, old_id=cancelled["id"],
                      active=active, active_id=holding["id"], request=request)))
"""


def legacy_rows(database):
    with closing(sqlite3.connect(database)) as db:
        return {table: list(db.execute(f"SELECT * FROM {table} ORDER BY id")) for table in ("pool", "team", "booking")}


def verify(repo):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name in ("compute_window.py", "scheduler.py"):
            source = subprocess.check_output(["git", "-C", str(repo), "show", BASE + ":" + name])
            (folder / name).write_bytes(source)
        database = folder / "legacy.sqlite3"
        fixture = json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-X", "utf8", "-c",
                                                      LEGACY_FIXTURE, str(folder), str(database)]))
        previous = legacy_rows(database)
        with running(database) as base:
            board = ok(base, "/api/board")
            assert board["waitlist"] == [] and {k: board[k] for k in fixture["board"]} == fixture["board"]
            assert previous == legacy_rows(database)
            for payload, rid, state in ((fixture["old"], fixture["old_id"], "released"),
                                        (fixture["active"], fixture["active_id"], "active")):
                replay = ok(base, "/api/reservations", payload)
                assert replay["replayed"] and (replay["reservation"]["id"], replay["reservation"]["status"]) == (rid, state)
            task = dict(fixture["request"], label="接续既有训练时段", idempotency_key="wait-upgrade")
            entry = ok(base, "/api/waitlist", task)["entry"]
            path = "/api/reservations/" + fixture["active_id"] + "/release"
            awarded, = ok(base, path, {})["promotions"]
            assert awarded["id"] == entry["id"] and awarded["trigger_reservation_id"] == fixture["active_id"]
            current = ok(base, "/api/board")
        with running(database) as base:
            assert current == ok(base, "/api/board") and [awarded] == ok(base, path, {})["promotions"]
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return {"previous_commit": BASE, "unchanged_rows_on_upgrade": {k: len(v) for k, v in previous.items()},
                "previous_confirmation_receipts_replayed": 2, "previous_active_booking_handed_off": True,
                "handoff_receipt_preserved_after_restart": True, "sqlite_integrity": "ok", "foreign_key_violations": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-repo", type=Path, default=ROOT, help="Git clone containing the previous revision")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(verify(args.baseline_repo), indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
