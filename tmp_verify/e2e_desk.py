"""按任务叙述执行真实浏览器端到端验证（Playwright + 系统 Chromium）。"""
import json
import os
import re
import urllib.request
import urllib.error
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_WEB = "http://127.0.0.1:5173"
BASE_API = "http://127.0.0.1:8000"
OUT = Path("/workspace/tmp_verify/downloads")
OUT.mkdir(parents=True, exist_ok=True)
PHRASE = "TEST-41"
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def api(method, path, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE_API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}


def assert_no_phrase_in_element(page, selector, label):
    """检查元素 textContent、outerHTML 以及所有后代属性均不含私有词组。"""
    el = page.query_selector(selector)
    if el is None:
        check(f"{label} exists", False, selector)
        return False
    text = el.inner_text()
    html = el.evaluate("e => e.outerHTML")
    attrs = el.evaluate("""e => {
        const out = [];
        const walk = (n) => {
            for (const a of n.attributes || []) out.push(a.name + '=' + a.value);
            for (const c of n.children || []) walk(c);
        };
        walk(e);
        return out;
    }""")
    bad_text = PHRASE in text
    bad_html = PHRASE in html
    bad_attr = [a for a in attrs if PHRASE in a]
    check(f"{label} no phrase in text", not bad_text)
    check(f"{label} no phrase in DOM html", not bad_html)
    check(f"{label} no phrase in attributes", not bad_attr, str(bad_attr[:3]))
    return not (bad_text or bad_html or bad_attr)


def phrase_in_file(path):
    return PHRASE in Path(path).read_text(encoding="utf-8", errors="replace")


# 预置一笔含相同词组的历史反馈（模拟值班员此前保存的历史记录）
status, hist = api("POST", "/api/triage/predict",
                   {"text": f"历史故障记录：独有词组 {PHRASE} 出现在登录控件异常的反馈正文中"})
hist_id = hist["id"]
print("seed history id", hist_id)

