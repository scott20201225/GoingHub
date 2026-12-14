"""Offline policy tests with real account types and temporary provider configs."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_accounts
import wb_codearts
import wb_deep_providers
import wb_embeddings
import wb_raccoon
import wb_settings


class DeepProviders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = tmp.name
        for mod in (wb_codearts, wb_raccoon):
            self.addCleanup(mod.invalidate_pool, directory)
            for name in ("_maybe_auto_checkin", "_ensure_token", "ensure_models"):
                guard = patch.object(mod, name, side_effect=AssertionError(name))
                guard.start()
                self.addCleanup(guard.stop)
        for name in ("socket.socket.connect", "socket.getaddrinfo", "wb_accounts.Account.refresh"):
            guard = patch(name, side_effect=AssertionError(name))
            guard.start()
            self.addCleanup(guard.stop)
        self.cfg = {"codearts": {"enabled": True}, "raccoon": {"enabled": True},
                    "embeddings": {"enabled": True, "model": "bge-m3", "max_inputs": 256}}
        wb_settings.save(directory, self.cfg)
        wb_codearts.save_auth(directory, dict(user_id="ca", cloud_dragon_token="ca-token",
            access_key_id="fixture-ak", secret_access_key="fixture-sk",
            refresh_token="never-send", expiration="2099-01-01T00:00:00Z"))
        wb_raccoon.save_auth(directory, dict(uid="rc", access_token="rc-token",
            refresh_token="never-send", expires_at=int(time.time()+600)*1000))
        self.ca = wb_codearts.pool_for(directory, trigger_auto=False).accounts[0]
        self.rc = wb_raccoon.pool_for(directory, trigger_auto=False).accounts[0]
        self.texts = [wb_accounts.Account(dict(uid=r, realm=r, accessToken="fixture-"+r,
            expiresAt=int(time.time()+600), refreshToken="never-send"),
            path=str(Path(directory, r+".json"))) for r in ("cn", "intl")]
        self.p = SimpleNamespace(ACCOUNTS_DIR=directory, wb_codearts=wb_codearts,
            wb_raccoon=wb_raccoon, wb_settings=wb_settings, wb_embeddings=wb_embeddings,
            POOL=SimpleNamespace(accounts=self.texts), restriction_hold_remaining=lambda r: 0,
            pinned_account=lambda: None, _representative_text_scope=lambda: "text",
            apply_daily_guards=Mock(), apply_reserve_credits=Mock())

    def rows(self):
        rows = wb_deep_providers.accounts(self.p)
        self.assertNotIn("never-send", json.dumps(rows))
        return {a["uid"]: a for a in rows}

    def test_snapshot(self):
        self.rc.proxy = "http://127.0.0.1:3128"
        rows = self.rows()
        self.assertEqual(set(rows), {"ca", "rc", "embeddings:cn", "embeddings:intl"})
        self.assertEqual(rows["ca"]["signing"]["secret_access_key"], "fixture-sk")
        self.assertNotIn("fixture-sk", json.dumps(rows["ca"]["headers"]))
        self.assertEqual(rows["rc"]["headers"]["Authorization"], "Bearer rc-token")
        self.assertEqual(rows["rc"]["proxy"], self.rc.proxy)
        for a in self.texts:
            row = rows["embeddings:"+a.uid]
            self.assertEqual(row["realm"], "embeddings")
            self.assertEqual(row["source_realm"], a.realm)
            self.assertEqual(row["url"], a.chat_base_url()+wb_embeddings.EMBEDDINGS_PATH)
            self.assertEqual(row["models"], ["bge-m3"])

    def test_expiry_disabled_and_restricted(self):
        self.rc.auth["expires_at"] = int(time.time()-60)*1000
        self.ca.auth.pop("secret_access_key")
        self.texts[0].expires_at = time.time()-60
        self.p.restriction_hold_remaining = lambda r: int(r == "intl")
        self.assertFalse(self.rows())

    def test_raccoon_offline_catalog(self):
        def models():
            return self.rows()["rc"]["models"]

        self.assertEqual(models(), [wb_raccoon.DEFAULT_MODEL, "sn-?*"])
        self.rc.disabled_models = ["sn-example"]
        self.assertEqual(models(), [wb_raccoon.DEFAULT_MODEL])
        self.rc.disabled_models = []
        self.rc.set_model_cooldown("sn-example", 60)
        self.assertEqual(models(), [wb_raccoon.DEFAULT_MODEL])
        self.rc.clear_model_cooldown("sn-example")
        self.rc.mark_model_unusable("sn-example", "unavailable")
        self.assertEqual(models(), [wb_raccoon.DEFAULT_MODEL])
        self.rc.mark_model_usable("sn-example")
        self.cfg["raccoon"]["include_upstream_hidden"] = False
        wb_settings.save(self.p.ACCOUNTS_DIR, self.cfg)
        self.assertEqual(models(), [wb_raccoon.DEFAULT_MODEL])
        self.rc.models = [{"id": "sn-known"}, {"id": "sn-hidden", "visible": False}]
        self.assertEqual(models(), ["sn-known"])

    def test_catalog_and_scope(self):
        self.rc.models = [{"id": mid} for mid in ("allowed", "off", wb_raccoon.IMAGE_MODEL_ID)]
        self.rc.disabled_models = ["off"]
        self.ca.models = [{"id": "glm"}, {"id": "benefit"}]
        self.ca.model_benefit["benefit"] = True
        self.texts[0].pool_scope = "media"
        self.texts[1].enabled = False
        rows = self.rows()
        self.assertEqual(set(rows), {"ca", "rc"})
        self.assertEqual(rows["ca"]["models"], ["glm"])
        self.assertEqual(rows["rc"]["models"], ["allowed"])

    def test_fail_closed(self):
        self.ca.proxy_slot = "missing"
        self.rc.auth["access_token"] = "abc\r\nInjected: true"
        self.cfg["embeddings"]["max_inputs"] = 2
        wb_settings.save(self.p.ACCOUNTS_DIR, self.cfg)
        self.assertFalse(self.rows())

    def test_collision_cooldown_and_model_patterns(self):
        self.rc.uid = self.texts[0].uid
        self.ca.cool_until = time.time()+600
        self.cfg["embeddings"]["model"] = "all*"
        wb_settings.save(self.p.ACCOUNTS_DIR, self.cfg)
        self.assertFalse(self.rows())

    def test_disabled(self):
        for cfg in self.cfg.values():
            cfg["enabled"] = False
        wb_settings.save(self.p.ACCOUNTS_DIR, self.cfg)
        self.assertFalse(self.rows())
