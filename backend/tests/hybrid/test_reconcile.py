"""Negative controls for the isolated hybrid acceptance matrix."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from reconcile import TOKEN_FIELDS, inspect_and_reconcile_ledger, wb_ledger
from run_matrix import _golden_diffs, _parse_sse_events, _path_diffs


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wb-reconcile-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.truth = self.root / "truth.json"
        self.calls = [
            dict(request_id=f"req-{i}", account=f"mock-{i}", model="mock-model",
                 key="k_test_1", realm="cn", status=200, cancelled=False,
                 prompt_tokens=20+i, completion_tokens=10, cached_tokens=3,
                 reasoning_tokens=2, total_tokens=30+i, credit=0.001+i)
            for i in (1, 2)
        ]
        self.rows = [dict(c, at=1700000000, outcome="completed") for c in self.calls]

    def check_rows(self, rows, *, write_truth=True, ok=False):
        usage = Path(tempfile.mkdtemp(dir=self.root))
        wb_ledger.convert(usage, accounts=self.root)
        ledger = wb_ledger.Ledger(usage, lambda row: "cn", accounts=self.root)
        try:
            for row in rows:
                ledger.append((json.dumps(row) + "\n").encode())
        finally:
            ledger.close()
        if write_truth:
            self.truth.write_text(json.dumps({"calls": self.calls, "allow_local_token_diff": True}),
                                  encoding="utf-8")
        result = inspect_and_reconcile_ledger(usage / "ledger.sqlite3", self.truth, strict=True)
        self.assertEqual(result["ok"], ok, result)
        return result.get("mismatches", [])

    def test_order_independent(self):
        self.check_rows(self.rows[::-1], ok=True)

    def test_missing_duplicate_and_extra(self):
        a, b = self.rows
        for rows, reason in [([a], "missing ledger"), ([a, a], "duplicate ledger"),
                             ([a, b, dict(a, request_id="extra")], "unexpected ledger"),
                             ([a, dict(b, request_id="")], "missing request_id"),
                             ([dict(a, gateway_event_id="x"), dict(b, gateway_event_id="x")],
                              "duplicate gateway_event_id")]:
            with self.subTest(reason=reason):
                self.assertIn(reason, str(self.check_rows(rows)))

    def test_balanced_errors_and_ownership(self):
        for field in (*TOKEN_FIELDS, "credit", "account", "model", "key", "realm"):
            with self.subTest(field=field):
                a, b = map(dict, self.rows)
                if field in TOKEN_FIELDS or field == "credit":
                    a[field] += 1
                    b[field] -= 1
                else:
                    a[field] = "wrong"
                self.assertIn(field, str(self.check_rows([a, b])))

    def test_credit_precision_and_missing_zero(self):
        self.assertIn("credit", str(self.check_rows([self.rows[0], dict(self.rows[1], credit=2.001000000001)])))
        self.calls[0]["cached_tokens"] = 0
        del self.rows[0]["cached_tokens"]
        self.assertIn("cached_tokens", str(self.check_rows(self.rows)))

    def test_missing_empty_or_malformed_truth(self):
        self.assertIn("truth.json", str(self.check_rows(self.rows, write_truth=False)))
        for data in ("{", "null", "{}", '{"calls":[]}', '{"calls":[{}]}',
                     json.dumps({"calls": self.calls, "total_calls": 3})):
            with self.subTest(data=data):
                self.truth.write_text(data, encoding="utf-8")
                self.check_rows(self.rows, write_truth=False)

    def test_ambiguous_mock_identity(self):
        for i in range(2):
            del self.calls[i]["request_id"]
            self.calls[i].update(msgs_sha=str(i), request_key=f"turn-{i}")
            self.rows[i]["msgs_sha"] = str(i)
        self.check_rows(self.rows, ok=True)
        self.calls[1]["request_key"] = "turn-0"
        self.assertIn("duplicate truth request_key", str(self.check_rows(self.rows)))
        self.calls[1].update(request_key="turn-1", msgs_sha="0")
        self.assertIn("duplicate truth msgs_sha", str(self.check_rows(self.rows)))

    def test_unknown_outcome_never_disappears(self):
        self.calls[0]["cancelled"] = True
        self.check_rows(self.rows)
        self.calls[0]["cancelled"] = False
        self.rows[0]["outcome"] = "failed"
        self.check_rows(self.rows)


class MatrixTests(unittest.TestCase):
    def test_native_fallback_and_stale_status(self):
        case = dict(route="/v1/chat/completions", expect_route_kind="native_chat")
        before = dict(active_engine="go", generation=1, hits={"native": {"chat": 4}})
        native = dict(active_engine="go", generation=1, hits={"native": {"chat": 5}})
        delegated = dict(active_engine="go", generation=1, hits={"native": {"chat": 4}, "delegate": {"chat": 1}})
        self.assertFalse(_path_diffs("go", case, before, native))
        self.assertFalse(_path_diffs("go", dict(case, expect_route_kind="delegate"), before, delegated))
        self.assertTrue(_path_diffs("go", dict(case, expect_route_kind="delegate"), before, native))
        for wrong in (before, delegated, dict(native, active_engine="python"),
                      dict(native, hits=None), {}, None):
            self.assertTrue(_path_diffs("go", case, before, wrong))

    def test_delegate_and_rejection_paths(self):
        before = dict(active_engine="go", generation=1, hits={"delegate": {}})
        for route, kind, bucket, key in (
            ("/v1/responses/compact", "delegate", "delegate", "responses"),
            ("/v1/messages/count_tokens", "delegate", "delegate", "messages"),
            ("/_internal/gateway/hello", "reject", "rejected", "other"),
            ("/v1/chat/completions", "reject", "rejected", "chat"),
        ):
            case = dict(route=route, expect_route_kind=kind)
            after = dict(active_engine="go", generation=1, hits={bucket: {key: 1}})
            self.assertFalse(_path_diffs("go", case, before, after))
            after["hits"][bucket][key] = 2
            self.assertTrue(_path_diffs("go", case, before, after))

    def test_stream_terminal_frame_and_order(self):
        case = dict(stream=True, expect_calls=0)
        raw = b'data: {"text":"ok"}\n\ndata: [DONE]\n\n'
        template = [{"event": "message", "data": {"text": "ok"}},
                    {"event": "message", "done": True}]
        result = dict(content_type="text/event-stream", body=_parse_sse_events(raw))
        self.assertFalse(_golden_diffs(case, result, template, []))
        for corrupted in (template[::-1], template[:-1], _parse_sse_events(raw.rstrip()), _parse_sse_events(raw[:-1])):
            self.assertTrue(_golden_diffs(case, dict(result, body=corrupted), template, []))

    def test_golden_body_mime_and_no_upstream(self):
        case = dict(stream=False, expect_calls=0)
        body = {"input_tokens": 2}
        result = dict(content_type="application/json", body=body)
        self.assertFalse(_golden_diffs(case, result, body, []))
        self.assertTrue(_golden_diffs(case, result, body, [{}]))
        self.assertTrue(_golden_diffs(case, result, {"input_tokens": 3}, []))
        self.assertTrue(_golden_diffs(case, dict(result, content_type="text/plain"), body, []))


if __name__ == "__main__":
    unittest.main()
