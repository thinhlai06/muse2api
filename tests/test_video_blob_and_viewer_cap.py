"""TDD regressions for v1.6.15-tv.5:
1. Video presentation attachment with blob: poster & no data-hatch-video-wrapper still opens viewer.
2. Viewer click JS supports sibling play button / wrapper fallback.
3. Viewer retries are capped (max 3 per poster) and fail fast on long idle stall instead of burning 600s proxy.
4. Chromium launch flags disable component updates & blocklist drops Google font/update noise.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import engine  # noqa: E402


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class VideoBlobAndViewerCapTests(unittest.TestCase):
    def test_video_presentation_blob_poster_without_wrapper_opens_viewer_and_resolves(self):
        clock = FakeClock()
        viewer_calls = []
        eng = engine.MuseEngine(SimpleNamespace(profile_dir=tempfile.gettempdir()))
        eng._scroll_bottom = lambda: None
        eng.page = SimpleNamespace(
            js=lambda _script: json.dumps({
                "cnt": 1,
                "txt": "已基于本次上传的参考图生成并验证为 720×1280、严格 9:16 竖屏、8.000 秒成品视频",
                "stop": False,
                "tail": "",
                "path": "/thread/abc",
            })
        )
        # Mirrors exact debug-no-attachment.json DOM shape: tid has video, src is blob:, no videoWrapper flag.
        eng.attachments = lambda: [{
            "tid": "hatch-chat-attachment-presentation-video",
            "hasVideo": False,
            "hasImg": True,
            "src": "blob:https://muse.ai/79aa1fa3-fe04-414e-8aa4-d9c79a8f8c6f",
            "vSrc": "",
            "iSrc": "blob:https://muse.ai/79aa1fa3-fe04-414e-8aa4-d9c79a8f8c6f",
            "w": 720,
            "h": 1280,
            "videoWrapper": False,
        }]

        def fake_open_viewer(poster_src):
            viewer_calls.append(poster_src)
            return {"src": "blob:https://muse.ai/real-mp4-video", "w": 720, "h": 1280, "dur": 8.0}

        eng._open_video_viewer = fake_open_viewer

        with patch.object(engine, "time", clock):
            result = eng._wait_attachment("", 120, "video")

        self.assertIsNotNone(result, "Must resolve real video via viewer even without data-hatch-video-wrapper")
        self.assertEqual(result.get("vSrc"), "blob:https://muse.ai/real-mp4-video")
        self.assertEqual(viewer_calls, ["blob:https://muse.ai/79aa1fa3-fe04-414e-8aa4-d9c79a8f8c6f"])

    def test_failed_viewer_attempts_are_capped_and_bail_out_before_600s(self):
        clock = FakeClock()
        viewer_calls = []
        eng = engine.MuseEngine(SimpleNamespace(profile_dir=tempfile.gettempdir()))
        eng._scroll_bottom = lambda: None
        eng.page = SimpleNamespace(
            js=lambda _script: json.dumps({
                "cnt": 1,
                "txt": "已基于本次上传的参考图生成并验证为 720×1280、严格 9:16 竖屏、8.000 秒成品视频",
                "stop": False,
                "tail": "",
                "path": "/thread/stalled",
            })
        )
        eng.attachments = lambda: [{
            "tid": "hatch-chat-attachment-presentation-video",
            "hasVideo": False,
            "hasImg": True,
            "src": "blob:https://muse.ai/stalled-poster",
            "vSrc": "",
            "w": 720,
            "h": 1280,
            "videoWrapper": True,
        }]

        def failing_viewer(poster_src):
            viewer_calls.append((poster_src, round(clock.now, 1)))
            clock.sleep(5.0)
            return None

        eng._open_video_viewer = failing_viewer

        with patch.object(engine, "time", clock):
            with self.assertRaises(engine.MuseGenerationError) as ctx:
                eng._wait_attachment("", 600, "video")

        self.assertLessEqual(len(viewer_calls), 3, f"Expected <= 3 viewer retries, got {len(viewer_calls)}")
        self.assertLess(clock.now, 240.0, f"Must fail fast well before 600s proxy burn, waited {clock.now}s")
        self.assertIn("查看器", str(ctx.exception))

    def test_open_video_viewer_js_clicks_sibling_play_button_when_img_not_inside_button(self):
        expr = engine.MuseEngine._OPEN_VIDEO_VIEWER_JS % json.dumps("blob:https://muse.ai/poster-1")
        script = f"""
        let clicked = null;
        const playBtn = {{
          disabled: false,
          getAttribute: () => null,
          click: () => {{ clicked = 'playBtn'; }},
        }};
        const box = {{
          contains: (el) => el === playBtn || el === img,
          querySelector: (sel) => sel.includes('button') ? playBtn : null,
          click: () => {{ clicked = 'box'; }},
          getAttribute: () => null,
        }};
        const img = {{
          currentSrc: 'blob:https://muse.ai/poster-1',
          src: 'blob:https://muse.ai/poster-1',
          closest: (sel) => sel.includes('hatch-chat-attachment-presentation-') ? box : null,
        }};
        const document = {{
          querySelectorAll: (sel) => sel === 'img' ? [img] : [],
        }};
        const out = {expr};
        console.log(JSON.stringify({{ out, clicked }}));
        """
        raw = subprocess.check_output(["node", "-e", script], text=True).strip()
        data = json.loads(raw)
        self.assertEqual(data["out"], "clicked")
        self.assertEqual(data["clicked"], "playBtn")

    def test_chromium_launch_args_and_blocklist_save_proxy_overhead(self):
        with tempfile.TemporaryDirectory(prefix="muse-tv5-") as tmp:
            cfg = config.Config(base_dir=tmp, profile_root=tmp)
            eng = engine.MuseEngine(cfg)
            launch_args = eng._chromium_launch_args()
            self.assertIn("--disable-component-update", launch_args)

            page_calls = []

            class FakeBrowser:
                def send(self, method, params=None):
                    if method == "Target.createBrowserContext":
                        return {"result": {"browserContextId": "ctx-tv5"}}
                    if method == "Target.createTarget":
                        return {"result": {"targetId": "tgt-tv5"}}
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
                    urls = set(blocked_calls[0].get("urls") or [])
                    self.assertIn("*update.googleapis.com*", urls)
                    self.assertIn("*fonts.googleapis.com*", urls)
                    self.assertIn("*fonts.gstatic.com*", urls)
                    self.assertIn("*fbthirdpartypixel.com*", urls)
                    self.assertIn("*analytics.tiktok.com*", urls)
                    self.assertIn("*tiktok.com/i18n/pixel*", urls)
                finally:
                    eng.close_current_page()

    def test_warmup_browser_disabled_by_default_and_parks_page_when_opted_in(self):
        import app

        start_calls = []
        ensure_calls = []
        parked_ids = []
        closed_calls = []
        released_ids = []
        fake_acc = {"id": "acc-warm-1", "label": "Warm", "cookies": {"hatch_sess": "s1"}}

        with patch.object(app.CFG, "warmup_browser", False), \
             patch.object(app.engine, "start", side_effect=lambda: start_calls.append(1)), \
             patch.object(app.ACCOUNT_POOL, "acquire", side_effect=AssertionError("must not acquire when disabled")):
            app._warmup_browser_sync()
        self.assertEqual(start_calls, [])

        with patch.object(app.CFG, "warmup_browser", True), \
             patch.object(app.ACCOUNT_POOL, "acquire", return_value=fake_acc), \
             patch.object(app.ACCOUNT_POOL, "release", side_effect=lambda aid: released_ids.append(aid)), \
             patch.object(app, "_renew_and_persist", return_value=fake_acc), \
             patch.object(app.engine, "start", side_effect=lambda: start_calls.append(1)), \
             patch.object(app.engine, "ensure_page", side_effect=lambda *a, **kw: ensure_calls.append(kw.get("account_id"))), \
             patch.object(app.engine, "park_current_page", side_effect=lambda aid: parked_ids.append(aid)), \
             patch.object(app.engine, "close_current_page", side_effect=lambda: closed_calls.append(1)):
            app._warmup_browser_sync()

        self.assertEqual(len(start_calls), 1)
        self.assertEqual(ensure_calls, ["acc-warm-1"])
        self.assertEqual(parked_ids, ["acc-warm-1"])
        self.assertEqual(closed_calls, [])
        self.assertEqual(released_ids, ["acc-warm-1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
