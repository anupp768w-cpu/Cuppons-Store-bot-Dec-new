"""Playwright checks for the isolated demo, including a simulated UPI response."""

import secrets
import sys
from shutil import which

from playwright.sync_api import expect, sync_playwright


def check(browser, width, height, shots=False):
    mobile = width < 760
    page = browser.new_page(viewport=dict(width=width, height=height), has_touch=mobile, is_mobile=mobile)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(12000)
    # Isolate the five-plan carousel fixture from previous demo purchases.
    def featured(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "bestsellers":[]})
    page.route("**/w/api/products*", featured)
    def with_crypto(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "cryptobot": True})
    page.route("**/w/api/config", with_crypto)
    page.goto("http://127.0.0.1:3000/", wait_until="networkidle")
    expect(page.locator("#notice")).to_contain_text("Demo store")

    def act(name):
        page.locator('[data-act="' + name + '"]:visible').first.click()

    def send():
        page.locator("dialog form button[type=submit]").click()

    def capture(name):
        page.wait_for_timeout(450)
        assert page.evaluate("""()=> {
            const d=document.querySelector('dialog');
            return document.documentElement.scrollWidth<=innerWidth && d.scrollWidth<=d.clientWidth;
        }""")
        if shots:
            page.screenshot(path=f"/tmp/v59-{width}-{name}.png")

    capture("hero")
    page.locator(".card .save").first.click()
    expect(page.locator(".flight.saved")).to_have_count(1)
    page.locator(".add").first.click()
    expect(page.locator(".flight.cart")).to_have_count(1)
    act("wallet")
    page.locator("input[name=email]").fill(secrets.token_hex(6) + "@example.invalid")
    page.locator("dialog form button").click()
    page.locator("input[name=name]").fill("Aarav")
    page.locator("input[name=password]").fill("sample-password")
    page.locator("dialog form button").click()
    act("topUp")
    choices = page.locator("dialog .stack > button")
    expect(choices).to_have_text(["UPI", "Binance Pay", "CryptoBot · USDT"])
    boxes = [button.bounding_box() for button in choices.all()]
    assert all(a["y"] + a["height"] <= b["y"] for a, b in zip(boxes, boxes[1:]))
    capture("methods")
    act("upiAmount")
    expect(page.locator("[data-method=upi]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-method=binance]")).to_be_hidden()
    page.locator("[name=inr]").fill("250")
    send()
    qr = page.locator("dialog img.qr")
    expect(qr).to_be_visible()
    assert qr.get_attribute("src").startswith("data:image/png;base64,")
    assert not page.locator("dialog").inner_text().strip()
    assert qr.evaluate("el=>el.naturalWidth===el.naturalHeight && el.naturalWidth>250")
    capture("qr")
    with page.expect_download() as dl:
        page.locator(".qr-save").click()
    assert dl.value.suggested_filename == "UPI-QR.png"
    act("close")
    act("wallet")
    act("resume")
    expect(qr).to_be_visible()
    assert not page.locator("dialog").inner_text().strip()
    me = page.request.get("http://127.0.0.1:3000/w/api/me").json()["me"]
    page.route("**/w/api/deposit/DPW*", lambda r: r.fulfill(json={"ok": True, "status": "paid", "me": me}))
    expect(page.locator("#dialog-title")).to_have_text("Payment received")
    act("afterFunds")
    if width == 1280:
        # 5 × 10.99 USDT exceeds the 50 USDT demo balance. Re-open from checkout.
        page.locator(".balance").wait_for()
        act("close")
        page.evaluate("""localStorage.setItem('cupponsCart',JSON.stringify({"6":5}))""")
        page.reload(wait_until="networkidle")
        act("cart")
        act("checkout")
        act("fundShort")
        act("upiAmount")
        expect(page.locator("[name=inr]")).to_have_value("446")
        act("close")
        act("cart")
        act("checkout")
        act("fundShort")
    else:
        act("topUp")
    act("binanceAmount")
    expect(page.locator("[data-method=upi]")).to_be_hidden()
    if width == 1280:
        expect(page.locator("[name=usdt]")).to_have_value("5")
        page.locator("[name=usdt]").fill("10")
    expect(page.locator("[name=usdt]")).to_have_value("10")
    capture("binance")
    send()
    expect(page.locator(".transfer-card")).to_contain_text("DEMO-ONLY")
    capture("transfer")
    page.locator("[name=order_id]").fill("DEMO-ORDER-10")
    send()
    if width == 1280:
        expect(page.locator("#dialog-title")).to_have_text("Payment received")
        expect(page.locator(".pay-done")).to_contain_text("60.00 USDT")
        capture("success")
        act("afterFunds")
        expect(page.locator("#dialog-title")).to_have_text("Review checkout")
        expect(page.locator("dialog [data-act=pay]")).to_be_enabled()
    else:
        expect(page.locator(".warning")).to_contain_text("already been claimed")
    act("close")
    page.emulate_media(reduced_motion="reduce")
    page.reload(wait_until="networkidle")
    page.get_by_role("button", name="Next featured plans").click()
    assert page.locator(".rail").evaluate("el => el.scrollLeft > 0")
    running = page.evaluate(
        "document.getAnimations().map(a => [a.constructor.name,a.effect.target.tagName,a.transitionProperty,a.animationName])"
    )
    assert not running, running
    act("wallet")
    act("topUp")
    act("binanceAmount")
    page.wait_for_timeout(100)
    running = page.evaluate(
        "document.getAnimations().map(a => [a.constructor.name,a.effect.target.tagName,a.transitionProperty,a.animationName])"
    )
    assert not running, running
    assert not errors, errors
    page.close()
    print(width, "payment flows passed", flush=True)


if __name__ == "__main__":
    with sync_playwright() as pl:
        browser = pl.chromium.launch(executable_path=which("chromium"))
        for width, height in [(1280, 832), (390, 844), (320, 680)]:
            check(browser, width, height, "--shots" in sys.argv)
        browser.close()
