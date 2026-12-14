"""Local dashboard assembly without starting a gateway."""
from pathlib import Path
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
        self.assertIn(b'data-ui-language="__WB_UI_LANGUAGE__"', page)
        for name in ("kernel.js", "kernel.css", "kernel.html", "monitor.html",
                     "selftest.html", "selftest.css", "selftest.js"):
            self.assertIn((root / "web" / name).read_bytes(), page)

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
