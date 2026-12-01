"""Verify maintenance decisions, a stale preview and lost replies in two Chromium viewports."""
import argparse
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from acceptance import ok, running
from waitlist_acceptance import A100, L40S, reserve, release_path


def fill(page, pool, label, first, last, cards):
    page.locator("#maint-pool").select_option(pool)
    page.locator("#maint-name").fill(label)
    page.locator("#maint-start").select_option(first)
    page.locator("#maint-end").select_option(last)
    page.locator("#maint-gpus").fill(str(cards))
    page.get_by_role("button", name="预演维护").click()


def lose_reply(route):
    response = route.fetch()
    assert response.status in (200, 201)
    response.dispose()
    route.abort("failed")


def exercise(channel, screenshot):
    with tempfile.TemporaryDirectory() as tmp, running(Path(tmp) / "windows.sqlite3") as base, sync_playwright() as pw:
        browser = pw.chromium.launch(channel=channel)
        page = browser.new_page(viewport={"width": 1350, "height": 960})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        page.get_by_role("link", name="资源池维护").click()
        panel = page.locator("#maintenance")
        result = page.locator("#maintenance-result")
        notice = page.locator("#maintenance-notice")
        confirm = page.get_by_role("button", name="确认安排维护")
        fill(page, "atlas-a", "互联固件巡检", "10:00", "12:00", 8)
        expect(result).to_contain_text("语言模型续训")
        expect(result.get_by_role("table").locator("tbody tr")).to_have_count(4)
        expect(confirm).to_have_count(0)
        if screenshot:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            panel.screenshot(path=str(screenshot), animations="disabled")
        page.get_by_role("button", name="采用建议时段").click()
        expect(page.locator("#maint-start")).to_have_value("11:00")
        expect(page.locator("#maint-end")).to_have_value("13:00")
        expect(confirm).to_be_enabled()
        assert not ok(base, "/api/board")["maintenance_windows"]

        fill(page, "lumen-c", "光模块巡检", "09:00", "11:00", 2)
        expect(confirm).to_be_enabled()
        late = reserve(base, dict(L40S, gpus=1, label="另一班的实验"), "browser-overlap")
        with page.expect_response(lambda r: r.url.endswith("/api/maintenance") and r.status == 409):
            confirm.click()
        expect(notice).to_contain_text("重新预演")
        assert not ok(base, "/api/board")["maintenance_windows"]
        ok(base, release_path(late), {})

        page.set_viewport_size({"width": 390, "height": 844})
        fill(page, "atlas-b", "驱动版本核验", "10:00", "12:00", 4)
        expect(confirm).to_be_enabled()
        page.route("**/api/maintenance", lose_reply, times=1)
        confirm.click()
        expect(notice).to_contain_text("找回")
        page.reload()
        recover = page.get_by_role("button", name="找回维护回执")
        recover.click()
        expect(notice).to_contain_text("已找回")
        windows = ok(base, "/api/board")["maintenance_windows"]
        assert len(windows) == 1 and windows[0]["status"] == "scheduled"
        task = dict(A100, label="维护后回归", idempotency_key="browser-maint-queue")
        ok(base, "/api/waitlist", task)
        item = page.locator("#maintenance-list").get_by_text("驱动版本核验", exact=True)
        expect(item).to_be_visible()
        page.get_by_role("button", name="提前结束").click()
        page.route("**/api/maintenance/*/finish", lose_reply, times=1)
        page.get_by_role("button", name="确认结束").click()
        expect(notice).to_contain_text("找回")
        page.reload()
        recover.click()
        expect(notice).to_contain_text("维护后回归")
        expect(page.locator("#maintenance-list")).to_contain_text("已结束")
        current = ok(base, "/api/board")
        assert current["waitlist"][0]["trigger_reservation_id"] == windows[0]["id"]
        assert sum(b["label"] == task["label"] for b in current["reservations"]) == 1
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors, errors
        browser.close()
        print("Maintenance preview, stale confirmation, 390px scheduling, recovery and handoff passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel")
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    exercise(args.channel, args.screenshot)
