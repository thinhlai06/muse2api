"""Offline regression tests for Tool-Videos production patches."""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TEST_HOME = tempfile.TemporaryDirectory(prefix="muse-tv-patches-")
atexit.register(_TEST_HOME.cleanup)
os.environ.setdefault("MUSE2API_HOME", _TEST_HOME.name)
os.environ.setdefault("MUSE2API_PROFILE_ROOT", _TEST_HOME.name)
os.environ.setdefault("MUSE2API_KEY", "test-only")

import app
import config
import engine


class ConfigPatchTests(unittest.TestCase):
    def test_data_dir_override_separates_data_from_base_dir(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv-cfg-") as tmp:
            tmp_path = Path(tmp).resolve()
            app_dir = tmp_path / "app"
            ext_data = tmp_path / "data_external"
            with patch.dict(
                os.environ,
                {
                    "MUSE2API_HOME": str(app_dir),
                    "MUSE2API_DATA_DIR": str(ext_data),
                },
                clear=False,
            ):
                cfg = config.Config()
            self.assertEqual(cfg.data_dir, str(ext_data.resolve()))
            self.assertEqual(cfg.accounts_file, str((ext_data / "accounts.json").resolve()))
            self.assertEqual(cfg.media_dir, str((ext_data / "media").resolve()))
            self.assertEqual(cfg.download_dir, str((ext_data / "downloads").resolve()))
            self.assertEqual(cfg.tasks_file, str((ext_data / "tasks.json").resolve()))

    def test_data_dir_defaults_under_base_dir_when_override_unset(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv-cfg-default-") as tmp:
            app_dir = Path(tmp) / "app"
            env = {k: v for k, v in os.environ.items() if k != "MUSE2API_DATA_DIR"}
            env["MUSE2API_HOME"] = str(app_dir)
            with patch.dict(os.environ, env, clear=True):
                cfg = config.Config()
            self.assertEqual(cfg.data_dir, os.path.join(str(app_dir), "data"))
            self.assertFalse(cfg.strip_ref_text)
            self.assertTrue(cfg.bypass_media_cdn)
            self.assertEqual(cfg.proxy_timezone, "America/Los_Angeles")

    def test_config_env_toggles(self):
        with patch.dict(
            os.environ,
            {
                "MUSE2API_STRIP_REF_TEXT": "1",
                "MUSE2API_BYPASS_MEDIA_CDN": "0",
                "MUSE2API_PROXY_TIMEZONE": "America/New_York",
            },
            clear=False,
        ):
            cfg = config.Config()
        self.assertTrue(cfg.strip_ref_text)
        self.assertFalse(cfg.bypass_media_cdn)
        self.assertEqual(cfg.proxy_timezone, "America/New_York")

    def test_detect_chromium_finds_64bit_windows_edge(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv-edge-") as tmp:
            fake_edge = Path(tmp) / "Edge64" / "msedge.exe"
            fake_edge.parent.mkdir(parents=True)
            fake_edge.write_bytes(b"MZ")
            env = {k: v for k, v in os.environ.items() if k != "MUSE2API_CHROMIUM"}
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(config, "_WINDOWS_BROWSER_CANDIDATES", lambda: [str(fake_edge)]), \
                 patch.object(config.shutil, "which", lambda _: None):
                self.assertEqual(config._detect_chromium(), str(fake_edge))

    def test_windows_browser_candidates_include_64bit_edge_and_localappdata(self):
        fake_local = r"C:\Users\TestUser\AppData\Local"
        with patch.dict(os.environ, {"LOCALAPPDATA": fake_local}, clear=False):
            candidates = config._WINDOWS_BROWSER_CANDIDATES()
        self.assertIn(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", candidates)
        self.assertIn(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", candidates)
        self.assertIn(r"C:\Program Files\Google\Chrome\Application\chrome.exe", candidates)
        self.assertIn(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", candidates)
        self.assertIn(
            os.path.join(fake_local, "Google", "Chrome", "Application", "chrome.exe"),
            candidates,
        )
        self.assertIn(
            os.path.join(fake_local, "Microsoft", "Edge", "Application", "msedge.exe"),
            candidates,
        )


class PromptAndMetadataPatchTests(unittest.TestCase):
    def test_build_image_prompt_preserves_product_text_by_default(self):
        req = app.ImageRequest(
            prompt="Hold GRU-XaCarb sachet in garden",
            images=["data:image/png;base64,AAAA"],
            size="9:16",
        )
        out = app.build_image_prompt(req, ["image"])
        self.assertNotIn("纯净画面要求", out)
        self.assertNotIn("去除参考图中的所有文字", out)
        self.assertIn("9:16", out)

    def test_build_image_prompt_allows_explicit_strip_reference_text(self):
        req = app.ImageRequest(
            prompt="Clean background",
            images=["data:image/png;base64,AAAA"],
            strip_reference_text=True,
        )
        out = app.build_image_prompt(req, ["image"])
        self.assertIn("纯净画面要求", out)

    def test_build_image_prompt_respects_cfg_strip_ref_text_toggle(self):
        with patch.object(app.CFG, "strip_ref_text", True):
            req_default = app.ImageRequest(
                prompt="Default follows env toggle",
                images=["data:image/png;base64,AAAA"],
            )
            self.assertIn("纯净画面要求", app.build_image_prompt(req_default, ["image"]))
            req_override_off = app.ImageRequest(
                prompt="Explicit false overrides env toggle",
                images=["data:image/png;base64,AAAA"],
                strip_reference_text=False,
            )
            self.assertNotIn("纯净画面要求", app.build_image_prompt(req_override_off, ["image"]))

    def test_fork_metadata_version_json_and_repo_slug(self):
        self.assertEqual(app.REPO_SLUG, "thinhlai06/muse2api")
        self.assertEqual(app.REPO_URL, "https://github.com/thinhlai06/muse2api")
        meta = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["version"], "1.6.15-tv.1")
        self.assertEqual(meta["repo"], "https://github.com/thinhlai06/muse2api")


class EngineProxyAndLeakGuardTests(unittest.TestCase):
    def test_chromium_args_block_quic_and_non_proxied_webrtc(self):
        eng = engine.MuseEngine(config.Config())
        args = eng._chromium_launch_args()
        self.assertIn("--disable-quic", args)
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", args)
        self.assertEqual(args[0], eng.cfg.chromium)
        self.assertEqual(args[-1], "about:blank")

    def test_proxy_bypass_list_bypasses_fbcdn_by_default_and_toggles_off(self):
        cfg_on = config.Config(bypass_media_cdn=True)
        bypass_on = engine.MuseEngine(cfg_on)._proxy_bypass_list()
        self.assertEqual(bypass_on, "<-loopback>;*.fbcdn.net;*.cdninstagram.com")
        cfg_off = config.Config(bypass_media_cdn=False)
        self.assertEqual(engine.MuseEngine(cfg_off)._proxy_bypass_list(), "<-loopback>")

    def test_open_page_applies_timezone_and_bypass_list_only_when_proxied(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv-eng-") as tmp:
            cfg = config.Config(
                base_dir=tmp,
                profile_root=tmp,
                bypass_media_cdn=True,
                proxy_timezone="America/Los_Angeles",
            )
            eng = engine.MuseEngine(cfg)

            browser_calls = []
            page_calls = []

            class FakeBrowser:
                def send(self, method, params=None):
                    browser_calls.append((method, params))
                    if method == "Target.createBrowserContext":
                        return {"result": {"browserContextId": "ctx-1"}}
                    if method == "Target.createTarget":
                        return {"result": {"targetId": "tgt-1"}}
                    return {"result": {}}

            class FakePage:
                def __init__(self, ws_url, timeout=180):
                    self.ws_url = ws_url

                def send(self, method, params=None):
                    page_calls.append((method, params))
                    return {"result": {}}

                def close(self):
                    pass

            class FakeRelay:
                def __init__(self, proxy_cfg):
                    self.url = "http://127.0.0.1:59999"

                def close(self):
                    pass

            eng.browser = FakeBrowser()
            with patch.object(engine, "CDP", FakePage), \
                 patch.object(engine, "HTTPProxyRelay", FakeRelay):
                # 1. Proxied call
                page = eng._open_page({"server": "http://127.0.0.1:8080"})
                eng.page = page
                try:
                    ctx_call = next(p for m, p in browser_calls if m == "Target.createBrowserContext")
                    self.assertEqual(ctx_call["proxyServer"], "http://127.0.0.1:59999")
                    self.assertEqual(ctx_call["proxyBypassList"], "<-loopback>;*.fbcdn.net;*.cdninstagram.com")
                    self.assertIn(
                        ("Emulation.setTimezoneOverride", {"timezoneId": "America/Los_Angeles"}),
                        page_calls,
                    )
                    self.assertIn(
                        ("Emulation.setLocaleOverride", {"locale": "en-US"}),
                        page_calls,
                    )
                    self.assertIn(
                        ("Network.setExtraHTTPHeaders", {"headers": {"Accept-Language": "en-US,en;q=0.9"}}),
                        page_calls,
                    )
                finally:
                    eng.close_current_page()

                # 2. Direct (non-proxied) call
                browser_calls.clear()
                page_calls.clear()
                page = eng._open_page(None)
                eng.page = page
                try:
                    ctx_call = next(p for m, p in browser_calls if m == "Target.createBrowserContext")
                    self.assertIsNone(ctx_call)
                    methods = [m for m, _ in page_calls]
                    self.assertNotIn("Emulation.setTimezoneOverride", methods)
                    self.assertNotIn("Emulation.setLocaleOverride", methods)
                    self.assertNotIn("Network.setExtraHTTPHeaders", methods)
                finally:
                    eng.close_current_page()

    def test_open_page_ignores_non_fatal_emulation_cdp_errors(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv-eng-err-") as tmp:
            cfg = config.Config(base_dir=tmp, profile_root=tmp, proxy_timezone="America/Chicago")
            eng = engine.MuseEngine(cfg)
            seen = []

            class FakeBrowser:
                def send(self, method, params=None):
                    if method == "Target.createBrowserContext":
                        return {"result": {"browserContextId": "ctx-err"}}
                    if method == "Target.createTarget":
                        return {"result": {"targetId": "tgt-err"}}
                    return {"result": {}}

            class StubPage:
                def __init__(self, ws_url, timeout=180):
                    pass

                def send(self, method, params=None):
                    seen.append(method)
                    if method in (
                        "Emulation.setTimezoneOverride",
                        "Emulation.setLocaleOverride",
                        "Network.setExtraHTTPHeaders",
                    ):
                        raise RuntimeError(f"unsupported stub method: {method}")
                    return {"result": {}}

                def close(self):
                    pass

            class FakeRelay:
                def __init__(self, proxy_cfg):
                    self.url = "http://127.0.0.1:59998"

                def close(self):
                    pass

            eng.browser = FakeBrowser()
            with patch.object(engine, "CDP", StubPage), \
                 patch.object(engine, "HTTPProxyRelay", FakeRelay):
                page = eng._open_page({"server": "http://127.0.0.1:8080"})
                eng.page = page
                try:
                    self.assertIsNotNone(page)
                    self.assertIn("Emulation.setTimezoneOverride", seen)
                    self.assertIn("Emulation.setLocaleOverride", seen)
                    self.assertIn("Network.setExtraHTTPHeaders", seen)
                finally:
                    eng.close_current_page()


if __name__ == "__main__":
    unittest.main(verbosity=2)
