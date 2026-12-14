"""CodeArts 行按同名模型估价（codearts_pricing_estimate）回归测试。

覆盖：
  1. 默认关闭时，codearts:unpriced 行仍返回 known=False（老行为逐字不变）；
  2. 打开后，带批号后缀的 id（deepseek-v4.1-flash-1017）剥掉后缀按同名模型
     找到价目并算出价格；不带后缀的 id（kimi-k3 / glm-5.2）直接命中；
  3. 查不到价目的模型即使打开开关也不臆造价格（known=False）；
  4. 开关只影响 CodeArts 行，WB 行价格不变。

价目用内置价表反推的合成策略表 + 时间线，不依赖线上 pricing-policies.jsonl。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

_TMP = tempfile.mkdtemp(prefix="wb-codearts-price-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_pricing
import wb_proxy
import wb_settings

wb_pricing.set_data_dir(_TMP)
wb_pricing.set_settings_dir(os.environ["ACCOUNTS_DIR"])

_MODELS = ("deepseek-v4.1-flash", "kimi-k3", "glm-5.2")
_doc = wb_pricing.load_pricing()
_policies = []
_assignment = {}
for _model in _MODELS:
    _entry = (_doc.get("models") or {}).get(_model)
    if not _entry:
        continue
    _pid = "selftest-" + _model
    _policy = {"id": _pid, "model": _model, "first_seen": 1.0,
               "currency": _entry.get("currency"), "unit": _entry.get("unit"),
               "or_id": _entry.get("or_id"), "flat": _entry.get("flat") or {}}
    if _entry.get("bands"):
        _policy["bands"] = _entry["bands"]
    _policies.append(_policy)
    _assignment[_model] = _pid

with open(os.path.join(_TMP, "pricing-policies.jsonl"), "w", encoding="utf-8") as _fh:
    for _policy in _policies:
        _fh.write(json.dumps(_policy, ensure_ascii=False) + "\n")
with open(os.path.join(_TMP, "pricing-timeline.jsonl"), "w", encoding="utf-8") as _fh:
    _fh.write(json.dumps({"at": 1.0, "policies": _assignment}, ensure_ascii=False) + "\n")


def row(model, realm="codearts", policy="codearts:unpriced"):
    return {"model": model, "realm": realm, "cost_policy": policy,
            "at": 1_795_500_000, "prompt_tokens": 1000, "cached_tokens": 0,
            "completion_tokens": 500}


class CodeartsPricingEstimateTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], False)

    def test_default_off_keeps_unpriced(self):
        self.assertFalse(wb_settings.codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"]))
        cost = wb_pricing.cost_for_row(row("deepseek-v4.1-flash-1017"))
        self.assertFalse(cost["known"])
        self.assertEqual(cost["source"], "codearts:unpriced")

    def test_enabled_prices_suffixed_and_plain_ids(self):
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], True)
        for model, want_prefix in (("deepseek-v4.1-flash-1017", "deepseek/"),
                                   ("kimi-k3", "moonshotai/"),
                                   ("glm-5.2", "z-ai/")):
            cost = wb_pricing.cost_for_row(row(model))
            self.assertTrue(cost["known"], model)
            self.assertGreater(cost["cny"], 0, model)
            self.assertTrue(str(cost["or_id"]).startswith(want_prefix), (model, cost["or_id"]))

    def test_enabled_still_refuses_unknown_model(self):
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], True)
        cost = wb_pricing.cost_for_row(row("totally-unknown-model-xyz"))
        self.assertFalse(cost["known"])
        self.assertEqual(cost["cny"], 0.0)

    def test_row_cost_memo_follows_real_switch_round_trip(self):
        sample = row("deepseek-v4.1-flash-1017")
        wb_proxy._row_cost_memo.clear()
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], False)
        off = wb_proxy._row_cost(sample, wb_proxy._pricing_inputs(), True)
        self.assertFalse(off["known"])
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], True)
        inputs = wb_proxy._pricing_inputs()
        self.assertTrue(wb_proxy._row_cost(sample, inputs, True)["known"])
        self.assertTrue(wb_proxy._row_cost(sample, inputs, True)["known"])
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], False)
        off_again = wb_proxy._row_cost(sample, wb_proxy._pricing_inputs(), True)
        self.assertFalse(off_again["known"])
        self.assertEqual(off_again["source"], "codearts:unpriced")

    def test_wb_rows_unaffected(self):
        wb_settings.set_codearts_pricing_estimate_enabled(os.environ["ACCOUNTS_DIR"], True)
        cost = wb_pricing.cost_for_row({"model": "deepseek-v4.1-flash", "realm": "cn",
                                        "cost_policy": "wb", "at": 1_795_500_000,
                                        "prompt_tokens": 1000, "cached_tokens": 0,
                                        "completion_tokens": 500})
        self.assertTrue(cost["known"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
