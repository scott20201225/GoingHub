"""Tests for 3-tier API Key pool_scope ('', 'media', 'all') in Python backend."""

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_accounts
import wb_classic_media
import wb_http_models
import wb_management_http
import wb_pool_media
import wb_pool_scope
import wb_proxy
import wb_settings


class _FakeHandler:
    def __init__(self, key_entry=None, realm=None, path="/v1/models"):
        self.key_entry = key_entry
        self.headers = {}
        if realm:
            self.headers["X-Realm"] = realm
        self.path = path
        self.command = "GET"
        self.errors = []
        self.responses = []
        self._realm_override = realm

    def _key_realm(self):
        return (self.key_entry or {}).get("realm") or ""

    def _key_pool_scope(self):
        return wb_settings.key_pool_scope(self.key_entry)

    def _key_allowed_accounts(self):
        return wb_settings.key_allowed_accounts(self.key_entry)

    def _request_realm(self, explicit=None):
        if explicit:
            return explicit
        bound = self._key_realm()
        if bound:
            return bound
        return self._realm_override

    def _media_catalog(self, realm):
        if realm == "cn":
            return [
                {"id": "hunyuan-image-alpha", "name": "Hunyuan Image Alpha", "tags": ["text-to-image"]},
                {"id": "kling-video-v3", "name": "Kling-Video-V3", "tags": ["text-to-video", "image-to-video"],
                 "videoGeneration": {"minSeconds": 3, "maxSeconds": 15, "resolutions": ["720P", "1080P"]}},
            ]
        if realm == "intl":
            return [
                {"id": "hy-image-3.5", "name": "HY-Image-3.5", "tags": ["text-to-image", "image-to-image"]},
                {"id": "kling-video-v3", "name": "Kling-Video-V3", "tags": ["text-to-video"]},
            ]
        return []

    def _json(self, code, obj):
        self.responses.append((code, obj))
        return code

    def _error(self, code, msg, err_type="error"):
        self.errors.append((code, msg, err_type))
        return code

    def _anthropic_error(self, code, msg, err_type="error"):
        self.errors.append((code, msg, err_type))
        return code


class ApiKeyPoolScopeSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_roundtrip_and_partial_preserve(self):
        saved = wb_settings.set_api_keys(self.tmp.name, [
            {"id": "k-def", "name": "Default", "key": "sk-default-1234", "realm": "cn"},
            {"id": "k-med", "name": "MediaCN", "key": "sk-media-12345", "realm": "cn", "pool_scope": "media"},
            {"id": "k-all", "name": "AllCN", "key": "sk-all-1234567", "realm": "cn", "pool_scope": "all"},
            {"id": "k-bad", "name": "Bad", "key": "sk-bad-1234567", "realm": "cn", "pool_scope": "bogus"},
        ])
        by_id = {k["id"]: k for k in saved}
        self.assertEqual(by_id["k-def"]["pool_scope"], "")
        self.assertEqual(by_id["k-med"]["pool_scope"], "media")
        self.assertEqual(by_id["k-all"]["pool_scope"], "all")
        self.assertEqual(by_id["k-bad"]["pool_scope"], "")

        reloaded = {k["id"]: k for k in wb_settings.api_keys(self.tmp.name)}
        self.assertEqual(reloaded["k-med"]["pool_scope"], "media")
        self.assertEqual(reloaded["k-all"]["pool_scope"], "all")

    def test_management_validation_and_partial_update(self):
        wb_settings.set_api_keys(self.tmp.name, [
            {"id": "k-med", "name": "MediaCN", "key": "sk-media-12345", "realm": "cn", "pool_scope": "media"},
        ])
        h = _FakeHandler()
        with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.tmp.name), \
             mock.patch.object(wb_proxy, "_realm_selectable", return_value=True), \
             mock.patch.object(wb_management_http.wb_management_settings, "apply_options",
                               side_effect=lambda app, handler, payload, reply: reply):
            # Invalid pool_scope -> 400
            err1 = wb_management_http.ManagementRoutes._apply_settings_save(
                h, {"api_keys": [{"id": "k-med", "pool_scope": "invalid"}], "deleted_api_key_ids": []})
            self.assertEqual(err1, 400)
            # media + codearts -> 400
            err2 = wb_management_http.ManagementRoutes._apply_settings_save(
                h, {"api_keys": [{"id": "k-med", "realm": "codearts", "pool_scope": "media"}], "deleted_api_key_ids": []})
            self.assertEqual(err2, 400)
            # Omitting pool_scope keeps stored 'media'
            wb_management_http.ManagementRoutes._apply_settings_save(
                h, {"api_keys": [{"id": "k-med", "name": "Renamed"}], "deleted_api_key_ids": []})
            kept = {k["id"]: k for k in wb_settings.api_keys(self.tmp.name)}["k-med"]
            self.assertEqual(kept["name"], "Renamed")
            self.assertEqual(kept["pool_scope"], "media")


class ApiKeyPoolScopeModelsAndGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_v1_models_three_tiers(self):
        chat_entries = [("deepseek-v4.1-flash", {"name": "DeepSeek-V4.1-Flash"})]
        with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", self.tmp.name), \
             mock.patch.object(wb_proxy, "CURRENT_REALM", "cn"), \
             mock.patch.object(wb_proxy, "fetch_models", return_value=chat_entries), \
             mock.patch.object(wb_proxy, "model_entry", side_effect=lambda mid, meta, r: {"id": mid, "object": "model", "realm": r}), \
             mock.patch.object(wb_proxy, "pinned_account", return_value=None), \
             mock.patch.object(wb_proxy, "catalog_meta", return_value=None), \
             mock.patch.object(wb_proxy, "alias_model_entries", side_effect=lambda d, _a: d), \
             mock.patch.object(wb_http_models, "_apply_model_selection", side_effect=lambda d, _h: d), \
             mock.patch.object(wb_http_models.wb_modelsdev, "refresh_async"), \
             mock.patch.dict(os.environ, {"WB_GO_AUTO_ROUTE": "0"}):

            # 1. Default key ('') -> chat models only, no pool_scope key
            h_def = _FakeHandler(key_entry={"id": "k0", "realm": "cn", "pool_scope": "", "models": []})
            st, body, err = wb_http_models._collect_v1_models_payload(h_def)
            self.assertEqual(st, 200)
            self.assertIsNone(err)
            self.assertEqual([m["id"] for m in body["data"]], ["deepseek-v4.1-flash"])
            self.assertNotIn("pool_scope", body)

            # 2. Media-only key ('media') on CN -> CN media models only
            h_med = _FakeHandler(key_entry={"id": "k1", "realm": "cn", "pool_scope": "media", "models": []})
            st, body, _ = wb_http_models._collect_v1_models_payload(h_med)
            self.assertEqual(st, 200)
            self.assertEqual(body["realm"], "cn")
            self.assertEqual(body["pool_scope"], "media")
            self.assertEqual([m["id"] for m in body["data"]], ["hunyuan-image-alpha", "kling-video-v3"])
            self.assertTrue(all(m.get("kind") == "media" for m in body["data"]))

            # 2b. Media-only key ('media') respects model allowlist when filter_models_by_key is enabled
            wb_settings.set_filter_models_by_key(self.tmp.name, True)
            h_med_f = _FakeHandler(key_entry={"id": "k1f", "realm": "cn", "pool_scope": "media", "models": ["kling-*"]})
            st, body, _ = wb_http_models._collect_v1_models_payload(h_med_f)
            self.assertEqual([m["id"] for m in body["data"]], ["kling-video-v3"])

            # 2c. Media-only key ('media') on Intl -> Intl media models only
            h_med_intl = _FakeHandler(key_entry={"id": "k2", "realm": "intl", "pool_scope": "media", "models": []})
            st, body, _ = wb_http_models._collect_v1_models_payload(h_med_intl)
            self.assertEqual(body["realm"], "intl")
            self.assertEqual([m["id"] for m in body["data"]], ["hy-image-3.5", "kling-video-v3"])

            # 3. All key ('all') on CN -> chat + media models merged
            h_all = _FakeHandler(key_entry={"id": "k3", "realm": "cn", "pool_scope": "all", "models": []})
            st, body, _ = wb_http_models._collect_v1_models_payload(h_all)
            self.assertEqual(st, 200)
            self.assertEqual(body["pool_scope"], "all")
            self.assertEqual(
                [m["id"] for m in body["data"]],
                ["deepseek-v4.1-flash", "hunyuan-image-alpha", "kling-video-v3"],
            )

    def test_media_pool_enforces_media_scope_even_without_global_separation(self):
        pool = wb_accounts.AccountPool(self.tmp.name, log=lambda _m: None)
        text_acct = wb_accounts.Account({
            "uid": "txt-1", "realm": "cn", "domain": "copilot.tencent.com",
            "accessToken": "a.b.c", "expiresAt": 4102444800, "poolScope": "text",
        })
        media_acct = wb_accounts.Account({
            "uid": "med-1", "realm": "cn", "domain": "copilot.tencent.com",
            "accessToken": "d.e.f", "expiresAt": 4102444800, "poolScope": "media",
        })
        pool.accounts = [text_acct]
        mp = wb_pool_media.MediaPool(pool)
        with mock.patch.object(wb_pool_scope, "separation_enabled", return_value=False):
            # Default behavior (require_media_scope=False) still sees text_acct
            self.assertEqual(mp.pick(realm="cn").uid, "txt-1")
            # Media-only key (require_media_scope=True) MUST NOT pick text_acct
            self.assertIsNone(mp.pick(realm="cn", require_media_scope=True))
            with self.assertRaises(wb_pool_scope.ScopeViolation):
                mp.require(text_acct, require_media_scope=True)
            self.assertIn("媒体号池", mp.empty_detail(realm="cn", require_media_scope=True))

            pool.accounts = [text_acct, media_acct]
            self.assertEqual(mp.pick(realm="cn", require_media_scope=True).uid, "med-1")
            self.assertEqual(mp.count_ready(realm="cn", require_media_scope=True), 1)
            mp.require(media_acct, require_media_scope=True)

    def test_media_only_key_blocks_chat_post_routes(self):
        import wb_http_dispatch

        class _DispatchStub(wb_http_dispatch.GatewayDispatch):
            def __init__(self, path):
                self.path = path
                self.command = "POST"
                self.headers = {}
                self.key_entry = {"id": "k-med", "realm": "cn", "pool_scope": "media"}
                self.errors = []

            def _authorized(self):
                return True

            def _key_ok(self):
                return True

            def _key_id(self):
                return (self.key_entry or {}).get("id")

            def _key_pool_scope(self):
                return "media"

            def _is_panel_route(self, _path):
                return False

            def _apply_pinned_route(self):
                return True

            def _error(self, code, msg, err_type="error"):
                self.errors.append((code, msg, err_type))
                return code

            def _anthropic_error(self, code, msg, err_type="error"):
                self.errors.append((code, msg, err_type))
                return code

        for route in ("/v1/chat/completions", "/v1/responses", "/v1/messages"):
            stub = _DispatchStub(route)
            with mock.patch.object(wb_proxy, "_anthropic_messages_enabled", return_value=True):
                rc = stub.do_POST()
            self.assertEqual(rc, 403, route)
            self.assertIn("媒体号池", stub.errors[0][1])


if __name__ == "__main__":
    unittest.main()
