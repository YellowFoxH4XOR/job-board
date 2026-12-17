from __future__ import annotations

import asyncio
import os
from typing import Any, cast

BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
LAUNCH_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--disable-features=IsolateOrigins,site-per-process",
    "--no-first-run",
    "--no-default-browser-check",
)
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-IN', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
const originalQuery = window.navigator.permissions?.query;
if (originalQuery) {
  window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : originalQuery(parameters)
  );
}
"""
VERIFICATION = ("just a moment", "verify you are", "checking your browser", "access denied",
                "enable javascript and cookies")


def _engine():
    """Patchright is a stealth-patched Playwright build with the same API."""
    from patchright.async_api import async_playwright  # type: ignore[import-not-found]

    return async_playwright


def _proxy() -> dict | None:
    from . import proxies

    pool = proxies.pick("browser", 1)
    if not pool:
        return None
    url = pool[0].removeprefix("http://")
    host, _, port = url.rpartition(":")
    return {"server": f"http://{host}:{port}"}


class Renderer:
    """Render public JavaScript pages, retrying once through a proxy when a wall is hit."""

    def __init__(self):
        self.playwright = None
        self.browser = None
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(2)
        self.stats: dict[str, dict] = {}

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()

    async def _ensure(self) -> None:
        async with self.lock:
            if self.browser is not None:
                return
            engine = _engine()
            self.playwright = await engine().start()
            self.browser = await self.playwright.chromium.launch(
                headless=os.getenv("RENDER_HEADED", "") == "" ,
                args=list(LAUNCH_ARGS),
            )

    async def _context(self, proxy: dict | None):
        context = await self.browser.new_context(  # type: ignore[union-attr]
            user_agent=BROWSER_UA, locale="en-IN", timezone_id="Asia/Kolkata",
            viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": "en-IN,en;q=0.9"},
            proxy=cast(Any, proxy), ignore_https_errors=True,
        )
        await context.add_init_script(STEALTH_JS)
        return context

    async def _loaded(self, page, url: str, selector: str | None) -> str:
        from .http import BlockedError

        response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if response and response.status in {401, 403, 429}:
            raise BlockedError(f"Browser received HTTP {response.status} from {url}")
        # Verification interstitials usually clear themselves; give them up to 25s.
        for _ in range(10):
            title = (await page.title()).lower()
            if not any(marker in title for marker in VERIFICATION):
                break
            await page.wait_for_timeout(2500)
        else:
            raise BlockedError(f"Browser stuck on an access-verification page at {url}")
        try:
            if selector:
                await page.wait_for_selector(selector, state="attached", timeout=18000)
            else:
                await page.wait_for_selector('main h1, article h1, script[type="application/ld+json"]',
                                             state="attached", timeout=12000)
        except TimeoutError:
            pass
        except Exception as exc:
            if type(exc).__name__ != "TimeoutError":
                raise

        async def trim_assets(route):
            if route.request.resource_type in {"image", "media", "font"}:
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/*", trim_assets)
        body = (await page.locator("body").inner_text()).lower()[:3000]
        if any(marker in body for marker in VERIFICATION):
            raise BlockedError(f"Browser encountered human verification at {url}")
        return await page.content()

    async def render(self, url: str, *, selector: str | None = None,
                     next_selector: str | None = None, max_pages: int = 1) -> str:
        from .http import BlockedError

        await self._ensure()
        async with self.slots:
            proxy = _proxy()
            snapshots: list[str] = []
            for attempt, proxy_config in enumerate((None, proxy)):
                context = await self._context(proxy_config)
                page = await context.new_page()
                try:
                    snapshots = [await self._loaded(page, url, selector)]
                    break
                except BlockedError:
                    if attempt == 1 or proxy_config is None and proxy is None:
                        raise
                finally:
                    await context.close()
            context = await self._context(None)
            page = await context.new_page()
            try:
                limited = False
                for _ in range(max_pages - 1):
                    if not next_selector or not selector:
                        break
                    button = page.locator(next_selector).first
                    if not await button.count() or not await button.is_visible() or await button.is_disabled():
                        break
                    previous = await page.locator(selector).evaluate_all(
                        "els => els.map(e => e.href || e.textContent).join('|')")
                    await button.click(timeout=5000)
                    try:
                        await page.wait_for_function(
                            "args => Array.from(document.querySelectorAll(args.selector)).map(e => e.href || e.textContent).join('|') !== args.previous",
                            arg={"selector": selector, "previous": previous}, timeout=18000,
                        )
                    except Exception as exc:
                        if type(exc).__name__ != "TimeoutError":
                            raise
                        limited = True
                        break
                    snapshots.append(await page.content())
                if next_selector:
                    button = page.locator(next_selector).first
                    limited = limited or bool(await button.count() and await button.is_visible())
                self.stats[url] = {"pages": len(snapshots), "limited": limited}
                return "\n".join(snapshots)
            finally:
                await context.close()
