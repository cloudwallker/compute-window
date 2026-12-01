"""Capacity impact and receipts for operator-scheduled maintenance."""

from dataclasses import asdict, dataclass
from uuid import uuid4

from scheduler import DAY, SLOTS, DomainError, clock, digest, positive_integer, slot_at, text_field


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS maintenance_window (
        booking_id TEXT NOT NULL PRIMARY KEY REFERENCES booking(id),
        request_key TEXT NOT NULL UNIQUE, request_digest TEXT NOT NULL)""",
)

WINDOW_READ = """
    SELECT b.*, m.request_digest AS maintenance_digest
    FROM maintenance_window m JOIN booking b ON b.id=m.booking_id
"""


@dataclass(frozen=True)
class Window:
    pool_id: str
    label: str
    start: int
    end: int
    gpus: int

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict):
            raise DomainError(400, "维护请求须为 JSON 对象。")
        start = slot_at(payload.get("start"))
        end = slot_at(payload.get("end"))
        if end <= start:
            raise DomainError(400, "维护结束时间须晚于开始时间。")
        return cls(text_field(payload, "pool_id", "资源池编号", 64), text_field(payload, "label", "维护事项", 100),
                   start, end, positive_integer(payload, "gpus", "维护卡数", 1024))


def occupancy(row):
    return {"id": row["id"], "kind": row["kind"], "label": row["label"], "gpus": row["gpus"],
            "start": clock(row["start_slot"]), "end": clock(row["end_slot"])}


def public_window(row):
    return {"id": row["id"], "pool_id": row["pool_id"], "label": row["label"], "gpus": row["gpus"],
            "start": clock(row["start_slot"]), "end": clock(row["end_slot"]),
            "status": "finished" if row["released"] else "scheduled"}


def preview(db, window):
    pool = db.execute("SELECT capacity FROM pool WHERE id=?", (window.pool_id,)).fetchone()
    if pool is None:
        raise DomainError(404, "未找到所选资源池。")
    # Include target history in the fingerprint: a reservation made and released since
    # review is a change, even if the current card counts happen to match again.
    rows = db.execute("""
        SELECT id,kind,label,start_slot,end_slot,gpus,released FROM booking
        WHERE pool_id=? AND end_slot>? AND (released=0 OR start_slot<?)
        ORDER BY start_slot,end_slot,id
    """, (window.pool_id, window.start, window.end)).fetchall()
    target_history = []
    free = [pool["capacity"]] * SLOTS
    for row in rows:
        if row["start_slot"] < window.end:
            target_history.append(tuple(row))
        if not row["released"]:
            for slot in range(max(window.start, row["start_slot"]), row["end_slot"]):
                free[slot] -= row["gpus"]
    slots = [{"start": clock(s), "end": clock(s + 1), "free_gpus": free[s],
              "shortfall": max(0, window.gpus - free[s])} for s in range(window.start, window.end)]
    shortages = [s for s in range(window.start, window.end) if free[s] < window.gpus]
    conflicts = [occupancy(r) for r in rows if not r["released"] and
                 any(r["start_slot"] <= s < r["end_slot"] for s in shortages)]
    alternative = None
    if shortages:
        duration = window.end - window.start
        for first in range(window.start + 1, SLOTS - duration + 1):
            if min(free[first:first + duration]) >= window.gpus:
                alternative = {"start": clock(first), "end": clock(first + duration)}
                break
    return {"status": "blocked" if shortages else "ready",
            "preview_id": digest([DAY, asdict(window), pool["capacity"], target_history]),
            "slots": slots, "conflicts": conflicts, "alternative": alternative}


def schedule(db, window, preview_id, key):
    signature = digest([DAY, asdict(window), preview_id])
    existing = db.execute(WINDOW_READ + " WHERE m.request_key=?", (key,)).fetchone()
    if existing:
        if signature != existing["maintenance_digest"]:
            raise DomainError(409, "此幂等键已用于不同的维护提交。")
        return {"maintenance": public_window(existing), "replayed": True}
    current = preview(db, window)
    if current["preview_id"] != preview_id:
        raise DomainError(409, "维护需求或目标时段的占用记录已变化，请重新预览。")
    if current["status"] != "ready":
        raise DomainError(409, "目标维护时段仍缺少可用卡，请重新选择窗口。")
    booking_id = "mw-" + uuid4().hex
    db.execute("""INSERT INTO booking(id,kind,pool_id,label,start_slot,end_slot,gpus)
                  VALUES(?,'maintenance',?,?,?,?,?)""",
               (booking_id, window.pool_id, window.label, window.start, window.end, window.gpus))
    db.execute("INSERT INTO maintenance_window(booking_id,request_key,request_digest) VALUES(?,?,?)",
               (booking_id, key, signature))
    row = db.execute(WINDOW_READ + " WHERE m.booking_id=?", (booking_id,)).fetchone()
    return {"maintenance": public_window(row), "replayed": False}
