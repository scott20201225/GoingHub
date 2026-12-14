"""prompt + 输出预留超过 context_window 时，压小输出预留而不是整轮报错。

CodeArts 对「上下文超限」和「参数写错」回同一句话：

    The request param is invalid, Please check it

所以调用方无从判断哪里错了。2026-12-04 的生产案例：一个 1906 条消息的会话
（15.6 MB）估算 prompt ~98.6 万 token，加上默认 65,536 的输出预留，落在
1,048,576 的模型窗口之外约 3,256 token，连续两次 400；客户端随后把对话压到
10 条消息就立刻成功——这就是根因。

这里锁住的行为：

  * prompt 明显放得下 → 请求体一个字节都不改；
  * 刚好放不下 → 只压小输出预留，让请求能跑完；
  * 连最小输出预留都放不下 → 明确报错，告诉调用方压缩对话；
  * 图片 base64 不能按文本速率计 token（否则 13 MB 截图会被误判成超限）；
  * 客户端显式给的 max_tokens 只会被缩小，不会被放大；
  * 模型没有上下文元数据时不做任何猜测。

无网络：全部用合成的账号/请求体。
"""
import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_codearts as C


MODEL = "deepseek-v4.1-flash-1017"
WINDOW = 1_048_576
OUTPUT = 65_536


class FakeAccount:
    """Minimal stand-in: the helpers only read ``models``."""

    def __init__(self, models):
        self.models = models


def account(models=None):
    if models is None:
        models = [{"id": MODEL, "context_window": WINDOW, "max_tokens": OUTPUT}]
    return FakeAccount(models)


def body_with_chars(n, **extra):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "a" * n}]}
    body.update(extra)
    return body


class ImagePayloadBudget(unittest.TestCase):
    """A request can be under the context window and still be refused.

    Measured on a real failing request (2026-12-05): 20 screenshots totalling
    8.81 MB base64 carried only ~30k image tokens, far below the 1,048,576
    window, yet the upstream answered the opaque
    ``The request param is invalid, Please check it`` after 22 seconds. Probing
    sizes by replay found the cutoff between 9.03 MB (200) and 10.10 MB (400).
    """

    THRESHOLD = 9_961_472

    def _body(self, payload_bytes, image_type="image_url"):
        blob = "A" * payload_bytes
        if image_type == "image_url":
            part = {"type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + blob}}
        else:
            part = {"type": "image", "source": {"type": "base64",
                                                "media_type": "image/png",
                                                "data": blob}}
        return {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "看图"}, part]}]}

    def test_sizes_measured_to_work_pass(self):
        for payload in (7_900_000, 9_030_000):
            C._check_image_budget(self._body(payload))  # must not raise

    def test_sizes_measured_to_fail_are_refused(self):
        for payload in (10_100_000, 10_680_000, 11_980_000):
            with self.assertRaises(C.CodeArtsBadRequest) as ctx:
                C._check_image_budget(self._body(payload))
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "image_payload_too_large")

    def test_refusal_message_is_actionable(self):
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            C._check_image_budget(self._body(12_000_000))
        text = str(ctx.exception)
        self.assertIn("图片", text)
        self.assertIn("压缩", text, "the message must say what to do about it")

    def test_anthropic_style_source_counts_too(self):
        with self.assertRaises(C.CodeArtsBadRequest):
            C._check_image_budget(self._body(12_000_000, image_type="image"))

    def test_text_only_request_is_never_charged(self):
        body = {"messages": [{"role": "user", "content": "a" * 20_000_000}]}
        self.assertEqual(C._image_payload_bytes(body), 0)
        C._check_image_budget(body)  # must not raise

    def test_bytes_are_summed_across_messages(self):
        part = {"type": "image_url",
                "image_url": {"url": "data:image/png;base64," + "A" * 5_000_000}}
        body = {"messages": [
            {"role": "user", "content": [part]},
            {"role": "user", "content": [part]},
        ]}
        self.assertGreater(C._image_payload_bytes(body), self.THRESHOLD)
        with self.assertRaises(C.CodeArtsBadRequest):
            C._check_image_budget(body)


class UnknownMetadata(unittest.TestCase):
    """A freshly started gateway has no model catalogue yet.

    2026-12-04 23:08: the guard silently did nothing because every account
    still had ``models == []`` after start-up, so three requests hit the
    upstream's opaque 400 again. The fallback table must cover the models we
    actually route during that window.
    """

    def test_dated_build_id_resolves_without_a_catalogue(self):
        ctx = C._model_context_limit(account(models=[]), "deepseek-v4.1-flash-1017")
        self.assertEqual(ctx, 1_048_576,
                         "the dated build id must resolve even when the account catalogue is empty")

    def test_base_name_still_resolves(self):
        ctx = C._model_context_limit(account(models=[]), "deepseek-v4.1-flash")
        self.assertGreater(ctx, 0)

    def test_truly_unknown_model_stays_zero(self):
        self.assertEqual(C._model_context_limit(account(models=[]), "no-such-model"), 0)


