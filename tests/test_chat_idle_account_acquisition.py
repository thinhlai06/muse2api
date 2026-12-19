"""Regression tests for busy-account avoidance and cancellation in safe_chat_stream."""
import asyncio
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

import app
from config import Config
from store import Store


def _make_store(tmp_dir: str) -> Store:
    cfg = Config()
    cfg.base_dir = tmp_dir
    cfg.data_dir_override = tmp_dir
    cfg.ensure_dirs()
    st = Store(cfg)
    st.accounts = []
    st.tasks = {}
    return st


class TestChatIdleAccountAcquisition(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = _make_store(self.tmp.name)
        self.acc_a = self.store.add_account({"hatch_sess": "sess-a"}, "Acc A")
        self.acc_b = self.store.add_account({"hatch_sess": "sess-b"}, "Acc B")
        self.pool = app.AccountPoolManager(self.store)
        self.lock = app.ConcurrencyLock(limit=2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_chat_skips_busy_video_account_and_uses_idle_account_immediately(self):
        """When Acc A is busy (e.g. generating a 190s video), chat hinted with Acc A must immediately run on idle Acc B."""
        leased_a = self.pool.acquire(account_id=self.acc_a["id"], timeout=1)
        self.assertEqual(leased_a["id"], self.acc_a["id"])
        used_accounts = []
        used_cookies = []
        bound_proxies = []

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None, reference_images=None):
            used_accounts.append(account_id)
            used_cookies.append(dict(cookies))
            yield '{"ok":true}'

        t0 = time.monotonic()
        with patch.object(app, "store", self.store), \
             patch.object(app, "ACCOUNT_POOL", self.pool), \
             patch.object(app, "GEN_LOCK", self.lock), \
             patch.object(app, "_bind_account_proxy", side_effect=lambda a: bound_proxies.append(a.get("id"))), \
             patch.object(app, "_clear_account_proxy"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies"), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "park_current_page", create=True), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            chunks = list(app.safe_chat_stream(
                self.acc_a["cookies"], "hello", None, 10, account_id=self.acc_a["id"]
            ))
        elapsed = time.monotonic() - t0

        self.assertEqual(chunks, ['{"ok":true}'])
        self.assertLess(elapsed, 1.0, f"chat blocked on busy Acc A instead of switching to idle Acc B ({elapsed:.2f}s)")
        self.assertEqual(used_accounts, [self.acc_b["id"]])
        self.assertEqual(used_cookies, [{"hatch_sess": "sess-b"}])
        self.assertEqual(bound_proxies, [self.acc_b["id"]])
        # Acc A remains busy untouched; Acc B has been cleanly released
        self.assertIn(self.acc_a["id"], self.pool.busy_accounts)
        self.assertNotIn(self.acc_b["id"], self.pool.busy_accounts)
        self.assertFalse(self.lock.locked())
        self.pool.release(self.acc_a["id"])

    def test_chat_prefers_hinted_account_when_idle(self):
        used_accounts = []

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None, reference_images=None):
            used_accounts.append(account_id)
            yield "ok"

        with patch.object(app, "store", self.store), \
             patch.object(app, "ACCOUNT_POOL", self.pool), \
             patch.object(app, "GEN_LOCK", self.lock), \
             patch.object(app, "_bind_account_proxy"), \
             patch.object(app, "_clear_account_proxy"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies"), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "park_current_page", create=True), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            out = list(app.safe_chat_stream(
                self.acc_b["cookies"], "hi", None, 5, account_id=self.acc_b["id"]
            ))
        self.assertEqual(out, ["ok"])
        self.assertEqual(used_accounts, [self.acc_b["id"]])
        self.assertFalse(self.pool.busy_accounts)
        self.assertFalse(self.lock.locked())

    def test_chat_grabs_first_account_to_finish_when_all_busy(self):
        """If both Acc A and Acc B are busy, chat hinted with Acc A must wake up as soon as Acc B finishes."""
        self.pool.acquire(account_id=self.acc_a["id"], timeout=1)
        self.pool.acquire(account_id=self.acc_b["id"], timeout=1)
        used_accounts = []

        def release_b_soon():
            time.sleep(0.08)
            self.pool.release(self.acc_b["id"])

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None, reference_images=None):
            used_accounts.append(account_id)
            yield "done"

        releaser = threading.Thread(target=release_b_soon, daemon=True)
        releaser.start()
        t0 = time.monotonic()
        with patch.object(app, "store", self.store), \
             patch.object(app, "ACCOUNT_POOL", self.pool), \
             patch.object(app, "GEN_LOCK", self.lock), \
             patch.object(app, "_bind_account_proxy"), \
             patch.object(app, "_clear_account_proxy"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies"), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "park_current_page", create=True), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            out = list(app.safe_chat_stream(
                self.acc_a["cookies"], "hi", None, 5, account_id=self.acc_a["id"]
            ))
        elapsed = time.monotonic() - t0
        releaser.join(1)

        self.assertEqual(out, ["done"])
        self.assertEqual(used_accounts, [self.acc_b["id"]])
        self.assertLess(elapsed, 1.0)
        self.pool.release(self.acc_a["id"])

    def test_acquire_aborts_promptly_on_stop_event(self):
        self.pool.acquire(account_id=self.acc_a["id"], timeout=1)
        self.pool.acquire(account_id=self.acc_b["id"], timeout=1)
        stop = threading.Event()
        threading.Timer(0.06, stop.set).start()

        t0 = time.monotonic()
        with self.assertRaises(app.MuseGenerationError):
            self.pool.acquire(preferred_id=self.acc_a["id"], rotate=False, timeout=10, stop_event=stop)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.pool.release(self.acc_a["id"])
        self.pool.release(self.acc_b["id"])

    def test_cleanup_error_still_releases_account_lease_and_gen_lock(self):
        with patch.object(app, "store", self.store), \
             patch.object(app, "ACCOUNT_POOL", self.pool), \
             patch.object(app, "GEN_LOCK", self.lock), \
             patch.object(app, "_bind_account_proxy"), \
             patch.object(app, "_clear_account_proxy"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies"), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page", side_effect=RuntimeError("close boom")), \
             patch.object(app.engine, "reset_thread"), \
             patch.object(app.engine, "chat_stream", side_effect=app.MuseGenerationError("timed out")):
            with self.assertRaises(app.MuseGenerationError):
                list(app.safe_chat_stream(
                    self.acc_a["cookies"], "hi", None, 5, account_id=self.acc_a["id"]
                ))
        self.assertFalse(self.pool.busy_accounts, "leased_id leaked after close_current_page error")
        self.assertFalse(self.lock.locked(), "GEN_LOCK leaked after close_current_page error")

    def test_chat_completions_does_not_bump_busy_account_use_count(self):
        self.pool.acquire(account_id=self.acc_a["id"], timeout=1)
        before_a_use = self.store.get_account(self.acc_a["id"])["use_count"]
        before_b_use = self.store.get_account(self.acc_b["id"])["use_count"]

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None, reference_images=None):
            yield '{"prompt":"ok"}'

        with patch.object(app, "store", self.store), \
             patch.object(app, "ACCOUNT_POOL", self.pool), \
             patch.object(app, "GEN_LOCK", self.lock), \
             patch.object(app, "_bind_account_proxy"), \
             patch.object(app, "_clear_account_proxy"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies"), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "park_current_page", create=True), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            req = app.ChatRequest(
                model="muse-spark",
                messages=[app.ChatMessage(role="user", content="hello")],
                stream=False,
            )
            res = asyncio.run(app.chat_completions(req, None, None))

        self.assertEqual(res["choices"][0]["message"]["content"], '{"prompt":"ok"}')
        self.assertEqual(self.store.get_account(self.acc_a["id"])["use_count"], before_a_use)
        self.assertEqual(self.store.get_account(self.acc_b["id"])["use_count"], before_b_use + 1)
        self.pool.release(self.acc_a["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
