"""Persistent queue entries and their immutable allocation receipts."""

from dataclasses import asdict

from scheduler import Request, clock


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS waitlist (
        sequence INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, request_key TEXT NOT NULL UNIQUE,
        team_id TEXT NOT NULL REFERENCES team(id), label TEXT NOT NULL, model TEXT NOT NULL,
        gpus INTEGER NOT NULL CHECK(gpus>0), duration_slots INTEGER NOT NULL CHECK(duration_slots>0),
        earliest INTEGER NOT NULL, deadline INTEGER NOT NULL CHECK(deadline>earliest),
        status TEXT NOT NULL DEFAULT 'waiting' CHECK(status IN ('waiting','allocated','cancelled')),
        reservation_id TEXT UNIQUE REFERENCES booking(id), trigger_reservation_id TEXT REFERENCES booking(id),
        CHECK((status='allocated') = (reservation_id IS NOT NULL)),
        CHECK((status='allocated') = (trigger_reservation_id IS NOT NULL)))""",
    "CREATE INDEX IF NOT EXISTS waitlist_pending ON waitlist(status,sequence)",
    "CREATE INDEX IF NOT EXISTS waitlist_receipt ON waitlist(trigger_reservation_id,sequence)",
)

ENTRY_READ = """
    SELECT w.*, b.pool_id AS assigned_pool, p.name AS assigned_pool_name,
           b.start_slot AS assigned_start, b.end_slot AS assigned_end
    FROM waitlist w LEFT JOIN booking b ON b.id=w.reservation_id LEFT JOIN pool p ON p.id=b.pool_id
"""


def request_for(row):
    return Request(team_id=row["team_id"], label=row["label"], model=row["model"], gpus=row["gpus"],
                   duration_slots=row["duration_slots"], earliest=row["earliest"], deadline=row["deadline"])


def public_entry(row):
    result = asdict(request_for(row))
    for field in ("id", "sequence", "status", "reservation_id", "trigger_reservation_id"):
        result[field] = row[field]
    result.update(earliest=clock(row["earliest"]), deadline=clock(row["deadline"]))
    result["allocation"] = None
    if row["reservation_id"] is not None:
        result["allocation"] = {"pool_id": row["assigned_pool"], "pool_name": row["assigned_pool_name"],
                                "start": clock(row["assigned_start"]), "end": clock(row["assigned_end"])}
    return result