class UnchangedWhenItFits(unittest.TestCase):
    def test_small_request_is_untouched(self):
        body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": OUTPUT}
        before = dict(body)
        C._fit_context_window(account(), MODEL, body)
        self.assertEqual(body, before, "a request that fits must keep its exact wire shape")

    def test_no_explicit_max_gets_no_injected_key(self):
        body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
        C._fit_context_window(account(), MODEL, body)
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("max_completion_tokens", body)

    def test_unknown_model_metadata_means_no_guess(self):
        # "unknown-model" resolves nowhere: no catalogue entry, no base-name
        # match, no fallback entry. Only then must the guard stay hands-off.
        body = body_with_chars(5_000_000, max_tokens=OUTPUT)
        before = dict(body)
        C._fit_context_window(account(models=[]), "unknown-model", body)
        self.assertEqual(body, before, "no context metadata -> never guess a limit")


class ShrinksInsteadOfFailing(unittest.TestCase):
    def test_just_over_the_window_shrinks_output(self):
        # ~1.0M prompt tokens leaves only a sliver of the window.
        body = body_with_chars(3_600_000, max_tokens=OUTPUT)
        prompt = C._estimate_prompt_tokens(body)
        self.assertGreater(prompt, WINDOW - OUTPUT)
        C._fit_context_window(account(), MODEL, body)
        reserve = body["max_tokens"]
        self.assertLess(reserve, OUTPUT, "output reserve should have been reduced")
        self.assertGreaterEqual(reserve, C._MIN_OUTPUT_RESERVE)
        self.assertLessEqual(prompt + reserve, WINDOW, "prompt + reserve must fit the window")

    def test_shrink_applies_to_max_completion_tokens_spelling(self):
        body = body_with_chars(3_600_000, max_completion_tokens=OUTPUT)
        C._fit_context_window(account(), MODEL, body)
        self.assertLess(body["max_completion_tokens"], OUTPUT)

    def test_explicit_small_max_is_never_grown(self):
        body = body_with_chars(1_000, max_tokens=100)
        C._fit_context_window(account(), MODEL, body)
        self.assertEqual(body["max_tokens"], 100)


class RefusesWhenNothingFits(unittest.TestCase):
    def test_far_over_the_window_raises_with_an_actionable_message(self):
        body = body_with_chars(5_000_000, max_tokens=OUTPUT)
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            C._fit_context_window(account(), MODEL, body)
        text = str(ctx.exception)
        self.assertIn("上下文", text)
        self.assertIn("压缩", text, "the message must say what to do about it")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "context_window_exceeded")

    def test_refusal_does_not_touch_the_body(self):
        body = body_with_chars(5_000_000, max_tokens=OUTPUT)
        before = dict(body)
        with self.assertRaises(C.CodeArtsBadRequest):
            C._fit_context_window(account(), MODEL, body)
        self.assertEqual(body, before)


class ImagesAreNotChargedAsText(unittest.TestCase):
    def test_large_base64_image_does_not_look_like_an_overflow(self):
        blob = base64.b64encode(b"z" * 10_000_000).decode()
        body = {"model": MODEL, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "看看这个截图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + blob}},
        ]}], "max_tokens": OUTPUT}
        estimated = C._estimate_prompt_tokens(body)
        self.assertLess(estimated, 10_000,
                        "a 13 MB screenshot must not be charged at the text rate")
        before = dict(body)
        C._fit_context_window(account(), MODEL, body)
        self.assertEqual(body, before, "an image-heavy request that fits must pass through")

    def test_anthropic_style_image_source_is_also_excluded(self):
        blob = base64.b64encode(b"y" * 5_000_000).decode()
        body = {"model": MODEL, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png", "data": blob}},
        ]}], "max_tokens": OUTPUT}
        self.assertLess(C._estimate_prompt_tokens(body), 10_000)

    def test_text_still_counted_alongside_images(self):
        blob = base64.b64encode(b"z" * 1_000_000).decode()
        body = {"model": MODEL, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "a" * 360_000},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + blob}},
        ]}], "max_tokens": OUTPUT}
        # 360k chars of text ≈ 100k tokens, plus the per-image allowance.
        self.assertGreater(C._estimate_prompt_tokens(body), 90_000)


class EstimatorCalibration(unittest.TestCase):
    """The estimator must track this deployment's measured text density."""

    def test_text_ratio_matches_measured_traffic(self):
        # Measured: 930,088 B -> 244,897 tokens; 973,521 B -> 258,963 tokens.
        for nbytes, actual in ((930_088, 244_897), (973_521, 258_963)):
            body = {"messages": [{"role": "user", "content": "a" * nbytes}]}
            estimate = C._estimate_prompt_tokens(body)
            error = abs(estimate - actual) / actual
            self.assertLess(error, 0.08,
                            "estimate %d vs actual %d (%.1f%%)"
                            % (estimate, actual, error * 100))


if __name__ == "__main__":
    unittest.main(verbosity=2)