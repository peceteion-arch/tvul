"""Diagnostic embed. Pune fișierul lângă folderul `tvtester`, ÎNCHIDE aplicația și rulează:

    python diag.py URL_CARE_MERGE URL_CARE_NU_MERGE
"""
import asyncio
import sys

from playwright.async_api import async_playwright

from tvtester.config import BLOCKED_URL_PATTERN, MAIN_URL, PROFILE_DIR, VIEWPORT
from tvtester.sources.canale_tv import JS_OPEN_IFRAME
from tvtester.util import find_chrome

WAIT_MS = 6000
lines = []


def log(text):
    print(text)
    lines.append(text)


async def test(context, url):
    log(f"\n=== {url}")
    page = await context.new_page()

    def on_response(r):
        if r.status >= 400 or ".m3u8" in r.url or "/channel/" in r.url:
            log(f"  HTTP {r.status}  {r.url[:150]}  | referer={r.request.headers.get('referer', '-')}")

    page.on("response", on_response)
    page.on("requestfailed", lambda r: log(f"  EȘUAT {r.failure}  {r.url[:150]}"))
    page.on("console", lambda m: m.type == "error" and log(f"  CONSOLĂ {m.text[:150]}"))
    try:
        await page.goto(MAIN_URL, wait_until="domcontentloaded")
        await page.evaluate(JS_OPEN_IFRAME, ["streamTesterFrame", url])
        await page.wait_for_timeout(WAIT_MS)
        size = await page.evaluate("() => [innerWidth, innerHeight]")
        for _ in range(2):
            await page.mouse.click(size[0] / 2, size[1] / 2)
            await page.wait_for_timeout(WAIT_MS)
        for frame in page.frames[1:]:
            try:
                text = await frame.evaluate("() => document.body.innerText.slice(0, 200)")
                videos = await frame.evaluate(
                    "() => [...document.querySelectorAll('video')].map(v => "
                    "`t=${v.currentTime.toFixed(1)} ready=${v.readyState} err=${v.error?.code ?? '-'}`)")
                log(f"  FRAME {frame.url[:120]}\n     text={' '.join(text.split())!r}\n     video={videos}")
            except Exception as exc:
                log(f"  FRAME {frame.url[:120]} inaccesibil: {str(exc)[:100]}")
    except Exception as exc:
        log(f"  EROARE: {str(exc)[:300]}")
    finally:
        await page.close()


async def block(route):
    log(f"  BLOCAT DE APLICAȚIE  {route.request.url[:150]}")
    await route.abort()


async def close_popup(page):
    try:
        if await page.opener():
            await page.close()
    except Exception:
        pass


async def main(urls):
    async with async_playwright() as pw:
        options = dict(user_data_dir=str(PROFILE_DIR), headless=False, viewport=VIEWPORT,
                       args=["--autoplay-policy=no-user-gesture-required"])
        chrome = find_chrome()
        options.update({"executable_path": chrome} if chrome else {"channel": "chrome"})
        context = await pw.chromium.launch_persistent_context(**options)
        context.on("page", close_popup)
        await context.route(lambda u: BLOCKED_URL_PATTERN.search(u) is not None, block)
        for url in urls:
            await test(context, url)
        await context.close()
    with open("diag.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("\nRaport salvat în diag.txt")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1:]))
