"""Browser walkthrough of planning, deadline changes, competing claims and release."""
import argparse
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from acceptance import DEFAULT, ok, running


def exercise(channel, screenshot):
    with tempfile.TemporaryDirectory() as tmp, running(Path(tmp) / "demo.sqlite3") as base, sync_playwright() as pw:
        browser = pw.chromium.launch(channel=channel)
        page = browser.new_page(viewport={"width": 1440, "height": 1050}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base)
        generate = page.get_by_role("button", name="生成排程方案")
        confirm = page.get_by_role("button", name="确认预约", exact=True)
        generate.click()
        expect(page.get_by_role("radio")).to_have_count(3)
        expect(page.get_by_role("radio").first).to_be_checked()
        expect(page.locator("#plan-body")).to_contain_text("10:00")
        page.locator(".trace summary").click()
        expect(page.locator(".trace")).to_contain_text("26")
        page.evaluate("window.scrollTo(0, 0)")
        if screenshot:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(screenshot), full_page=True, animations="disabled")

        page.get_by_label("最晚结束").select_option("11:00")
        generate.click()
        accept_later = page.get_by_role("button", name="采用建议截止时间")
        expect(accept_later).to_be_visible()
        expect(confirm).to_have_count(0)
        accept_later.click()
        expect(page.get_by_label("最晚结束")).to_have_value("12:00")
        expect(confirm).to_be_visible()

        # Another client consumes the selected resource while the first tab remains open.
        other = dict(DEFAULT, label="并行实验")
        selected = ok(base, "/api/plans", other)["options"][0]
        receipt = ok(base, "/api/reservations", dict(other, option_id=selected["id"], idempotency_key="parallel-ui"))
        with page.expect_response(lambda r: r.url.endswith("/api/reservations") and r.status == 409):
            confirm.click()
        expect(page.locator("#notice")).to_contain_text("重新")
        ok(base, "/api/reservations/" + receipt["reservation"]["id"] + "/release", {})

        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        expect(generate).to_be_enabled()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.get_by_label("任务名称").fill("窄屏预约演练")
        generate.click()
        expect(page.get_by_role("radio")).to_have_count(3)
        confirm.click()
        expect(page.locator("#notice")).to_contain_text("预约成功")
        page.get_by_role("button", name="释放预约", exact=True).click()
        page.get_by_role("button", name="确认释放", exact=True).click()
        expect(page.locator("#notice")).to_contain_text("已归还")
        expect(page.get_by_role("button", name="释放预约", exact=True)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors, errors
        browser.close()
        print("Desktop and 390px workflows passed; proposal, stale selection, reservation and release verified.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", help="Installed Chromium channel, for example chrome or msedge")
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    exercise(args.channel, args.screenshot)
