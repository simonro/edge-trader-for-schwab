"""Retake the README screenshots from the DEMO server (invented data, never a real account).

    python -m companion --demo          (in another terminal; COMPANION_PORT=8791 recommended)
    python scripts/capture_screenshots.py [port]

Writes docs/screenshot-*.png. Open every image afterwards and check it shows the right content.
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parents[1] / "docs"
PORT = sys.argv[1] if len(sys.argv) > 1 else "8770"
BASE = f"http://127.0.0.1:{PORT}"


def ticket_shot(page, name: str) -> None:
    """The ticket panel cut below its last visible content (the panel itself runs to the page bottom)."""
    from PIL import Image
    page.evaluate("window.scrollTo(0, 0)")
    page.locator("#ticket").screenshot(path=str(OUT / name))
    used = page.evaluate("""() => { const t = document.querySelector('#ticket'), top = t.getBoundingClientRect().top;
        let b = 0; for (const e of t.querySelectorAll('*')) { const r = e.getBoundingClientRect();
          if (r.height && r.width && getComputedStyle(e).visibility !== 'hidden' && (e.textContent.trim() || e.matches('input,button')))
            b = Math.max(b, r.bottom - top); } return b; }""")
    img = Image.open(OUT / name)
    img.crop((0, 0, img.width, min(img.height, round((used + 16) * 2)))).save(OUT / name)


def main():
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1680, "height": 1080}, device_scale_factor=2)
        page.goto(BASE, wait_until="load")
        page.wait_for_selector(".li[data-sel='NVDA']", timeout=20000)
        page.wait_for_timeout(2000)
        page.click(".li[data-sel='NVDA']")          # the newest trade is focused by default; show NVDA
        page.wait_for_timeout(1500)
        page.screenshot(path=str(OUT / "screenshot-dashboard.png"))
        # The chart of the selected position (NVDA): candles, VWAP, entry / stop / target lines
        page.locator("#charts-main").screenshot(path=str(OUT / "screenshot-chart.png"))
        # The "Get live quotes" window from the Quotes chip
        page.click("#live-chip [data-lq='open']")
        page.wait_for_selector("#live-modal .lm", timeout=10000)
        page.wait_for_timeout(800)
        page.locator("#live-modal .lm").screenshot(path=str(OUT / "screenshot-live-quotes.png"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
        # The bar and the Stop / Target / Partial / Add cards of the selected position (NVDA)
        page.locator("#workspace .cw-body").screenshot(path=str(OUT / "screenshot-workbench.png"))
        # The other layout, Cockpit, in its own browser context
        c = browser.new_page(viewport={"width": 1680, "height": 1080}, device_scale_factor=2)
        c.add_init_script("try { localStorage.setItem('layoutOne', '0') } catch (e) {}")
        c.goto(BASE, wait_until="load")
        c.wait_for_selector(".li[data-sel='NVDA']", timeout=20000)
        c.wait_for_timeout(1500)
        c.click(".li[data-sel='NVDA']")
        c.wait_for_timeout(1500)
        c.screenshot(path=str(OUT / "screenshot-cockpit.png"))
        c.close()
        # A filled ticket on the invented SPY quote: what will be sent, cropped to the ticket's content
        page.fill("#t-sym", "SPY")
        page.press("#t-sym", "Tab")
        page.wait_for_timeout(1200)
        page.fill("#t-stop", "596.20")
        page.press("#t-stop", "Tab")
        page.click("#ticket button[data-v='500']:visible")
        page.wait_for_timeout(2500)
        ticket_shot(page, "screenshot-ticket.png")
        page.fill("#t-sym", "")
        page.fill("#t-stop", "")
        page.wait_for_timeout(500)
        # The spread ticket on the invented AAPL chain: a 225/220 bull put spread about a week out
        page.click("#t-asset [data-v='SPREAD']")
        page.fill("#sp-und", "AAPL")
        page.press("#sp-und", "Enter")
        page.wait_for_selector("#sp-exp [data-exp]", timeout=10000)
        page.locator("#sp-exp [data-exp]").nth(4).click()
        page.wait_for_selector("#sp-chain tr.row[data-sym$='P00225000']", timeout=10000)
        page.click("#sp-chain tr.row[data-sym$='P00225000']")
        page.wait_for_timeout(800)
        page.locator("#sp-width button").nth(1).click()
        page.wait_for_selector("#sp-why div", timeout=10000)
        page.wait_for_timeout(1500)
        ticket_shot(page, "screenshot-spread-ticket.png")
        # The floating Manage window view
        m = browser.new_page(viewport={"width": 560, "height": 620}, device_scale_factor=2)
        m.goto(BASE + "/?view=manage", wait_until="load")
        m.wait_for_timeout(2500)
        m.screenshot(path=str(OUT / "screenshot-manage-window.png"))
        # The Pad window in its Matrix layout, NVDA picked
        p = browser.new_page(viewport={"width": 1180, "height": 780}, device_scale_factor=2)
        p.add_init_script("try { localStorage.setItem('padTheme', 'x') } catch (e) {}")
        p.goto(BASE + "/?view=pad", wait_until="load")
        p.wait_for_timeout(2500)
        p.fill("#pad-sym", "NVDA")
        p.press("#pad-sym", "Enter")
        p.wait_for_timeout(800)
        p.click("[data-padpick='NVDA']")
        p.wait_for_timeout(2000)
        p.screenshot(path=str(OUT / "screenshot-pad.png"))
        browser.close()
    for p in sorted(OUT.glob("screenshot-*.png")):
        print("wrote", p)


if __name__ == "__main__":
    main()
