import asyncio
import os
import logging
from contextlib import asynccontextmanager

from pyppeteer import launch

logger = logging.getLogger(__name__)

# ✅ Prefer the system Chromium installed by the Dockerfile.
SYSTEM_CHROMIUM_PATHS = [
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
]

# Chrome takes 200-300 MB while open, on a 512 MB server. It starts when a PDF
# is needed and closes after this many seconds without one (its memory goes
# back at once: it is a separate program). The next PDF takes ~1-2 s longer.
IDLE_CLOSE_SECONDS = int(os.getenv("PDF_BROWSER_IDLE_SECONDS", "120"))


def _find_system_chromium():
    for path in SYSTEM_CHROMIUM_PATHS:
        if os.path.exists(path):
            return path
    return None

class BrowserPool:
    def __init__(self):
        self.browser = None
        self.lock = asyncio.Lock()
        # One PDF at a time: two at once would double Chrome's memory.
        self.render_lock = asyncio.Lock()
        self._idle_handle = None

    @asynccontextmanager
    async def rendering(self):
        """Wrap every PDF render: one at a time, and close Chrome when idle."""
        async with self.render_lock:
            self._cancel_idle_close()
            try:
                yield
            finally:
                self._schedule_idle_close()

    def _cancel_idle_close(self):
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _schedule_idle_close(self):
        self._cancel_idle_close()
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(
            IDLE_CLOSE_SECONDS, lambda: asyncio.ensure_future(self._close_if_idle())
        )

    async def _close_if_idle(self):
        self._idle_handle = None
        if self.render_lock.locked():
            return  # a PDF is being made; it schedules the next check itself
        async with self.lock:
            if self.browser is not None:
                await self._close_browser()
                logger.info("💤 Headless Chrome closed after %ss without PDFs.", IDLE_CLOSE_SECONDS)

    async def get_browser(self, force_restart: bool = False):
        async with self.lock:
            # 1. Check if existing browser is actually connected
            if self.browser is not None and not force_restart:
                # Pyppeteer stores connection state in _connection._connected
                is_connected = getattr(
                    getattr(self.browser, '_connection', None), 
                    '_connected', 
                    False
                )
                if not is_connected:
                    logger.warning("⚠️ Browser CDP connection lost, restarting...")
                    await self._close_browser()

            # 2. Launch fresh browser if needed
            if self.browser is None or force_restart:
                logger.info("🚀 Launching Headless Chrome (Singleton)...")

                launch_kwargs = {
                    "headless": True,
                    "args": [
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-accelerated-2d-canvas",
                        "--no-first-run",
                        "--no-zygote",
                        "--disable-gpu",
                        # Memory savers: one renderer, no background extras.
                        "--renderer-process-limit=1",
                        "--in-process-gpu",
                        "--enable-features=NetworkServiceInProcess2",
                        "--disable-extensions",
                        "--disable-background-networking",
                        "--disable-default-apps",
                        "--disable-sync",
                        "--disable-translate",
                        "--mute-audio",
                        "--no-default-browser-check",
                        "--disable-features=site-per-process,TranslateUI,BackForwardCache",
                        "--js-flags=--max-old-space-size=128",
                        # ❌ REMOVED: "--single-process" (causes CDP drops on Render)
                    ],
                }

                executable = _find_system_chromium()
                if executable:
                    logger.info(f"✅ Using system Chromium at {executable}")
                    launch_kwargs["executablePath"] = executable

                try:
                    self.browser = await launch(**launch_kwargs)
                except Exception as e:
                    logger.error(f"❌ Failed to launch browser: {e}")
                    self.browser = None
                    raise

            return self.browser

    async def _close_browser(self):
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
            self.browser = None

    async def close(self):
        self._cancel_idle_close()
        await self._close_browser()
        logger.info("✅ Headless Chrome closed gracefully.")

# Global instance
browser_pool = BrowserPool()
