# -*- coding: utf-8 -*-
"""Provider discovery catalog persistence."""

import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-provider-catalog-")

import wb_provider_catalog as P  # noqa: E402


class ProviderCatalogTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="provider-catalog-")
        self.path = os.path.join(self.folder, P.CATALOG_FILE)

    def read(self):
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_save_merges_accounts_and_is_atomic(self):
        self.assertTrue(P.save_models(self.folder, "u1", ["GLM-5.2", "deepseek-v4.1-flash-1017"], now=10))
        first = self.read()
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["accounts"]["u1"]["models"], ["GLM-5.2", "deepseek-v4.1-flash-1017"])
        self.assertEqual(os.listdir(self.folder), [P.CATALOG_FILE])

        old_stat = os.stat(self.path)
        self.assertTrue(P.save_models(self.folder, "u1", ["GLM-5.2", "deepseek-v4.1-flash-1017"], now=20))
        self.assertEqual(os.stat(self.path).st_mtime_ns, old_stat.st_mtime_ns)
        self.assertTrue(P.save_models(self.folder, "u2", ["raccoon-090dd3"], now=30))
        doc = self.read()
        self.assertEqual(set(doc["accounts"]), {"u1", "u2"})
        self.assertEqual(doc["accounts"]["u1"]["models"], ["GLM-5.2", "deepseek-v4.1-flash-1017"])
        self.assertEqual(doc["accounts"]["u2"]["models"], ["raccoon-090dd3"])
        self.assertFalse([n for n in os.listdir(self.folder) if ".tmp" in n])

    def test_filters_invalid_ids_and_preserves_old_on_empty(self):
        P.save_models(self.folder, "u1", ["ok-model"], now=10)
        self.assertFalse(P.save_models(self.folder, "u1", [], now=20))
        self.assertEqual(self.read()["accounts"]["u1"]["models"], ["ok-model"])
        self.assertTrue(P.save_models(
            self.folder, "u2",
            ["a", "A", "bad*", "bad\n", "x y", "中文", "", "ok-2"], now=30))
        doc = self.read()
        self.assertEqual(doc["accounts"]["u2"]["models"], ["a", "ok-2"])
        self.assertFalse(P.save_models(self.folder, "bad uid", ["ok"], now=40))
        self.assertEqual(set(doc["accounts"]), {"u1", "u2"})

    def test_corrupt_file_is_replaced(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        self.assertTrue(P.save_models(self.folder, "u1", ["ok-model"], now=10))
        self.assertEqual(self.read()["accounts"]["u1"]["models"], ["ok-model"])


if __name__ == "__main__":
    unittest.main()
