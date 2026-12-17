"""Wave 2A TDD tests for incremental proxy stats flush, warm quota reuse, and extended blocklist."""
from __future__ import annotations

import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import engine  # noqa: E402
import proxy  # noqa: E402


SAMPLE_QUOTA_TEXT = """Usage
Free plan
Weekly limit resets on Dec 23
19% used
Additional tokens
Never expires
0% used (1B tokens left)"""


class _StubUpstreamProxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address):
        self.echo_target = None
        super().__init__(server_address, _StubUpstreamHandler)


class _StubUpstreamHandler(socketserver.BaseRequestHandler):
    """Minimal HTTP CONNECT proxy forwarding to the local echo server."""

    def handle(self):
        head = bytearray()
        while not head.endswith(b"\r\n\r\n"):
            b = self.request.recv(1)
            if not b:
                return
            head.extend(b)
        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        # Echo back everything received until peer closes.
        self.request.settimeout(5)
        try:
            while True:
                chunk = self.request.recv(65536)
                if not chunk:
                    return
                self.request.sendall(chunk)
        except OSError:
            pass


class IncrementalProxyStatsTests(unittest.TestCase):
    def setUp(self):
        proxy.reset_proxy_traffic_stats()

    def tearDown(self):
        proxy.reset_proxy_traffic_stats()

    def test_relay_flushes_traffic_incrementally_without_double_counting(self):
        upstream = _StubUpstreamProxy(("127.0.0.1", 0))
        up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        up_thread.start()
        up_port = upstream.server_address[1]
        relay = proxy.HTTPProxyRelay({"server": f"http://127.0.0.1:{up_port}"})
        relay_port = relay.server.server_address[1]

        payload = b"X" * 90_000  # > 64 KB flush threshold
        try:
            with socket.create_connection(("127.0.0.1", relay_port), timeout=5) as sock:
                sock.sendall(
                    b"CONNECT live.example.com:443 HTTP/1.1\r\nHost: live.example.com:443\r\n\r\n"
                )
                resp = bytearray()
                while not resp.endswith(b"\r\n\r\n"):
                    resp.extend(sock.recv(1))
                self.assertIn(b"200 Connection Established", bytes(resp))

                sock.sendall(payload)
                received = bytearray()
                while len(received) < len(payload):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    received.extend(chunk)
                self.assertEqual(len(received), len(payload))

                # Must be flushed BEFORE closing the socket!
                deadline = time.monotonic() + 2.0
                mid_stats = proxy.get_proxy_traffic_stats()
                while mid_stats["total_bytes"] < 130_000 and time.monotonic() < deadline:
                    time.sleep(0.05)
                    mid_stats = proxy.get_proxy_traffic_stats()

                self.assertGreaterEqual(
                    mid_stats["total_bytes"],
                    130_000,
                    f"Expected live incremental flush before socket close, got {mid_stats}",
                )
                self.assertEqual(mid_stats["by_host"]["live.example.com"]["connects"], 1)

            # Give relay handler time to finish its finally block after socket close.
            time.sleep(0.2)
            final_stats = proxy.get_proxy_traffic_stats()
            host_entry = final_stats["by_host"]["live.example.com"]
            self.assertEqual(host_entry["connects"], 1, "connect must never be double-counted")
            # tx = CONNECT header (~70B) + 90_000B payload; rx = 200 header (39B) + 90_000B echo.
            # Must NOT be doubled (~180_000 tx / ~180_000 rx).
            self.assertGreaterEqual(host_entry["tx_bytes"], 90_000)
            self.assertLess(host_entry["tx_bytes"], 95_000)
            self.assertGreaterEqual(host_entry["rx_bytes"], 90_000)
            self.assertLess(host_entry["rx_bytes"], 95_000)
        finally:
            relay.close()
            upstream.shutdown()
            upstream.server_close()


