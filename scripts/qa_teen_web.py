"""Optional offline WebKit smoke test against a freshly exported Mini App."""
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import database


def main():
    from playwright.sync_api import sync_playwright
    root = Path(os.environ["QA_WEB_BUILD"]).resolve()
    os.environ["FEATURES"] += ",teen_mode=on,quota_ledger=on"
    conn = database.get_conn()
    database.init_db(conn)
    database.ensure_profile_row(conn, e.UID)
    database.update_profile(conn, e.UID, age=17, lang="en")
    base = m.serve(app)
    errors = []
    calls = []
    delivered = []

    def route(req):
        url = urlparse(req.request.url)
        if url.netloc != "local.invalid":
            return req.abort()
        if url.path == "/api/app":
            payload = req.request.post_data_json
            status, result = a.call(base, "tma " + m.init_data(e.UID), payload)
            calls.append((payload["action"], status))
            if payload["action"] == "meal_add" and payload.get("text") == "offline soup":
                delivered.append((payload.get("operation_id"), status))
                if len(delivered) == 1:
                    # Drop only the browser reply, after the real local SQL commit.
                    return req.abort()
            return req.fulfill(status=status, json=result)
        if not url.path.startswith("/app/"):
            return req.abort()
        file = (root / (unquote(url.path[5:]) or "index.html")).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            return req.abort()
        return req.fulfill(path=file)

    with sync_playwright() as pw:
        browser = pw.webkit.launch(executable_path=os.getenv("QA_WEBKIT") or None)
        context = browser.new_context(viewport={"width": 375, "height": 812},
                                      service_workers="block", locale="en-US")
        context.route("**/*", route)
        page = context.new_page()
        page.set_default_timeout(7000)
        page.on("pageerror", lambda ex: errors.append(str(ex)[:100]))
        page.add_init_script("""const noop=()=>{};
            window.Telegram={WebApp:{initData:'dummy',colorScheme:'light',ready:noop,expand:noop,
                BackButton:{show:noop,hide:noop,onClick:noop,offClick:noop}}};""")
        try:
            page.goto("https://local.invalid/app/#tgWebAppData=dummy")
            def click(label):
                page.get_by_text(label, exact=True).first.click()

            click("Energy estimate")
            click("Female")
            page.locator("input").nth(0).fill("160")
            page.locator("input").nth(1).fill("50")
            click("Active")
            click("Save and estimate")
            page.get_by_text("2248", exact=False).first.wait_for()
            print("ok WebKit form and estimate")
            click("+ 250 ml water")
            page.get_by_text("Water · 250 ml", exact=True).wait_for()
            page.locator("input").first.fill("soup")
            click("Add entry")
            page.get_by_text("Remove entry", exact=True).first.wait_for()
            page.reload()
            page.get_by_text("2248", exact=False).first.wait_for()
            page.get_by_text("Remove entry", exact=True).first.wait_for()
            assert "target weight" not in page.locator("body").inner_text().lower()
            assert not errors and not e.ERRORS
            assert all(code == 200 for _, code in calls)
            print("ok WebKit diary, water and reload")
            click("Earlier")
            page.get_by_text("No entries yet.", exact=True).wait_for()
            click("Today")
            page.get_by_text("Remove entry", exact=True).first.wait_for()
            click("Export or delete data")
            click("Back")
            page.get_by_text("Remove entry", exact=True).first.wait_for()
            assert not errors and not e.ERRORS
            print("ok history and privacy menu")
            page.locator("input").first.fill("offline soup")
            with page.expect_event("requestfailed", predicate=lambda r: r.url.endswith("/api/app")):
                click("Add entry")
            page.reload()
            page.get_by_text("Remove entry", exact=True).nth(1).wait_for()
            page.locator("input").first.fill("offline soup")
            with page.expect_response(lambda r: r.request.post_data_json.get("action") == "meal_add"
                                      if r.url.endswith("/api/app") else False):
                click("Add entry")
            assert len(delivered) == 2 and delivered[0][0] and delivered[0][0] == delivered[1][0]
            assert [status for _, status in delivered] == [200, 409]
            assert conn.execute("SELECT count(*) FROM meals WHERE user_id=%s", (e.UID,)).fetchone()[0] == 2
            assert conn.execute("SELECT sum(count) FROM usage_quota WHERE user_id=%s "
                                "AND action='meal_analysis'", (e.UID,)).fetchone()[0] == 2
            assert not errors and not e.ERRORS
            print("ok lost reply, restart and redelivery without second write or charge")
        except Exception:
            print("BAD WebKit", calls)
            raise
        finally:
            browser.close()
            conn.close()


if __name__ == "__main__":
    main()
