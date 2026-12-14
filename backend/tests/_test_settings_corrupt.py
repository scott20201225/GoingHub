# -*- coding: utf-8 -*-
"""Regression tests for Issue #62: settings.json BOM, corruption preservation & fail-closed password check.

Verifies:
1. UTF-8 BOM (e.g. written by Windows Notepad) parses cleanly without error.
2. Invalid JSON or non-dict JSON creates exactly one .corrupt-<timestamp> backup
   for that file state, sets settings_load_error(), returns panel_password_is_default()
   == False, and makes verify_panel_password(..., "admin") raise SettingsCorrupt.
3. All write paths (save, set_api_key, set_panel_password, ensure_launcher_key)
   raise SettingsCorrupt and leave broken settings.json bytes completely untouched.
4. Saving over a valid settings.json keeps a rolling settings.json.bak backup.
5. Repairing settings.json immediately clears settings_load_error() and restores writes.

Run with: python tests/_test_settings_corrupt.py
"""
import glob
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_settings


class SettingsCorruptTests(unittest.TestCase):
    def test_utf8_bom_parses_cleanly(self):
        with tempfile.TemporaryDirectory() as d:
            path = wb_settings.settings_path(d)
            with open(path, "wb") as fh:
                fh.write(
                    b'\xef\xbb\xbf{"api_key_set": true, "api_key": "wb-bom-ok", '
                    b'"panel_password_default": true}'
                )
            data = wb_settings.load(d)
            self.assertEqual(data["api_key"], "wb-bom-ok")
            self.assertIsNone(wb_settings.settings_load_error(d))
            self.assertTrue(wb_settings.verify_panel_password(d, "admin"))
            wb_settings.set_api_key(d, "wb-bom-updated")
            self.assertEqual(wb_settings.load(d)["api_key"], "wb-bom-updated")

    def test_corrupt_json_preserved_never_overwritten_and_never_falls_back_to_admin(self):
        with tempfile.TemporaryDirectory() as d:
            path = wb_settings.settings_path(d)
            broken = b'{"panel_password_hash": "abc", "broken": '
            with open(path, "wb") as fh:
                fh.write(broken)

            self.assertEqual(wb_settings.load(d), {})
            err = wb_settings.settings_load_error(d)
            self.assertIsNotNone(err)
            self.assertEqual(err["path"], path)
            self.assertTrue(err["backup"])
            self.assertTrue(os.path.exists(err["backup"]))
            with open(err["backup"], "rb") as fh:
                self.assertEqual(fh.read(), broken)

            # Repeated loads with unchanged stat must not spam duplicate .corrupt-* files.
            wb_settings.load(d)
            wb_settings.settings_load_error(d)
            corrupt_files = glob.glob(os.path.join(d, "settings.json.corrupt-*"))
            self.assertEqual(len(corrupt_files), 1)

            # Fail closed on panel password checks.
            self.assertFalse(wb_settings.panel_password_is_default(d))
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.verify_panel_password(d, "admin")

            # Refuse every write path and leave original broken bytes intact.
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.save(d, {"api_key": "should-not-overwrite"})
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.ensure_launcher_key(d)
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.set_api_key(d, "new-key")
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.set_panel_password(d, "newpass123")

            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), broken)

            # Repairing the file clears the error and allows normal writes with .bak.
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"api_key_set": true, "api_key": "repaired-key"}\n')
            self.assertIsNone(wb_settings.settings_load_error(d))
            wb_settings.set_api_key(d, "after-repair")
            self.assertEqual(wb_settings.load(d)["api_key"], "after-repair")
            self.assertTrue(os.path.exists(path + ".bak"))
            with open(path + ".bak", "r", encoding="utf-8") as fh:
                self.assertIn("repaired-key", fh.read())

    def test_non_dict_top_level_is_treated_as_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            path = wb_settings.settings_path(d)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[1, 2, 3]")

            self.assertEqual(wb_settings.load(d), {})
            err = wb_settings.settings_load_error(d)
            self.assertIsNotNone(err)
            self.assertIn("object", err["error"])
            self.assertFalse(wb_settings.panel_password_is_default(d))
            with self.assertRaises(wb_settings.SettingsCorrupt):
                wb_settings.ensure_launcher_key(d)


if __name__ == "__main__":
    unittest.main()
