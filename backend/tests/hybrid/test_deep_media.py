"""M11 offline account policy, no installed accounts or remote catalogue."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_deep_media as media


class MediaPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, WB_POOL_SCOPE="", WB_POOL_SEPARATION="0")
        env.start()
        self.addCleanup(env.stop)
        self.settings = Path(tmp.name) / "settings.json"
        self.settings.write_text("{}", encoding="utf8")
        self.payload = {"data": {"models": [
            {"id": "img", "tags": ["text-to-image"]},
            {"id": "vid", "tags": ["image-to-video"]},
            {"id": "*", "tags": ["image-to-image"]},
            {"id": "chat", "tags": ["craft"]}]}}
        self.proxy = SimpleNamespace(
            ACCOUNTS_DIR=tmp.name, _catalog_raw={"cn": self.payload},
            read_catalog_dump=Mock(return_value=None), restriction_hold_remaining=lambda r: 0,
            media_image_cost_hint=lambda m: 6, media_cost_hint=lambda *args: 130,
            media_budget_ok=lambda *args, **kwargs: (True, ""))
        self.account = SimpleNamespace(
            enabled=True, realm="cn", pool_scope="text", expires_at=time.time()+600,
            ready=Mock(return_value=True), headers=Mock(return_value={"X-Product": "SaaS"}))

    def test_catalog_and_no_refresh(self):
        flags, models, headers = media.snapshot(self.proxy, self.account)
        self.assertEqual(flags, dict(image=True, video=True, tts=False, asr=False))
        self.assertCountEqual(models, ["img", "vid", "image", "video"])
        self.assertEqual(headers, {"X-Product": "SaaS"})
        self.proxy.read_catalog_dump.assert_not_called()
        self.assertTrue(all(c.kwargs["refresh"] is False for c in self.account.ready.mock_calls))

    def test_per_account_route_map(self):
        routes = {"chat": ["chat-only"]}
        self.account.ready.side_effect = lambda model, refresh: model != "video"
        _, models, _ = media.snapshot(self.proxy, self.account, routes=routes)
        self.assertEqual(routes, {"chat": ["chat-only"], "image": ["img", "image"],
                                  "video": ["vid"]})
        self.assertCountEqual(models, ["img", "image", "vid"])

    def test_budget_snapshot(self):
        self.account.uid = "one"
        self.account.credits = {"remain": 100}
        self.account.daily_credit_limit = 120
        self.account.daily_credits_today = 60
        self.proxy.media_reserve = lambda a, name: 50 if name == "vid" else 15
        self.proxy.media_price_per_second = lambda model, res, with_reference, audio: (
            (10 if with_reference else 5) + int(audio) if res else None)
        self.payload["data"]["models"][1]["videoGeneration"] = {
            "resolutions": ["720p"], "defaultSeconds": 5, "minSeconds": 2,
            "audioMode": "always-on"}
        self.proxy.media_budget_ok = lambda a, cost, model: (cost <= 50, "")
        budgets = {}
        flags, _, _ = media.snapshot(self.proxy, self.account, budgets=budgets)
        self.assertTrue(flags["video"])
        self.assertEqual(budgets["one"]["img"]["available"], 60)
        self.assertEqual(budgets["one"]["img"]["image"], 6)
        self.assertEqual(budgets["one"]["img"]["perMinute"], 6)
        video = budgets["one"]["vid"]
        self.assertEqual(video["available"], 50)
        self.assertEqual(video["rates"]["720p"], [5, 6, 10, 11])
        self.assertEqual(video["rates"][""], [media.wb_media.COST_VIDEO_PER_SECOND_CEILING]*4)
        self.assertEqual(video["generation"]["audioMode"], "always-on")
        json.dumps(budgets, allow_nan=False)

    def test_pool_and_audio_switches(self):
        os.environ["WB_POOL_SEPARATION"] = "1"
        self.settings.write_text(json.dumps({"tts_enabled": True, "asr_enabled": True}))
        self.account.ready.side_effect = lambda model, refresh: model != "hunyuan-asr"
        flags, models, headers = media.snapshot(self.proxy, self.account)
        self.assertEqual(flags, dict(image=False, video=False, tts=True, asr=False))
        self.assertCountEqual(models, ["tts", "tts-1", media.wb_audio.TTS_DEFAULT_MODEL])
        self.assertFalse(headers)
        self.account.pool_scope = "media"
        flags, _, _ = media.snapshot(self.proxy, self.account)
        self.assertEqual(flags, dict(image=True, video=True, tts=False, asr=False))
        os.environ["WB_POOL_SCOPE"] = "text"
        self.assertFalse(any(media.snapshot(self.proxy, self.account)[0].values()))

    def test_disk_fallback_and_denials(self):
        self.proxy._catalog_raw.clear()
        self.assertEqual(media.snapshot(self.proxy, self.account)[1], [])
        self.proxy.read_catalog_dump.return_value = self.payload
        self.proxy.media_budget_ok = lambda a, cost, model: (cost < 100, "")
        self.assertCountEqual(media.snapshot(self.proxy, self.account)[1], ["img", "image"])
        self.account.ready.return_value = False
        self.assertEqual(media.snapshot(self.proxy, self.account)[1], [])
        self.account.ready.return_value = True
        self.account.expires_at = 1
        self.assertEqual(media.snapshot(self.proxy, self.account)[1], [])


if __name__ == "__main__":
    unittest.main()
