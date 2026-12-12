"""Transactional planning, reservations and capacity release for Compute Window."""

import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from pathlib import Path

from scheduler import DAY, SLOTS, DomainError, Request, clock, digest, ranked_windows, slot_at, text_field
import maintenance
import waitlist


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pool (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, model TEXT NOT NULL,
        capacity INTEGER NOT NULL CHECK(capacity>0), zone TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS team (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, quota_slots INTEGER NOT NULL CHECK(quota_slots>=0))""",
    """CREATE TABLE IF NOT EXISTS booking (
        id TEXT PRIMARY KEY, team_id TEXT REFERENCES team(id), pool_id TEXT NOT NULL REFERENCES pool(id),
        kind TEXT NOT NULL CHECK(kind IN ('reservation','maintenance')), label TEXT NOT NULL,
        start_slot INTEGER NOT NULL CHECK(start_slot>=0), end_slot INTEGER NOT NULL CHECK(end_slot<=24),
        gpus INTEGER NOT NULL CHECK(gpus>0), released INTEGER NOT NULL DEFAULT 0 CHECK(released IN (0,1)),
        request_key TEXT UNIQUE, request_digest TEXT,
        CHECK(start_slot < end_slot),
        CHECK((kind='maintenance' AND team_id IS NULL) OR (kind='reservation' AND team_id IS NOT NULL)),
        CHECK((request_key IS NULL) = (request_digest IS NULL)))""",
    "CREATE INDEX IF NOT EXISTS active_bookings ON booking(released,pool_id,start_slot)",
)


POOLS = (
    ("atlas-a", "Atlas A", "A100", 8, "AZ-1"),
    ("atlas-b", "Atlas B", "A100", 4, "AZ-2"),
    ("lumen-c", "Lumen C", "L40S", 8, "AZ-2"),
)
# Quotas are stored in GPU half-hours, including all pools for the scheduling day.
TEAMS = (("vision", "视觉研究组", 64), ("nlp", "语言模型组", 112), ("platform", "平台工程组", 96))
SEED = (
    ("sample-a1", "nlp", "atlas-a", "reservation", "语言模型续训", 0, 6, 8),
    ("sample-a2", None, "atlas-a", "maintenance", "互联带宽维护", 10, 12, 8),
    ("sample-a3", "nlp", "atlas-a", "reservation", "长文本评估", 16, 20, 4),
    ("sample-b1", "platform", "atlas-b", "reservation", "基础镜像验证", 0, 4, 4),
    ("sample-b2", None, "atlas-b", "maintenance", "驱动升级", 11, 14, 4),
    ("sample-c1", "vision", "lumen-c", "reservation", "视觉检索基线", 2, 6, 4),
    ("sample-c2", "platform", "lumen-c", "reservation", "推理服务压测", 13, 17, 6),
)


def public_booking(row):
    active = not row["released"]
    return {
        "id": row["id"], "team_id": row["team_id"], "pool_id": row["pool_id"],
        "kind": row["kind"], "label": row["label"],
        "start": clock(row["start_slot"]), "end": clock(row["end_slot"]), "gpus": row["gpus"],
        "status": "active" if active else "released",
        "cancellable": active and bool(row["manageable"]),
    }


TEAM_USAGE = """
    SELECT t.id,t.name,t.quota_slots,
           COALESCE(SUM((b.end_slot-b.start_slot)*b.gpus),0) AS used_slots
    FROM team t LEFT JOIN booking b ON t.id=b.team_id AND b.released=0
"""

# User confirmations carry their own idempotency key. An automatic award uses a queue FK
# instead, leaving the entire user-supplied key namespace available for direct reservations.
MANAGEABLE = "(b.request_key IS NOT NULL OR EXISTS(SELECT 1 FROM waitlist w WHERE w.reservation_id=b.id))"
FIXED_ONLY = " AND NOT " + MANAGEABLE + " AND NOT EXISTS(SELECT 1 FROM maintenance_window m WHERE m.booking_id=b.id)"
BOOKING_READ = "SELECT b.*, " + MANAGEABLE + " AS manageable FROM booking b"


def booking_by_id(db, booking_id):
    return db.execute(BOOKING_READ + " WHERE b.id=?", (booking_id,)).fetchone()


def reserve(db, request, chosen, key=None, signature=None):
    booking_id = "cw-" + uuid.uuid4().hex
    db.execute("""
        INSERT INTO booking(id,team_id,pool_id,kind,label,start_slot,end_slot,gpus,request_key,request_digest)
        VALUES(?,?,?,'reservation',?,?,?,?,?,?)
    """, (booking_id, request.team_id, chosen["pool_id"], request.label,
          slot_at(chosen["start"]), slot_at(chosen["end"]), request.gpus, key, signature))
    return booking_id


class CapacityStore:
    def __init__(self, path):
        # Each operation owns a connection; an anchor permits independent connections in memory tests.
        self._memory = str(path) == ":memory:"
        self._path = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared" if self._memory else str(path)
        # A shared-cache memory database reports SQLITE_LOCKED without honoring busy_timeout.
        self._memory_gate = threading.Lock() if self._memory else nullcontext()
        self._anchor = self._connect() if self._memory else None
        if not self._memory:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.transaction(write=True) as db:
            for statement in SCHEMA + waitlist.SCHEMA + maintenance.SCHEMA:
                db.execute(statement)
            db.executemany("INSERT OR IGNORE INTO pool VALUES(?,?,?,?,?)", POOLS)
            db.executemany("INSERT OR IGNORE INTO team VALUES(?,?,?)", TEAMS)
            db.executemany("""
                INSERT OR IGNORE INTO booking(id,team_id,pool_id,kind,label,start_slot,end_slot,gpus)
                VALUES(?,?,?,?,?,?,?,?)
            """, SEED)

    def _connect(self):
        db = sqlite3.connect(self._path, timeout=15, isolation_level=None, uri=self._memory)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def transaction(self, write=False):
        with self._memory_gate:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                db.commit()
            finally:
                db.close()  # Closing an uncommitted transaction rolls it back.

    def board(self):
        with self.transaction() as db:
            pools = [dict(p) for p in db.execute("SELECT * FROM pool ORDER BY id")]
            active = [public_booking(b) for b in db.execute(
                BOOKING_READ + " WHERE b.released=0 ORDER BY b.start_slot,b.end_slot,b.id")]
            entries = [waitlist.public_entry(r) for r in db.execute(waitlist.ENTRY_READ + " ORDER BY w.sequence")]
            windows = [maintenance.public_window(r) for r in db.execute(
                maintenance.WINDOW_READ + " ORDER BY b.start_slot,b.pool_id,b.id")]
            teams = [{
                "id": t["id"], "name": t["name"], "quota_gpu_hours": t["quota_slots"] / 2,
                "used_gpu_hours": t["used_slots"] / 2,
                "remaining_gpu_hours": max(0, t["quota_slots"] - t["used_slots"]) / 2,
            } for t in db.execute(TEAM_USAGE + " GROUP BY t.id ORDER BY t.rowid")]
        for pool in pools:
            pool["bookings"] = [r for r in active if r["pool_id"] == pool["id"]]
        return {"date": DAY, "starts_at": clock(0), "ends_at": clock(SLOTS), "slot_minutes": 30,
                "pools": pools, "teams": teams, "waitlist": entries, "maintenance_windows": windows,
                "reservations": [r for r in active if r["kind"] == "reservation"]}

    def _evaluate(self, db, request, baseline_only=False):
        # Under the counterfactual, keep the fixed schedule for both team usage and pool capacity.
        fixed = FIXED_ONLY if baseline_only else ""
        team = db.execute(TEAM_USAGE + fixed + " WHERE t.id=? GROUP BY t.id", (request.team_id,)).fetchone()
        if team is None:
            raise DomainError(404, "未找到所选团队。")
        available = team["quota_slots"] - team["used_slots"]
        needed = request.gpus * request.duration_slots
        trace = [{"tool": "quota_check", "detail":
                  f"{team['name']}还可用 {available/2:g} GPU 时，本次需要 {needed/2:g} GPU 时。"}]
        if needed > available:
            return [], trace, "团队当日剩余额度不足，可减少卡数或缩短时长。", "quota"
        pools = list(db.execute("SELECT * FROM pool WHERE model=?", (request.model,)))
        booked = list(db.execute("""
            SELECT b.pool_id,b.start_slot,b.end_slot,b.gpus FROM booking b JOIN pool p ON b.pool_id=p.id
            WHERE p.model=? AND b.released=0 AND b.end_slot>? AND b.start_slot<?
        """ + fixed, (request.model, request.earliest, request.deadline)))
        windows, inspected = ranked_windows(request, pools, booked)
        trace.append({"tool": "availability_scan", "detail":
                      f"检查 {len(pools)} 个 {request.model} 资源池的 {inspected} 个连续窗口，"
                      f"按已占卡数与维护时段排除 {inspected-len(windows)} 个。"})
        if not windows:
            return [], trace, "给定时间范围内没有满足卡数和连续时长的窗口。", "capacity"
        trace.append({"tool": "rank_options", "detail":
                      f"{len(windows)} 个窗口可用，按最早完成、最小剩余卡数、资源池编号依次排序。"})
        return windows, trace, "找到满足时段、卡数和团队额度的预约方案。", None

    def _reduced_window(self, db, request, field):
        # Holding every other input fixed, reducing cards or shortening an
        # already feasible window cannot increase quota or capacity usage.
        low, high = 1, getattr(request, field) - 1
        best = None
        while low <= high:
            count = (low + high) // 2
            options = self._evaluate(db, replace(request, **{field: count}))[0]
            if options:
                best = (options[0], count)
                low = count + 1
            else:
                high = count - 1
        if best is None:
            return None
        # A suggestion cannot be confirmed until the applicant replans.
        window, count = best
        preview = {key: window[key] for key in ("gpus", "pool_name", "start", "end")}
        preview[field] = count
        return preview

    def plan(self, payload):
        request = Request.parse(payload)
        with self.transaction() as db:
            windows, trace, reason, blocked_by = self._evaluate(db, request)
            eligible = not windows and bool(self._evaluate(db, request, baseline_only=True)[0])
            smaller = None if windows else self._reduced_window(db, request, "gpus")
            shorter = None if windows else self._reduced_window(db, request, "duration_slots")
        return {"status": "ready" if windows else "blocked", "options": windows[:3],
                "smaller_window": smaller, "shorter_window": shorter,
                "trace": trace, "reason": reason, "blocked_by": blocked_by, "waitlist_eligible": eligible}

    def join_waitlist(self, payload):
        request = Request.parse(payload)
        key = text_field(payload, "idempotency_key", "幂等键", 128)
        with self.transaction(write=True) as db:
            existing = db.execute(waitlist.ENTRY_READ + " WHERE w.request_key=?", (key,)).fetchone()
            if existing:
                if waitlist.request_for(existing) != request:
                    raise DomainError(409, "此幂等键已用于不同的候补需求。")
                return {"entry": waitlist.public_entry(existing), "replayed": True}
            if self._evaluate(db, request)[0]:
                raise DomainError(409, "当前已有可用窗口，请直接选择并确认预约。")
            if not self._evaluate(db, request, baseline_only=True)[0]:
                raise DomainError(409, "即使任务预约释放、动态维护结束，基线排程或团队配额仍无法满足原条件。")
            entry_id = "wq-" + uuid.uuid4().hex
            db.execute("""
                INSERT INTO waitlist(id,request_key,team_id,label,model,gpus,duration_slots,earliest,deadline)
                VALUES(:id,:key,:team_id,:label,:model,:gpus,:duration_slots,:earliest,:deadline)
            """, {**asdict(request), "id": entry_id, "key": key})
            row = db.execute(waitlist.ENTRY_READ + " WHERE w.id=?", (entry_id,)).fetchone()
            return {"entry": waitlist.public_entry(row), "replayed": False}

    def cancel_waitlist(self, entry_id):
        with self.transaction(write=True) as db:
            row = db.execute(waitlist.ENTRY_READ + " WHERE w.id=?", (entry_id,)).fetchone()
            if row is None:
                raise DomainError(404, "未找到该候补。")
            if row["status"] == "allocated":
                raise DomainError(409, "候补已获配，请从预约记录释放时段与配额。")
            if row["status"] == "cancelled":
                return {"entry": waitlist.public_entry(row), "replayed": True}
            db.execute("UPDATE waitlist SET status='cancelled' WHERE id=?", (entry_id,))
            row = db.execute(waitlist.ENTRY_READ + " WHERE w.id=?", (entry_id,)).fetchone()
            return {"entry": waitlist.public_entry(row), "replayed": False}

    def confirm(self, payload):
        request = Request.parse(payload)
        option_id = text_field(payload, "option_id", "候选窗口标识", 128)
        key = text_field(payload, "idempotency_key", "幂等键", 128)
        signature = digest([DAY, asdict(request), option_id])
        with self.transaction(write=True) as db:
            old = db.execute(BOOKING_READ + " WHERE b.request_key=?", (key,)).fetchone()
            if old:
                if old["request_digest"] != signature:
                    raise DomainError(409, "此幂等键已用于不同的预约请求。")
                return {"reservation": public_booking(old), "replayed": True}
            windows, _, reason, _ = self._evaluate(db, request)
            chosen = next((w for w in windows if w["id"] == option_id), None)
            if chosen is None:
                message = "所选窗口与当前请求或剩余容量不匹配，请重新规划。" if windows else reason
                raise DomainError(409, message)
            booking_id = reserve(db, request, chosen, key, signature)
            return {"reservation": public_booking(booking_by_id(db, booking_id)), "replayed": False}

    def reservation(self, reservation_id):
        with self.transaction() as db:
            row = booking_by_id(db, reservation_id)
            if row is None or row["kind"] != "reservation":
                raise DomainError(404, "未找到该预约。")
            return public_booking(row)

    def release(self, reservation_id):
        with self.transaction(write=True) as db:
            row = booking_by_id(db, reservation_id)
            if row is None:
                raise DomainError(404, "未找到该预约。")
            if not row["manageable"]:
                raise DomainError(409, "此条目无法通过预约释放；动态维护请使用结束维护操作。")
            result = self._release_capacity(db, row)
            result["reservation"] = public_booking(booking_by_id(db, reservation_id))
            return result

    def preview_maintenance(self, payload):
        window = maintenance.Window.parse(payload)
        with self.transaction() as db:
            return maintenance.preview(db, window)

    def schedule_maintenance(self, payload):
        window = maintenance.Window.parse(payload)
        preview_id = text_field(payload, "preview_id", "预览标识", 128)
        key = text_field(payload, "idempotency_key", "幂等键", 128)
        with self.transaction(write=True) as db:
            return maintenance.schedule(db, window, preview_id, key)

    def finish_maintenance(self, maintenance_id):
        with self.transaction(write=True) as db:
            row = db.execute(maintenance.WINDOW_READ + " WHERE m.booking_id=?", (maintenance_id,)).fetchone()
            if row is None:
                if booking_by_id(db, maintenance_id):
                    raise DomainError(409, "只有动态维护窗口才能通过此操作结束。")
                raise DomainError(404, "未找到该维护窗口。")
            result = self._release_capacity(db, row)
            result["maintenance"] = maintenance.public_window(booking_by_id(db, maintenance_id))
            return result

    def _release_capacity(self, db, row):
        trigger = row["id"]
        replayed = bool(row["released"])
        if not replayed:
            db.execute("UPDATE booking SET released=1 WHERE id=?", (trigger,))
            pending = db.execute("SELECT * FROM waitlist WHERE status='waiting' ORDER BY sequence").fetchall()
            for entry in pending:
                request = waitlist.request_for(entry)
                windows = self._evaluate(db, request)[0]
                if windows:
                    allocated = reserve(db, request, windows[0])
                    db.execute("""
                        UPDATE waitlist SET status='allocated',reservation_id=?,trigger_reservation_id=?
                        WHERE id=?
                    """, (allocated, trigger, entry["id"]))
        promotions = db.execute(waitlist.ENTRY_READ + " WHERE w.trigger_reservation_id=? ORDER BY w.sequence", (trigger,))
        return {"replayed": replayed, "promotions": [waitlist.public_entry(r) for r in promotions]}
