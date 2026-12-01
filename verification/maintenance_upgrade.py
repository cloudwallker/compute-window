"""Upgrade a real waitlist database from the prior public commit and exercise both handoff paths."""
import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from acceptance import ROOT, ok, running
from maintenance_acceptance import MAINT, PREVIEW, SCHEDULE, submit
from waitlist_acceptance import L40S
from waitlist_upgrade import legacy_rows

BASE = "d116f11ec49a5bc93b1819f61267770d0ba52b9d"
FIXTURE = """
import json, sys
sys.path.insert(0,sys.argv[1])
from compute_window import CapacityStore
s = CapacityStore(sys.argv[2])
spec = dict(team_id="vision",model="A100",gpus=4,duration_slots=4,earliest="10:00",deadline="12:00",label="既有实验")
option = s.plan(spec)["options"][0]
p = dict(spec, option_id=option["id"], idempotency_key="prior-booking")
holder = s.confirm(p)["reservation"]["id"]
jobs = [dict(spec, label="候补" + str(i),idempotency_key="prior-wait-" + str(i)) for i in range(3)]
entries = [s.join_waitlist(j)["entry"]["id"] for j in jobs]
s.cancel_waitlist(entries[2])
initial = s.release(holder)
shared = dict(spec, team_id="platform", model="L40S", earliest="11:00", deadline="13:00", label="占用四卡的旧训练")
choice = s.plan(shared)["options"][0]
partial = s.confirm(dict(shared, option_id=choice["id"], idempotency_key="prior-four"))["reservation"]
large_job = dict(shared, label="既有八卡候补", team_id="nlp", gpus=8, idempotency_key="prior-eight")
waiting = s.join_waitlist(large_job)["entry"]
print(json.dumps(dict(board=s.board(), jobs=jobs+[large_job], entries=entries, first=initial["promotions"][0],
                      holder=holder, partial=partial["id"], waiting=waiting["id"])))
"""


def rows(database):
    data = legacy_rows(database)
    with closing(sqlite3.connect(database)) as db:
        data["waitlist"] = list(db.execute("SELECT * FROM waitlist ORDER BY sequence"))
    return data


def verify(repo):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name in ("compute_window.py", "scheduler.py", "waitlist.py"):
            (folder / name).write_bytes(subprocess.check_output(["git", "-C", str(repo), "show", BASE + ":" + name]))
        database = folder / "upgrade.sqlite3"
        old = json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-X", "utf8", "-c", FIXTURE, str(folder), str(database)]))
        before = rows(database)
        with running(database) as base:
            board = ok(base, "/api/board")
            assert board["maintenance_windows"] == [] and {k: board[k] for k in old["board"]} == old["board"]
            assert rows(database) == before
            for job, entry in zip(old["jobs"], old["board"]["waitlist"]):
                receipt = ok(base, "/api/waitlist", job)
                assert receipt["replayed"] and receipt["entry"] == entry
            replay = ok(base, "/api/reservations/" + old["holder"] + "/release", {})
            assert replay["replayed"] and replay["promotions"] == [old["first"]]
            promoted, = ok(base, "/api/reservations/" + old["first"]["reservation_id"] + "/release", {})["promotions"]
            assert promoted["id"] == old["entries"][1]
            shared = dict(MAINT, pool_id="lumen-c", start="11:00", end="13:00")
            partial = ok(base, SCHEDULE, submit(shared, ok(base, PREVIEW, shared), "upgrade-four-cards"))["maintenance"]
            assert not ok(base, "/api/reservations/" + old["partial"] + "/release", {})["promotions"]
            middle = ok(base, "/api/board")
            assert next(w for w in middle["waitlist"] if w["id"] == old["waiting"])["status"] == "waiting"
            eight, = ok(base, "/api/maintenance/" + partial["id"] + "/finish", {})["promotions"]
            assert eight["id"] == old["waiting"] and eight["gpus"] == 8 and eight["trigger_reservation_id"] == partial["id"]
            task = dict(MAINT, pool_id="lumen-c", start="09:00", end="11:00")
            window = ok(base, SCHEDULE, submit(task, ok(base, PREVIEW, task), "upgrade-maintenance"))["maintenance"]
            joined = ok(base, "/api/waitlist", dict(L40S, label="维护后接续", idempotency_key="new-wait"))["entry"]
            finish = "/api/maintenance/" + window["id"] + "/finish"
            new_award, = ok(base, finish, {})["promotions"]
            assert new_award["id"] == joined["id"] and new_award["trigger_reservation_id"] == window["id"]
            current = ok(base, "/api/board")
        with running(database) as base:
            assert ok(base, "/api/board") == current and ok(base, finish, {})["promotions"] == [new_award]
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return {"previous_commit": BASE, "previous_rows_preserved": {table: len(data) for table, data in before.items()},
                "old_waitlist_receipts_replayed": len(old["jobs"]), "old_release_receipt_preserved": True,
                "old_pending_entry_received_booking": True, "old_eight_gpu_request_waited_through_new_partial_maintenance": True,
                "new_maintenance_finish_handed_off": True,
                "restart_preserved_maintenance_receipt": True, "sqlite_integrity": "ok", "foreign_key_violations": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-repo", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(verify(args.baseline_repo), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf8")
    else:
        print(output, end="")
