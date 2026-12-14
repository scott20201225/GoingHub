"""统计层模型别名归并（stats_model_aliases）回归测试。

覆盖：
  1. 默认空表：同一模型的镜像 id 在面板折叠里各占一行（老行为不变）；
  2. 配置别名后：analytics 折叠与性能矩阵都归并到主 id；
  3. `recent_usage()` 的原始流水行必须保持原 id（统计归并不改写记录）；
  4. 别名表归一化：大小写、空值、自映射等边界。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

_TMP = tempfile.mkdtemp(prefix="wb-stats-alias-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_proxy
import wb_settings
import wb_stats_alias


def _write(rows):
    log = os.path.join(_TMP, "usage.jsonl")
    with open(log, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    wb_proxy.USAGE_LOG = log
    for name in ("_perf_state", "_perf_cache", "_usage_snap_cache", "_byacct_cache",
                 "_analytics_state", "_analytics_cache", "_recent_replies"):
        obj = getattr(wb_proxy, name, None)
        if isinstance(obj, dict):
            obj.clear()


def _row(model, realm, at=1_795_500_000, tokens=100):
    return {"at": at, "model": model, "realm": realm, "account": "acct1",
            "key": "k1", "outcome": "completed", "prompt_tokens": tokens,
            "completion_tokens": tokens // 2, "total_tokens": tokens + tokens // 2,
            "elapsed_ms": 1000}


class StatsModelAliasesTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {})
        wb_stats_alias.reset_cache()
        _write([_row("deepseek-v4.1-flash-1017", "codearts"),
                _row("deepseek-v4.1-flash", "cn"),
                _row("GLM-5.2", "codearts"),
                _row("glm-5.2", "cn")])

    def _names(self):
        analytics = wb_proxy._compute_usage_analytics_uncached(since=None, until=None)
        models = analytics.get("models") or []
        names = set()
        for item in models:
            names.add(item.get("model") if isinstance(item, dict) else item)
        perf = (wb_proxy.perf_stats(realm="all").get("by_model") or {})
        return names, set(perf)

    def test_default_off_keeps_ids_separate(self):
        names, matrix = self._names()
        self.assertIn("deepseek-v4.1-flash-1017", names)
        self.assertIn("deepseek-v4.1-flash", names)
        self.assertIn("deepseek-v4.1-flash-1017", matrix)
        self.assertIn("GLM-5.2", matrix)

    def test_aliases_merge_both_folds(self):
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {
            "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash",
            "glm-5.2": "glm-5.2",
        })
        wb_stats_alias.reset_cache()
        names, matrix = self._names()
        for gone in ("deepseek-v4.1-flash-1017", "GLM-5.2"):
            self.assertNotIn(gone, names)
            self.assertNotIn(gone, matrix)
        self.assertIn("deepseek-v4.1-flash", names)
        self.assertIn("glm-5.2", matrix)

    def test_recent_rows_keep_raw_ids(self):
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {
            "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"})
        wb_stats_alias.reset_cache()
        rows = wb_proxy.recent_usage(limit=10, realm="all").get("rows") or []
        raw = {row.get("model") for row in rows}
        self.assertIn("deepseek-v4.1-flash-1017", raw)

    def test_alias_change_invalidates_cached_aggregates(self):
        # 真实生产包装器：perf、snapshot、analytics 与它们的 ETag 一起预热。
        before = wb_proxy.perf_stats(realm="all").get("by_model") or {}
        snap_before = wb_proxy.usage_snapshot(realm="all")
        analytics_before = wb_proxy.compute_usage_analytics(realm="all")
        self.assertIn("deepseek-v4.1-flash-1017", before)
        self.assertIn("deepseek-v4.1-flash-1017", snap_before["by_model"])
        self.assertIn("deepseek-v4.1-flash-1017",
                      {row["model"] for row in analytics_before["models"]})
        old_tags = (wb_proxy.perf_stats_etag(realm="all"),
                    wb_proxy.usage_snapshot_etag(realm="all"),
                    wb_proxy.usage_analytics_etag(realm="all"))
        # 改设置后不再手动清任何 wb_proxy 缓存或增量状态。
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {
            "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"})
        after = wb_proxy.perf_stats(realm="all").get("by_model") or {}
        snap_after = wb_proxy.usage_snapshot(realm="all")
        analytics_after = wb_proxy.compute_usage_analytics(realm="all")
        self.assertNotIn("deepseek-v4.1-flash-1017", after)
        self.assertIn("deepseek-v4.1-flash", after)
        self.assertNotIn("deepseek-v4.1-flash-1017", snap_after["by_model"])
        self.assertNotIn("deepseek-v4.1-flash-1017",
                         {row["model"] for row in analytics_after["models"]})
        new_tags = (wb_proxy.perf_stats_etag(realm="all"),
                    wb_proxy.usage_snapshot_etag(realm="all"),
                    wb_proxy.usage_analytics_etag(realm="all"))
        self.assertTrue(all(old and new and old != new
                            for old, new in zip(old_tags, new_tags)))

    def test_cache_key_and_fold_share_one_settings_snapshot(self):
        wb_proxy._snap_cache.clear()
        wb_proxy._usage_snap_state.clear()
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {})
        original = wb_proxy._usage_snapshot_uncached

        def change_after_scope(*args, **kwargs):
            # 模拟“键已经按空别名算好，此刻另一线程改成归并”。
            wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {
                "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"})
            return original(*args, **kwargs)

        wb_proxy._usage_snapshot_uncached = change_after_scope
        try:
            first = wb_proxy.usage_snapshot(realm="all")
            self.assertIn("deepseek-v4.1-flash-1017", first["by_model"])
            wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {})
            second = wb_proxy.usage_snapshot(realm="all")
            self.assertIn("deepseek-v4.1-flash-1017", second["by_model"])
        finally:
            wb_proxy._usage_snapshot_uncached = original

    def test_same_offset_with_new_signature_rewrites_checkpoint(self):
        kind, realm = "snapshot", None
        old_state = wb_proxy._usage_snap_state.get(realm)
        old_written = wb_proxy._usage_cache_stats_written.get((kind, realm))
        had_written = (kind, realm) in wb_proxy._usage_cache_stats_written
        old_collect = wb_proxy._usage_cache_collect_kind
        old_write = wb_proxy._usage_cache_write_kind
        writes = []
        wb_proxy._usage_snap_state[realm] = {"stats_key": "new-signature"}
        wb_proxy._usage_cache_stats_written[(kind, realm)] = "old-signature"
        wb_proxy._usage_cache_progress[kind] = 100
        wb_proxy._usage_cache_checkpointed[kind] = 100
        wb_proxy._usage_cache_collect_kind = lambda value: (
            [{"realm": realm, "stats_key": "new-signature"}], 100)
        wb_proxy._usage_cache_write_kind = lambda value, entries: writes.append(entries)
        try:
            self.assertTrue(wb_proxy._usage_cache_maybe_save(kind, 100))
            self.assertEqual(writes, [[{"realm": realm, "stats_key": "new-signature"}]])
            self.assertEqual(wb_proxy._usage_cache_stats_written[(kind, realm)],
                             "new-signature")
        finally:
            wb_proxy._usage_cache_collect_kind = old_collect
            wb_proxy._usage_cache_write_kind = old_write
            if old_state is None:
                wb_proxy._usage_snap_state.pop(realm, None)
            else:
                wb_proxy._usage_snap_state[realm] = old_state
            if had_written:
                wb_proxy._usage_cache_stats_written[(kind, realm)] = old_written
            else:
                wb_proxy._usage_cache_stats_written.pop((kind, realm), None)
            wb_proxy._usage_cache_progress.pop(kind, None)
            wb_proxy._usage_cache_checkpointed.pop(kind, None)

    def test_normalize_edges(self):
        norm = wb_stats_alias.normalize_aliases
        self.assertEqual(norm({" A ": "B", "x": "", "y": None, "same": "same"}),
                         {"a": "B", "same": "same"})
        self.assertEqual(norm("not-a-dict"), {})

    def test_falls_back_to_proxy_accounts_dir_without_env(self):
        wb_settings.set_stats_model_aliases(os.environ["ACCOUNTS_DIR"], {
            "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash"})
        wb_stats_alias.reset_cache()
        old_env = os.environ.pop("ACCOUNTS_DIR", None)
        old_attr = wb_proxy.ACCOUNTS_DIR
        wb_proxy.ACCOUNTS_DIR = old_env
        try:
            self.assertEqual(
                wb_stats_alias.canonical("deepseek-v4.1-flash-1017"),
                "deepseek-v4.1-flash",
            )
        finally:
            wb_proxy.ACCOUNTS_DIR = old_attr
            if old_env is not None:
                os.environ["ACCOUNTS_DIR"] = old_env
            wb_stats_alias.reset_cache()


if __name__ == "__main__":
    unittest.main(verbosity=2)
