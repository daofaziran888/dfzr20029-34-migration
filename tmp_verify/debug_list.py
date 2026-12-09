from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium",
                          args=["--no-sandbox", "--disable-dev-shm-usage"])
    pg = b.new_page()
    pg.on("console", lambda m: print("CONSOLE", m.type, m.text[:300]))
    pg.on("pageerror", lambda e: print("PAGEERROR", str(e)[:500]))
    resp = pg.goto("http://127.0.0.1:5173/desk/support-list.html", wait_until="networkidle")
    print("status", resp.status)
    pg.wait_for_timeout(2000)
    print("list html len", len(pg.locator("#support-list").inner_html()))
    print("status text", pg.locator("#list-status").inner_text())
    print("rows", pg.locator("[data-testid='support-row']").count())
    print(pg.locator("#support-list").inner_text()[:500])
    # 直接在页面里 fetch 看结果
    print("fetch via page:", pg.evaluate("""async () => {
        const r = await fetch('/api/diagnostic/support-list');
        const t = await r.text();
        return r.status + ' ' + t.slice(0, 200);
    }"""))
    b.close()
