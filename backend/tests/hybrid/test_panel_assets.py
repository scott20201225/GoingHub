"""Local dashboard assembly without starting a gateway."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_panel_assets as assets


class PanelAssets(unittest.TestCase):
    def test_page(self):
        root = Path(__file__).resolve().parents[2] / "frontend"
        raw = (root / "dashboard.html").read_bytes()
        page = assets.render(raw)
        self.assertIsInstance(page, bytes)
        self.assertEqual(assets.render(raw.decode()), page.decode())
        self.assertEqual(assets.render(page), page)
        self.assertNotIn(b"<!--wb-panel:", page)
        self.assertEqual(page.count(b'id="kernelSelftest"'), 1)
        self.assertEqual(page.count(b"'/settings/gateway/selftest'"), 1)
        self.assertEqual(page.count(b'id="kernelClearUnresolved"'), 1)
        self.assertEqual(page.count(b"'/settings/gateway/clear-unresolved'"), 1)
        self.assertIn(b'data-ui-language="__WB_UI_LANGUAGE__"', page)
        self.assertRegex(page, rb'<button\b[^>]*\bid\s*=\s*["\']inkLayoutOption["\']')
        for name in ("kernel.js", "go-policies.js", "kernel.css", "kernel.html", "monitor.html",
                     "selftest.html", "selftest.css", "selftest.js", "ink.css", "ink.js"):
            self.assertIn((root / "web" / name).read_bytes(), page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for dashboard behavior tests")
    def test_ink_first_paint_is_opt_in(self):
        root = Path(__file__).resolve().parents[2] / "frontend"
        head = (root / "dashboard.html").read_text(encoding="utf8").split("</head>", 1)[0]
        script = re.search(r'<script\b[^>]*\bid\s*=\s*["\']inkPreference["\'][^>]*>(.*?)</script>',
                           head, re.DOTALL)
        self.assertIsNotNone(script, "the layout preference must run before first paint")
        harness = """
            const assert = require('node:assert/strict');
            const vm = require('node:vm');
            const source = require('node:fs').readFileSync(0, 'utf8');
            function enabled(next, saved, blocked = false) {
                const attrs = new Set();
                const page = {
                    __NEXT_UI__: next,
                    document: {documentElement: {setAttribute(name) { attrs.add(name); }}},
                    localStorage: {getItem(key) {
                        if (blocked) throw new Error('storage unavailable');
                        return key === 'wb-ink' ? saved : null;
                    }},
                };
                page.window = page;
                vm.runInNewContext(source, page);
                return attrs.has('data-ink');
            }
            assert.equal(enabled(true, null), false, 'new browser defaults to original Next UI layout');
            assert.equal(enabled(true, '0'), false, 'next layout selected');
            assert.equal(enabled(true, '1'), true, 'ink layout selected');
            assert.equal(enabled(false, '1'), false, 'classic layout takes precedence');
            assert.equal(enabled(true, '1', true), false, 'storage unavailable');
        """
        result = subprocess.run(["node", "-e", harness], input=script.group(1), encoding="utf8",
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_go_policy_save(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        import wb_management_http as http
        import wb_gateway_control as control
        import wb_settings as settings

        with tempfile.TemporaryDirectory() as tmp:
            ctl = Mock(managed_panel=True)
            ctl.reload_settings.return_value = False
            app = SimpleNamespace(ACCOUNTS_DIR=tmp, _HYBRID_CONTROL=ctl)
            handler = Mock()
            handler._json.side_effect = handler._error.side_effect = lambda code, *args: (code, args[0])
            with patch.object(http, "app", app, create=True):
                def save(payload):
                    handler._payload_or_error.return_value = payload
                    return http.ManagementRoutes._handle_settings_save(handler)
                settings.save(tmp, {"unrelated": 42})
                self.assertEqual(settings.go_options(tmp), dict.fromkeys(settings.GO_OPTIONS, False))
                for invalid in (1, "true", None, []):
                    self.assertEqual(save({"go_auto_route": invalid})[0], 400)
                self.assertEqual(save({"go_auto_trim": True, "panel_loopback_open": True})[0], 400)
                ctl.reload_settings.assert_not_called()
                code, reply = save(dict.fromkeys(settings.GO_OPTIONS, True))
                self.assertEqual(code, 200)
                self.assertTrue(reply["policy_pending"])
                ctl.reload_settings.assert_called_once()
                self.assertEqual(save({"go_auto_trim": False})[0], 200)
                self.assertEqual(settings.load(tmp), dict(dict.fromkeys(settings.GO_OPTIONS, True),
                                                          unrelated=42, go_auto_trim=False))
                metrics = control._metrics({"go_auto_trim": True, "go_auto_route": "secret"})
                self.assertTrue(metrics["go_auto_trim"])
                self.assertNotIn("go_auto_route", metrics)

    def test_review_holds_are_separate(self):
        import sqlite3
        import wb_ledger as ledger
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            with closing(sqlite3.connect(Path(tmp, ledger.NAME))) as cx, cx:
                ledger._create(cx)
                ledger._save(cx, ledger._blank())
                cx.execute("INSERT INTO extra(name) VALUES ('go_usage_review'),('hybrid_intent')")
            db = ledger.Ledger(tmp, lambda _: "")
            self.assertEqual(db.go_usage_review_count(), 1)
            self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))

    def test_clear_hybrid_unresolved(self):
        import sqlite3
        import wb_ledger as ledger
        import wb_gateway_control as control
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            with closing(sqlite3.connect(Path(tmp, ledger.NAME))) as cx, cx:
                ledger._create(cx)
                ledger._save(cx, ledger._blank())
                cx.execute("INSERT INTO extra(name) VALUES ('hybrid_unresolved'),('hybrid_intent')")
            db = ledger.Ledger(tmp, lambda _: "")
            self.assertEqual(db.clear_hybrid_unresolved(), 1)
            self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
            db.hybrid_close()
            del db
            ctl = control.GatewayControl.__new__(control.GatewayControl)
            ctl.independent = True
            ctl.native = None
            ctl.epoch = "e1"
            ctl._admin = lambda path, timeout, payload=None: {"ok": True, "epoch": "e1", "cleared": 2}
            self.assertEqual(ctl.clear_unresolved(), 2)

    def test_asset_change(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(assets, "_WEB", Path(tmp)):
            path = Path(tmp, "panel.js")
            marker = b"<!--wb-panel:panel.js-->"
            path.write_bytes(b"first")
            initial = assets.version()
            self.assertEqual(assets.render(marker), b"first")
            path.write_bytes(b"second")
            self.assertNotEqual(initial, assets.version())
            self.assertEqual(assets.render(marker), b"second")
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                assets.render(marker)

    def test_no_path_or_recursive_expansion(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(assets, "_WEB", Path(tmp)):
            raw = b"<!--wb-panel:../other.js--><!--wb-panel:/outside.css-->"
            self.assertEqual(assets.render(raw), raw)
            Path(tmp, "panel.js").write_bytes(b"<!--wb-panel:missing.js-->")
            self.assertEqual(assets.render(b"<!--wb-panel:panel.js-->"), b"<!--wb-panel:missing.js-->")