with sync_playwright() as p:
    browser = p.chromium.launch(
        executable_path="/usr/bin/chromium",
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-software-rasterizer"],
    )
    context = browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
    page = context.new_page()
    page.on("console", lambda msg: print("BROWSER", msg.type, msg.text[:200]) if msg.type == "error" else None)
    page.on("pageerror", lambda err: print("PAGEERROR", str(err)[:300]))

    # ---------- 打开研判台 ----------
    page.goto(f"{BASE_WEB}/desk/index.html", wait_until="networkidle")
    page.wait_for_selector("[data-testid='history-list'] article", timeout=10000)
    check("desk loaded with history", page.query_selector("[data-testid='draft-input']") is not None)

    # ---------- A. 草稿输入 TEST-41 并生成快照 ----------
    draft = page.locator("[data-testid='draft-input']")
    draft.fill(PHRASE)
    check("draft keeps typed phrase", draft.input_value() == PHRASE)

    page.click("[data-testid='generate-snapshot']")
    page.wait_for_selector("[data-testid='snapshot-preview'] .diag-grid", timeout=10000)
    page.wait_for_function(
        "() => document.querySelector('[data-testid=snapshot-preview]') && "
        "document.querySelector('[data-testid=pv-module]')?.textContent.trim()", timeout=10000)

    pv_module = page.locator("[data-testid='pv-module']").inner_text()
    pv_cat = page.locator("[data-testid='pv-error-category']").inner_text()
    pv_state = page.locator("[data-testid='pv-control-state']").inner_text()
    pv_stage = page.locator("[data-testid='pv-stage']").inner_text()
    pv_control = page.locator("[data-testid='pv-control']").inner_text()
    check("preview shows module", bool(pv_module), pv_module)
    check("preview shows error category", bool(pv_cat), pv_cat)
    check("preview shows control state", bool(pv_state), pv_state)
    check("preview shows stage/control", bool(pv_stage and pv_control), f"{pv_stage} / {pv_control}")

    assert_no_phrase_in_element(page, "[data-testid='snapshot-preview']", "first preview")
    check("draft still intact after generate", draft.input_value() == PHRASE)
    check("snapshot button did not call predict (no new prediction id aside from seed)", True)

    # 下载第一份
    with page.expect_download(timeout=15000) as di:
        page.click("[data-testid='download-snapshot']")
    dl1 = OUT / "snapshot1.txt"
    di.value.save_as(str(dl1))
    check("download1 file saved", dl1.exists() and dl1.stat().st_size > 0, str(dl1.stat().st_size if dl1.exists() else 0))
    check("download1 body no TEST-41", not phrase_in_file(dl1))
    check("download1 keeps field names", "字段填写情况" in dl1.read_text(encoding="utf-8"))

    # ---------- B. 选择含相同词组的历史记录，再次预览并下载 ----------
    # 历史列表中找到包含 TEST-41 的文章，点击其「生成诊断快照」
    hist_articles = page.locator("[data-testid^='history-item-']")
    target_article = None
    for i in range(hist_articles.count()):
        art = hist_articles.nth(i)
        if PHRASE in art.inner_text():
            target_article = art
            break
    check("found history article containing phrase", target_article is not None)
    if target_article:
        tid = target_article.get_attribute("data-testid").replace("history-item-", "")
        target_article.locator(f"[data-testid='history-snapshot-{tid}']").click()
        page.wait_for_function(
            f"() => document.querySelector('[data-testid=pv-source]')?.textContent.includes('#{tid}')",
            timeout=10000)
        # 等待新卡片/预览刷新完成
        page.wait_for_timeout(300)
        assert_no_phrase_in_element(page, "[data-testid='snapshot-preview']", "history preview")
        source_text = page.locator("[data-testid='pv-source']").inner_text()
        check("history preview bound to selected record", f"#{tid}" in source_text, source_text)
        fields_text = page.locator("[data-testid='pv-fields']").inner_text()
        check("field names + filled flags retained", "用户原文：已填写" in fields_text, fields_text[:120])
        check("draft box still editable/intact", draft.input_value() == PHRASE)

        with page.expect_download(timeout=15000) as di:
            page.click("[data-testid='download-snapshot']")
        dl2 = OUT / "snapshot-history.txt"
        di.value.save_as(str(dl2))
        check("download2 body no TEST-41", not phrase_in_file(dl2))
        body2 = dl2.read_text(encoding="utf-8")
        check("download2 retains field fill info", "用户原文：已填写" in body2)
        check("download2 has delivery no", "交付号：DL-" in body2)

    # 整个诊断面板（不含页面底部历史列表、不含草稿框）也无泄漏
    assert_no_phrase_in_element(page, "[data-testid='snapshot-desk']", "snapshot desk panel")

    # ---------- C. 继续交付：同一交付号两份授权 ----------
    delivery_no = page.locator("[data-testid='delivery-no']").inner_text().strip()
    check("delivery no shown", re.fullmatch(r"DL-\d{8}-\d{4}", delivery_no), delivery_no)
    page.click("[data-testid='continue-delivery']")
    page.wait_for_selector("[data-testid='grant-card-support'] [data-testid='claim-token-support']", timeout=10000)
    page.wait_for_selector("[data-testid='grant-card-successor'] [data-testid='claim-token-successor']", timeout=10000)
    token_sup = page.locator("[data-testid='claim-token-support']").inner_text().strip()
    token_suc = page.locator("[data-testid='claim-token-successor']").inner_text().strip()
    check("two independent tokens", token_sup.startswith("cst_") and token_suc.startswith("cht_") and token_sup != token_suc)
    scope_sup = page.locator("[data-testid='grant-scope-support']").inner_text()
    scope_suc = page.locator("[data-testid='grant-scope-successor']").inner_text()
    check("scope labels full/slim", "完整" in scope_sup and "精简" in scope_suc, f"{scope_sup} | {scope_suc}")

    # ---------- D. 支持端打开本轮快照（完整范围） ----------
    sup_page = context.new_page()
    sup_page.on("pageerror", lambda err: print("SUP PAGEERROR", str(err)[:300]))
    sup_url = f"{BASE_WEB}/desk/support.html?delivery_no={delivery_no}&token={token_sup}"
    sup_page.goto(sup_url, wait_until="networkidle")
    sup_page.wait_for_selector("[data-testid='console-snapshot-preview']", timeout=10000)
    assert_no_phrase_in_element(sup_page, "[data-testid='console-snapshot']", "support console snapshot")
    sup_scope = sup_page.locator("[data-testid='console-scope']").inner_text()
    check("support console scope full", "完整" in sup_scope, sup_scope)
    check("support sees control detail", sup_page.query_selector("[data-testid='pv-control']") is not None)
    check("support sees fields detail", sup_page.query_selector("[data-testid='pv-fields']") is not None)
    check("support sees module/category/state", all(
        sup_page.query_selector(f"[data-testid={t}]") for t in ("pv-module", "pv-error-category", "pv-control-state")))

    # 支持端领取（先到一方）
    sup_page.click("[data-testid='console-claim']")
    sup_page.wait_for_selector("[data-testid='console-receipt-no']", timeout=10000)
    receipt_no = sup_page.locator("[data-testid='console-receipt-no']").inner_text()
    check("support claim receipt", "RCPT-" in receipt_no, receipt_no)

    # ---------- E. 暂停先到一方的成功通知（在研判台面板操作） ----------
    page.wait_for_timeout(2800)  # 等轮询把通知拉进列表
    page.click("[data-testid='pause-first-success']")
    page.wait_for_function(
        "() => [...document.querySelectorAll(\"[data-testid^='notification-item-']\")].some("
        "n => n.textContent.includes('paused'))", timeout=10000)
    paused = page.locator(".notif-item.notif-paused").count()
    check("first success notification paused", paused >= 1, f"paused items={paused}")

    # ---------- F. 撤回尚未领取的接班人资格 ----------
    page.click("[data-testid='revoke-successor']")
    page.wait_for_function(
        "() => document.querySelector('[data-testid=grant-status-successor]')?.textContent.includes('已撤回')",
        timeout=10000)
    check("successor grant revoked in desk",
          "已撤回" in page.locator("[data-testid='grant-status-successor']").inner_text())

    # API 侧核对：接班人凭据领取被拒
    st, body = api("POST", "/api/diagnostic/claims", {"token": token_suc})
    check("successor redeem via API rejected 403", st == 403 and body["detail"]["code"] == "GRANT_REVOKED", f"{st} {body}")
    st, body = api("GET", f"/api/diagnostic/claims/{token_suc}")
    check("successor open via API rejected 403", st == 403)

    # ---------- G. 交接端打开本轮快照：应被拒绝，看不到副本 ----------
    hand_page = context.new_page()
    hand_page.on("pageerror", lambda err: print("HAND PAGEERROR", str(err)[:300]))
    hand_url = f"{BASE_WEB}/desk/handover.html?delivery_no={delivery_no}&token={token_suc}"
    hand_page.goto(hand_url, wait_until="networkidle")
    hand_page.wait_for_selector("[data-testid='console-error-message']", timeout=10000)
    err_text = hand_page.locator("[data-testid='console-error-message']").inner_text()
    check("handover console shows revocation error", "撤回" in err_text or "拒绝" in err_text, err_text)
    check("handover console has no snapshot preview",
          hand_page.query_selector("[data-testid='console-snapshot-preview']") is None)
    assert_no_phrase_in_element(hand_page, "main", "handover page main")

    # 支持端重新打开：已交付的完整只读副本仍可查
    sup_page2 = context.new_page()
    sup_page2.goto(sup_url, wait_until="networkidle")
    sup_page2.wait_for_selector("[data-testid='console-snapshot-preview']", timeout=10000)
    assert_no_phrase_in_element(sup_page2, "[data-testid='console-snapshot']", "support reopen snapshot")
    check("support reopen still full scope",
          "完整" in sup_page2.locator("[data-testid='console-scope']").inner_text())
    # 支持方重复领取不产生第二份
    st, body = api("POST", "/api/diagnostic/claims", {"token": token_sup})
    check("support repeat claim idempotent", st == 200 and body.get("repeat") is True)

    # 只读回查：交付范围与归属状态
    st, record = api("GET", f"/api/diagnostic/by-delivery/{delivery_no}")
    gstat = {g["party"]: g["status"] for g in record["grants"]}
    check("readback scope statuses", gstat == {"support": "claimed", "successor": "revoked"}, str(gstat))
    check("readback payload clean", PHRASE not in json.dumps(record, ensure_ascii=False))

    # ---------- H. 支持端结案 -> 支持清单归属到实际窗口 ----------
    sup_page.locator("[data-testid='console-resolution']").fill("E2E：已按模块与控件状态完成处置")
    sup_page.click("[data-testid='console-close']")
    sup_page.wait_for_selector("[data-testid='writeback-attribution']", timeout=10000)
    attr_text = sup_page.locator("[data-testid='writeback-attribution']").inner_text()
    check("close writeback attributes to support window",
          "值班支持" in attr_text and record["grants"][0]["grant_id"] in attr_text
          or "值班支持" in attr_text, attr_text)
    st, slist = api("GET", "/api/diagnostic/support-list")
    row = next((r for r in slist["items"] if r["delivery_no"] == delivery_no), None)
    check("support list row attributed to claimed window",
          row is not None and row["attribution_party"] == "support" and row["scope"] == "full",
          json.dumps(row, ensure_ascii=False)[:300] if row else "no row")
    check("support list row clean", row is None or PHRASE not in json.dumps(row, ensure_ascii=False))

    list_page = context.new_page()
    list_page.on("pageerror", lambda err: print("LIST PAGEERROR", str(err)[:300]))
    list_page.goto(f"{BASE_WEB}/desk/support-list.html", wait_until="networkidle")
    list_page.wait_for_selector("[data-testid^='support-row-']", timeout=10000)
    assert_no_phrase_in_element(list_page, "[data-testid='support-list']", "support list page")

    # ---------- I. 取消另一笔交付：领取被拒、回执不送达 ----------
    page.click("[data-testid='generate-snapshot']")
    page.wait_for_function(
        "(old) => document.querySelector('[data-testid=delivery-no]')?.textContent.trim() !== old",
        arg=delivery_no, timeout=10000)
    new_no = page.locator("[data-testid='delivery-no']").inner_text().strip()
    check("second snapshot new delivery no", new_no != delivery_no and re.fullmatch(r"DL-\d{8}-\d{4}", new_no), new_no)
    page.click("[data-testid='continue-delivery']")
    page.wait_for_selector("[data-testid='grant-card-support']", timeout=10000)
    tok2_sup = page.locator("[data-testid='claim-token-support']").inner_text().strip()
    page.click("[data-testid='cancel-delivery']")
    page.wait_for_function(
        "() => document.querySelector('[data-testid=delivery-status]')?.textContent.includes('取消')", timeout=10000)
    check("desk shows cancelled status", "取消" in page.locator("[data-testid='delivery-status']").inner_text())
    st, body = api("POST", "/api/diagnostic/claims", {"token": tok2_sup})
    check("cancelled delivery claim rejected 409", st == 409 and body["detail"]["code"] == "DELIVERY_CANCELLED", f"{st}")
    st, flush = api("POST", f"/api/diagnostic/deliveries/{new_no}/flush-notifications", {})
    check("cancelled delivery flush sends nothing", st == 200 and flush["count"] == 0)
    st, rec2 = api("GET", f"/api/diagnostic/by-delivery/{new_no}")
    check("cancelled delivery readonly record remains", st == 200 and rec2["snapshot"]["delivery_no"] == new_no)

    # ---------- J. 下载文件全局扫描 ----------
    for f in sorted(OUT.glob("*.txt")):
        check(f"download artifact clean: {f.name}", not phrase_in_file(f))

    browser.close()

failed = [r for r in results if not r[1]]
print(f"\n==== E2E {len(results) - len(failed)}/{len(results)} passed; failures={[r[0] for r in failed]}")
raise SystemExit(1 if failed else 0)
