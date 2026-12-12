"""Half-hour capacity planning over a single published scheduling day."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass


DAY = "2026-12-07"
OPEN_HOUR = 8
SLOTS = 24
MODELS = {"A100", "L40S"}


class DomainError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def clock(slot):
    return f"{OPEN_HOUR + slot // 2:02d}:{30 * (slot % 2):02d}"


def slot_at(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:(?:00|30)", value):
        raise DomainError(400, "时间须用 HH:MM 表示，并对齐半小时。")
    hour, minute = map(int, value.split(":"))
    slot = 2 * (hour - OPEN_HOUR) + minute // 30
    if not 0 <= slot <= SLOTS:
        raise DomainError(400, "预约时间应在 08:00 至 20:00 之间。")
    return slot


def text_field(payload, key, title, max_length):
    value = payload.get(key)
    if isinstance(value, str):
        value = value.strip()
    if not isinstance(value, str) or not value or len(value) > max_length or not value.isprintable():
        raise DomainError(400, f"{title}须为 1 至 {max_length} 个可显示字符。")
    return value


def positive_integer(payload, key, title, upper):
    value = payload.get(key)
    if type(value) is not int or not 1 <= value <= upper:
        raise DomainError(400, f"{title}须为 1 至 {upper} 之间的整数。")
    return value


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Request:
    team_id: str
    label: str
    model: str
    gpus: int
    duration_slots: int
    earliest: int
    deadline: int

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict):
            raise DomainError(400, "请求体须为 JSON 对象。")
        team = text_field(payload, "team_id", "团队标识", 64)
        label = text_field(payload, "label", "任务名", 100)
        model = text_field(payload, "model", "GPU 型号", 16).upper()
        if model not in MODELS:
            raise DomainError(400, "支持的 GPU 型号为 A100 和 L40S。")
        earliest = slot_at(payload.get("earliest"))
        deadline = slot_at(payload.get("deadline"))
        if deadline <= earliest:
            raise DomainError(400, "截止时间须晚于最早开始时间。")
        return cls(team, label, model, positive_integer(payload, "gpus", "卡数", 1024),
                   positive_integer(payload, "duration_slots", "半小时时段数", SLOTS),
                   earliest, deadline)


def ranked_windows(request, pools, booked):
    """Return every valid window, including previously offered choices outside today's top three."""
    options = []
    inspected = 0
    request_hash = digest([DAY, asdict(request)])
    by_pool = {}
    for booking in booked:
        by_pool.setdefault(booking["pool_id"], []).append(booking)
    for pool in pools:
        if pool["model"] != request.model:
            continue
        free = [pool["capacity"]] * SLOTS
        for booking in by_pool.get(pool["id"], ()):
            for slot in range(booking["start_slot"], booking["end_slot"]):
                free[slot] -= booking["gpus"]
        for start in range(request.earliest, request.deadline - request.duration_slots + 1):
            end = start + request.duration_slots
            minimum = min(free[start:end])
            remaining = minimum - request.gpus
            inspected += 1
            if remaining >= 0:
                options.append({
                    "id": digest([request_hash, pool["id"], start]),
                    "pool_id": pool["id"], "pool_name": pool["name"],
                    "start": clock(start), "end": clock(end),
                    "gpus": request.gpus, "remaining_gpus": remaining,
                    "bottleneck_start": clock(free.index(minimum, start, end)),
                })
    options.sort(key=lambda opt: (opt["end"], opt["remaining_gpus"], opt["pool_id"]))
    return options, inspected