class ExtendedBlocklistAndWarmQuotaTests(unittest.TestCase):
    def test_open_page_blocks_stripe_falco_marketing_facebook_and_autofill(self):
        with tempfile.TemporaryDirectory(prefix="muse-w2a-block-") as tmp:
            cfg = config.Config(base_dir=tmp, profile_root=tmp)
            eng = engine.MuseEngine(cfg)
            page_calls = []

            class FakeBrowser:
                def send(self, method, params=None):
                    if method == "Target.createBrowserContext":
                        return {"result": {"browserContextId": "ctx-b"}}
                    if method == "Target.createTarget":
                        return {"result": {"targetId": "tgt-b"}}
                    return {"result": {}}

            class FakePage:
                def __init__(self, ws_url, timeout=180):
                    pass

                def send(self, method, params=None):
                    page_calls.append((method, params))
                    return {"result": {}}

                def close(self):
                    pass

            eng.browser = FakeBrowser()
            with patch.object(engine, "CDP", FakePage):
                page = eng._open_page(None)
                eng.page = page
                try:
                    blocked_calls = [p for m, p in page_calls if m == "Network.setBlockedURLs"]
                    self.assertTrue(blocked_calls, "Network.setBlockedURLs was not called")
                    urls = set(blocked_calls[0].get("urls") or [])
                    for expected in (
                        "*js.stripe.com*",
                        "*m.stripe.network*",
                        "*/api/falco*",
                        "*/api/marketing/*",
                        "*www.facebook.com*",
                        "*content-autofill.googleapis.com*",
                    ):
                        self.assertIn(expected, urls)
                finally:
                    eng.close_current_page()

    def test_quota_reuses_warm_page_and_keeps_page_open_when_dialog_closes(self):
        eng = engine.MuseEngine.__new__(engine.MuseEngine)
        eng._local = threading.local()
        eng._contexts_lock = threading.Lock()
        eng._idle_sessions = {}
        eng.proxy_resolver = None
        eng.browser = object()

        ensure_calls = []
        close_calls = []
        dismiss_calls = []
        dialog_open = {"value": False}

        class WarmPage:
            def js(self, expr):
                if expr == eng._QUOTA_DIALOG_JS:
                    return SAMPLE_QUOTA_TEXT
                if expr == eng._DIALOG_OPEN_JS:
                    return dialog_open["value"]
                return '{"x": 10, "y": 20}'

            def send(self, *args, **kwargs):
                return {"result": {}}

            def close(self):
                pass

        warm_page = WarmPage()
        cookies = {"hatch_sess": "sess-a"}
        eng.page = warm_page
        eng.current_acc_id = "acc-a"
        eng._ensure_local().proxy_config = None
        eng._ensure_local().cookie_sig = eng._cookie_sig(cookies)

        def fake_ensure(c, e=None, account_id=None, use_pool=True):
            ensure_calls.append((account_id, use_pool))
            eng.page = warm_page
            eng.current_acc_id = account_id
            return warm_page

        def fake_close():
            close_calls.append(True)
            eng.page = None
            eng.current_acc_id = None

        def fake_dismiss():
            dismiss_calls.append(True)
            dialog_open["value"] = False

        eng.ensure_page = fake_ensure
        eng._close_page = fake_close
        eng._dismiss_quota_ui = fake_dismiss
        eng._click_point = lambda x, y: None

        with patch("time.sleep"):
            result = eng.quota(cookies, account_id="acc-a")

        self.assertTrue(result["found"])
        self.assertEqual(result["weekly_used_pct"], 19)
        self.assertEqual(ensure_calls, [("acc-a", True)])
        self.assertEqual(close_calls, [], "warm quota must not close a healthy page")
        self.assertTrue(dismiss_calls, "_dismiss_quota_ui must run after reading quota")
        self.assertIs(eng.page, warm_page, "warm page must remain open for pooling")

    def test_quota_falls_back_once_to_cold_page_when_warm_page_fails(self):
        eng = engine.MuseEngine.__new__(engine.MuseEngine)
        eng._local = threading.local()
        eng._contexts_lock = threading.Lock()
        eng._idle_sessions = {}
        eng.proxy_resolver = None
        eng.browser = object()

        ensure_calls = []
        close_calls = []

        class BrokenWarmPage:
            def js(self, expr):
                if expr == eng._DIALOG_OPEN_JS:
                    return False
                return None  # Settings button not found -> timeout

            def send(self, *args, **kwargs):
                return {"result": {}}

        class HealthyColdPage:
            def js(self, expr):
                if expr == eng._QUOTA_DIALOG_JS:
                    return SAMPLE_QUOTA_TEXT
                if expr == eng._DIALOG_OPEN_JS:
                    return False
                return '{"x": 5, "y": 5}'

            def send(self, *args, **kwargs):
                return {"result": {}}

        warm_page = BrokenWarmPage()
        cold_page = HealthyColdPage()
        cookies = {"hatch_sess": "sess-a"}
        eng._idle_sessions["acc-a"] = {
            "page": warm_page,
            "context_id": "ctx-warm",
            "proxy_config": None,
            "cookie_sig": eng._cookie_sig(cookies),
        }

        def fake_ensure(c, e=None, account_id=None, use_pool=True):
            ensure_calls.append((account_id, use_pool))
            eng.page = warm_page if use_pool else cold_page
            eng.current_acc_id = account_id
            return eng.page

        def fake_close():
            close_calls.append(True)
            eng.page = None
            eng.current_acc_id = None

        eng.ensure_page = fake_ensure
        eng._close_page = fake_close
        eng._dismiss_quota_ui = lambda: None
        eng._click_point = lambda x, y: None

        # Simulate fast timeout on first attempt via _quota_click raising on warm_page
        orig_click = eng._quota_click

        def fast_quota_click(expr, error, timeout=8.0):
            if eng.page is warm_page:
                raise engine.MuseGenerationError("stale warm menu")
            return orig_click(expr, error, timeout=0.2)

        eng._quota_click = fast_quota_click

        with patch("time.sleep"):
            result = eng.quota(cookies, account_id="acc-a")

        self.assertTrue(result["found"])
        self.assertEqual(ensure_calls, [("acc-a", True), ("acc-a", False)])
        self.assertEqual(len(close_calls), 1, "must close broken warm page before cold retry")
        self.assertIs(eng.page, cold_page)

        # Now verify a second failure does NOT loop infinitely and closes page.
        ensure_calls.clear()
        close_calls.clear()
        eng.page = warm_page
        eng.current_acc_id = "acc-a"
        eng._ensure_local().proxy_config = None
        eng._ensure_local().cookie_sig = eng._cookie_sig(cookies)

        def always_fail(expr, error, timeout=8.0):
            raise engine.MuseGenerationError("always fail")

        eng._quota_click = always_fail
        with patch("time.sleep"), self.assertRaises(engine.MuseGenerationError):
            eng.quota(cookies, account_id="acc-a")

        self.assertEqual(ensure_calls, [("acc-a", True), ("acc-a", False)])
        self.assertIsNone(eng.page, "failed cold retry must close page cleanly")

    def test_quota_closes_page_when_settings_dialog_refuses_to_close(self):
        eng = engine.MuseEngine.__new__(engine.MuseEngine)
        eng._local = threading.local()
        eng._contexts_lock = threading.Lock()
        eng._idle_sessions = {}
        eng.proxy_resolver = None
        eng.browser = object()

        close_calls = []

        class StuckDialogPage:
            def js(self, expr):
                if expr == eng._QUOTA_DIALOG_JS:
                    return SAMPLE_QUOTA_TEXT
                if expr == eng._DIALOG_OPEN_JS:
                    return True  # Dialog refuses to close!
                return '{"x": 1, "y": 2}'

            def send(self, *args, **kwargs):
                return {"result": {}}

        stuck = StuckDialogPage()
        cookies = {"hatch_sess": "sess-stuck"}
        eng.page = stuck
        eng.current_acc_id = "acc-s"
        eng._ensure_local().proxy_config = None
        eng._ensure_local().cookie_sig = eng._cookie_sig(cookies)
        eng.ensure_page = lambda c, e=None, account_id=None, use_pool=True: stuck
        eng._close_page = lambda: (close_calls.append(True), setattr(eng, "page", None))
        eng._dismiss_quota_ui = lambda: None
        eng._click_point = lambda x, y: None

        with patch("time.sleep"):
            result = eng.quota(cookies, account_id="acc-s")

        self.assertTrue(result["found"])
        self.assertEqual(len(close_calls), 1, "must close dirty page when dialog stays open")
        self.assertIsNone(eng.page)


