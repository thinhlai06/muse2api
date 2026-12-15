"""Offline regression tests for Tool-Videos production patches."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
