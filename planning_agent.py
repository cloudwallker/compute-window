"""Offer a deadline counterproposal after the original request has been ruled out."""

from scheduler import SLOTS, clock


def minutes(clock):
    hour, minute = map(int, clock.split(":"))
    return hour * 60 + minute


def propose(store, request):
    original = store.plan(request)
    if original["status"] == "ready":
        return original

    if original["waitlist_eligible"]:
        detail = "保持原截止时间与训练规格，在预约归还或临时维护结束后有机会排入。候补须由申请人授权。"
    else:
        detail = "保留固定任务、预置维护与团队额度，即使用户预约和临时维护都归还容量，原条件仍无解。"
    original["trace"].append({"tool": "check_waitlist_eligibility", "detail": detail})
    original["next_window"] = None
    if original["blocked_by"] == "quota":
        return original
    end_of_day = clock(SLOTS)
    if request["deadline"] == end_of_day:
        return original

    # The second read may observe newer bookings. A suggestion must still extend
    # the deadline, and adopting it starts a fresh plan under current conditions.
    expanded = store.plan({**request, "deadline": end_of_day})
    option = next(iter(expanded["options"]), None)
    delay = minutes(option["end"]) - minutes(request["deadline"]) if option else 0
    if delay > 0:
        original["next_window"] = {
            "suggested_deadline": option["end"], "extra_minutes": delay,
            "pool_name": option["pool_name"], "start": option["start"], "end": option["end"],
        }
        detail = f"保持团队、型号、卡数和时长后，最早可在 {option['end']} 完成，需延后 {delay} 分钟。"
    else:
        detail = "将截止时间放宽至调度日结束，仍未找到需要延后截止时间的替代方案。"
    original["trace"].append({"tool": "check_later_deadline", "detail": detail})
    return original
