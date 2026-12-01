"""Use two browser sessions to enqueue, withdraw, observe a handoff and recover a lost reply."""
import argparse
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from acceptance import ok, running
from waitlist_acceptance import A100, L40S, reserve


def plan(page, label, model, start, end, gpus=4, slots=4):
    page.get_by_label("任务名称").fill(label)
    page.get_by_label("GPU 型号").select_option(model)
    page.get_by_label("最早开始").select_option(start)
    page.get_by_label("最晚结束").select_option(end)
    page.get_by_label("GPU 数量").fill(str(gpus))
    page.get_by_label("连续时长").select_option(str(slots))
    page.get_by_role("button", name="生成排程方案").click()


def apply(page, label, model, start, end):
    plan(page, label, model, start, end)
    page.get_by_role("button", name="加入候补", exact=True).click()
    expect(page.locator("#plan-body")).to_contain_text("8 GPU·时")


def drop_created_response(route):
    # The server committed successfully. Only its reply is lost.
    result = route.fetch()
    assert result.status == 201
    result.dispose()
    route.abort("failed")


def recover_after_capacity_changes(page, base, current_id):
    task = ("接续回执恢复", "L40S", "09:00", "11:00")
    apply(page, *task)
    page.route("**/api/waitlist", drop_created_response, times=1)
    page.get_by_role("button", name="授权并加入候补").click()
    expect(page.locator("#notice")).to_contain_text("重试")
    handoff, = ok(base, "/api/reservations/" + current_id + "/release", {})["promotions"]
    assert handoff["label"] == task[0]
    ok(base, "/api/reservations/" + handoff["reservation_id"] + "/release", {})
    snapshot = ok(base, "/api/board")
    # The original request would now fit again. Recovering its receipt must not rebook.
    page.reload()
    plan(page, *task)
    expect(page.get_by_role("button", name="确认预约", exact=True)).to_have_count(0)
    page.get_by_role("button", name="找回候补回执").click()
    expect(page.locator("#notice")).to_contain_text("已找回")
    assert ok(base, "/api/board") == snapshot


def recover_direct_booking(page, base):
    task = ("单卡评测回执恢复", "L40S", "12:00", "12:30", 1, 1)
    plan(page, *task)
    page.route("**/api/reservations", drop_created_response, times=1)
    page.get_by_role("button", name="确认预约", exact=True).click()
    expect(page.locator("#notice")).to_contain_text("重试")
    snapshot = ok(base, "/api/board")
    page.reload()
    plan(page, *task)
    expect(page.get_by_role("button", name="确认预约", exact=True)).to_have_count(0)
    page.get_by_role("button", name="找回预约回执").click()
    expect(page.locator("#notice")).to_contain_text("已找回")
    assert ok(base, "/api/board") == snapshot
    assert sum(row["label"] == task[0] for row in snapshot["reservations"]) == 1


def exercise(channel, screenshot):
    with tempfile.TemporaryDirectory() as tmp, running(Path(tmp) / "day.sqlite3") as base, sync_playwright() as pw:
        h1 = reserve(base, dict(A100, team_id="platform", label="视觉基线复跑"), "browser-hold-a")
        h2 = reserve(base, dict(L40S, team_id="platform", label="索引构建"), "browser-hold-l")
        browser = pw.chromium.launch(channel=channel)
        desktop = browser.new_page(viewport={"width": 1390, "height": 960})
        mobile = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True)
        errors = []
        for page in (desktop, mobile):
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)
        waitlist = desktop.locator("#waitlist-list")
        authorize = desktop.get_by_role("button", name="授权并加入候补")
        apply(desktop, "稠密模型复测", "A100", "10:00", "12:00")
        assert not ok(base, "/api/board")["waitlist"]
        authorize.click()
        expect(waitlist).to_contain_text("稠密模型复测")

        apply(mobile, "检索质量回归", "L40S", "09:00", "11:00")
        mobile.route("**/api/waitlist", drop_created_response, times=1)
        retry = mobile.get_by_role("button", name="授权并加入候补")
        retry.click()
        expect(mobile.locator("#notice")).to_contain_text("重试")
        mobile.reload()
        plan(mobile, "检索质量回归", "L40S", "09:00", "11:00")
        mobile.get_by_role("button", name="找回候补回执").click()
        expect(mobile.locator("#waitlist-list")).to_contain_text("检索质量回归")
        assert len(ok(base, "/api/board")["waitlist"]) == 2

        apply(desktop, "临时参数搜索", "L40S", "09:00", "11:00")
        authorize.click()
        cancelled = waitlist.locator("article").filter(has_text="临时参数搜索")
        cancelled.get_by_role("button", name="撤回候补").click()
        cancelled.get_by_role("button", name="确认撤回").click()
        expect(cancelled).to_contain_text("已撤回")
        holder = desktop.locator("#booking-" + h2["id"])
        holder.get_by_role("button", name="释放预约").click()
        holder.get_by_role("button", name="确认释放").click()
        expect(desktop.locator("#notice")).to_contain_text("已接续 1 项候补")
        allocated = waitlist.locator("article").filter(has_text="检索质量回归")
        expect(allocated).to_contain_text("Lumen C")
        expect(waitlist.locator("article").filter(has_text="稠密模型复测")).to_contain_text("等待中")
        if screenshot:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            desktop.locator("#waitlist").screenshot(path=str(screenshot), animations="disabled")
        allocated.get_by_role("link", name="查看预约").click()
        assert desktop.evaluate("location.hash.startsWith('#booking-')")
        mobile.reload()
        mobile.get_by_label("筛选候补状态").select_option("allocated")
        expect(mobile.locator("#waitlist-list article")).to_have_count(1)
        expect(mobile.locator("#waitlist-list")).to_contain_text("检索质量回归")
        assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert any(r["id"] == h1["id"] for r in ok(base, "/api/board")["reservations"])
        current = next(r for r in ok(base, "/api/board")["reservations"] if r["label"] == "检索质量回归")
        recover_after_capacity_changes(mobile, base, current["id"])
        recover_direct_booking(desktop, base)
        assert not errors, errors
        browser.close()
        print("Desktop and 390px handoffs passed. Lost queue and direct booking replies recovered after reload.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel")
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    exercise(args.channel, args.screenshot)
