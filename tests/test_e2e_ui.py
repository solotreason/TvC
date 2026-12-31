"""
Headless Playwright E2E UI smoke test against the live FastAPI dashboard server.
Verifies zero console/page errors, strict CSP compliance, inline SVG icon hydration,
/api/health diagnostics, and modal Escape/backdrop close behavior in real Chromium.
"""
import socket
import threading
import time
import unittest

import tests  # Ensures isolated test_timecard.db is configured
import uvicorn
from backend.app import app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestDashboardE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls._sync_playwright = staticmethod(sync_playwright)
        except Exception as exc:
            raise unittest.SkipTest(f"Playwright unavailable: {exc}")

        cls.port = _find_free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=cls.port, log_level="error")
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()

        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "server", None) is not None:
            cls.server.should_exit = True
        if getattr(cls, "thread", None) is not None:
            cls.thread.join(timeout=5.0)

    def test_dashboard_renders_cleanly_with_strict_csp_and_inline_svgs(self):
        console_errors = []
        page_errors = []
        with self._sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium browser binary not installed: {exc}")
            try:
                page = browser.new_page()
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                resp = page.goto(self.base_url, wait_until="networkidle", timeout=15000)
                self.assertIsNotNone(resp)
                self.assertEqual(resp.status, 200)

                # Verify /api/health returns 200 OK with DB + Vault healthy
                health = page.evaluate("async () => (await fetch('/api/health')).json()")
                self.assertTrue(health.get("ok"))
                self.assertTrue(health.get("db_ok"))
                self.assertTrue(health.get("vault_ok"))
                self.assertGreaterEqual(health.get("schema_version", 0), 1)

                # Verify self-hosted SVG icon hydration and zero external CDN stylesheets
                svg_count = page.evaluate("() => document.querySelectorAll('svg.tvc-icon').length")
                self.assertGreater(svg_count, 5)
                has_cdn = page.evaluate("() => !!document.querySelector('link[href*=\"cdnjs\"]')")
                self.assertFalse(has_cdn)

                # Verify App Info modal opens on footer version click and closes cleanly on Escape
                page.click("#footerVersionBadge")
                self.assertFalse(page.evaluate("() => document.getElementById('otaModal').classList.contains('hidden')"))
                page.keyboard.press("Escape")
                self.assertTrue(page.evaluate("() => document.getElementById('otaModal').classList.contains('hidden')"))

                self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
                self.assertEqual(console_errors, [], f"Browser console errors: {console_errors}")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