class AppQuotaCookieSyncTests(unittest.TestCase):
    def test_test_account_passes_synced_cookies_to_quota_and_query_quota_syncs_rotated_cookies(self):
        import asyncio
        import atexit

        os.environ.setdefault("MUSE2API_KEY", "test-only")
        import app as muse_app

        acc_state = {
            "id": "acc-rot",
            "label": "Rot",
            "enabled": True,
            "cookies": {"hatch_sess": "old-sess"},
            "cookies_exp": {"hatch_sess": 1800000000},
            "proxy": None,
        }
        quota_cookies_seen = []
        sync_calls = []

        def fake_get_account(aid):
            if aid != "acc-rot":
                return None
            return {
                **acc_state,
                "cookies": dict(acc_state["cookies"]),
                "cookies_exp": dict(acc_state["cookies_exp"]),
            }

        def fake_sync(aid):
            sync_calls.append(aid)
            acc_state["cookies"]["hatch_sess"] = "rotated-sess"
            return 1

        def fake_quota(cookies, expires=None, account_id=None):
            quota_cookies_seen.append(dict(cookies))
            return {"found": True, "weekly_used_pct": 12}

        with patch.object(muse_app.store, "get_account", side_effect=fake_get_account), \
             patch.object(muse_app.store, "update_account", return_value=acc_state), \
             patch.object(muse_app.store, "mark", return_value=None), \
             patch.object(muse_app, "_sync_cookies", side_effect=fake_sync), \
             patch.object(muse_app.engine, "start", return_value=None), \
             patch.object(muse_app.engine, "refresh", return_value=None), \
             patch.object(muse_app.engine, "quota", side_effect=fake_quota), \
             patch.object(muse_app.engine, "park_current_page", return_value=None):
            res_test = asyncio.run(muse_app.test_account("acc-rot", None))
            self.assertTrue(res_test["ok"])
            self.assertEqual(
                quota_cookies_seen[-1]["hatch_sess"],
                "rotated-sess",
                "test_account must pass refreshed/synced cookies to engine.quota()",
            )

            sync_calls.clear()
            res_quota = asyncio.run(muse_app.query_quota("acc-rot", None))
            self.assertEqual(res_quota["weekly_used_pct"], 12)
            self.assertEqual(
                sync_calls,
                ["acc-rot"],
                "query_quota must persist rotated cookies via _sync_cookies()",
            )

        reset_resp = muse_app.admin_proxy_stats_reset(None)
        self.assertTrue(reset_resp.get("ok"))
        self.assertIn("stats", reset_resp)
        self.assertEqual(reset_resp["stats"]["total_bytes"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
