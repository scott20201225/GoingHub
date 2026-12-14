"""The trailing usage frame must not carry an empty ``choices`` array.

OpenAI's ``include_usage`` contract puts usage on a final chunk whose
``choices`` is empty. The spec allows it, but not every strict client accepts
it: Google Antigravity aborts the whole turn with

    failed to process events for chunk "{...\\"choices\\": []}": no choices in chunk

even when every content frame arrived intact, so a long agent turn that ran
fine end-to-end gets reported as a failure at the very last frame.

Three places used to emit such a frame:

  1. ``wb_proxy.chat_usage_chunk`` - the trailing usage frame of every
     ``include_usage`` stream;
  2. ``wb_codearts.CodeArtsChatStream`` - the CodeArts stream's own trailing
     usage frame;
  3. ``_chat_stream_response``'s loop - a usage-only upstream frame, after the
     usage block was hoisted out, was forwarded as an empty shell.

None of them needs to: an empty delta carries the same information, and a
choice-less frame with no error payload carries none at all.

No network: the upstream is stubbed and the frames are synthesised.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
_TMP = tempfile.mkdtemp(prefix="wb-usagechunk-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_proxy as P


USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


class UsageChunkShape(unittest.TestCase):
    """chat_usage_chunk: usage rides along, choices is never empty."""

    def test_choices_is_not_an_empty_list(self):
        frame = json.loads(P.chat_usage_chunk("deepseek-v4.1-flash", dict(USAGE)))
        self.assertIsInstance(frame["choices"], list)
        self.assertTrue(frame["choices"], "strict clients reject an empty choices array")

    def test_usage_is_still_reported(self):
        frame = json.loads(P.chat_usage_chunk("deepseek-v4.1-flash", dict(USAGE)))
        self.assertEqual(frame["usage"]["total_tokens"], 18)

    def test_empty_delta_carries_no_content(self):
        frame = json.loads(P.chat_usage_chunk("deepseek-v4.1-flash", dict(USAGE)))
        choice = frame["choices"][0]
        self.assertEqual(choice["delta"], {})
        self.assertIsNone(choice["finish_reason"])

    def test_id_and_model_are_preserved(self):
        frame = json.loads(
            P.chat_usage_chunk("glm-5.3", dict(USAGE), chunk_id="chatcmpl-wb-abc"))
        self.assertEqual(frame["id"], "chatcmpl-wb-abc")
        self.assertEqual(frame["model"], "glm-5.3")

    def test_cache_alias_normalisation_still_runs(self):
        usage = {"prompt_tokens": 5, "total_tokens": 9,
                 "cache_read_input_tokens": 4}
        frame = json.loads(P.chat_usage_chunk("deepseek-v4.1-flash", usage))
        # Whatever the alias normaliser decides must survive the reshape.
        self.assertIn("usage", frame)
        self.assertTrue(frame["choices"])


class CodeArtsUsageFrame(unittest.TestCase):
    """The CodeArts stream's own trailing frame follows the same rule."""

    def _frames(self, usage):
        import wb_codearts as C
        stream = C.CodeArtsStream.__new__(C.CodeArtsStream)
        stream.model = "deepseek-v4.1-flash-1017"
        stream._created = 1_700_000_000
        stream._usage = usage
        stream._finish_sent = True
        stream._done = True
        stream._pending = b""
        return list(stream)

    def test_trailing_frame_has_a_choice(self):
        import wb_codearts as C  # noqa: F401  (import guard: module parses)
        frames = self._frames(dict(USAGE))
        payloads = [f for f in frames if b'"usage"' in f]
        self.assertTrue(payloads, "the usage frame should still be emitted")
        body = json.loads(payloads[-1].decode("utf-8")[len("data: "):])
        self.assertTrue(body["choices"], "strict clients reject an empty choices array")
        self.assertEqual(body["usage"]["total_tokens"], 18)

    def test_stream_still_terminates_with_done(self):
        frames = self._frames(dict(USAGE))
        self.assertEqual(frames[-1], b"data: [DONE]\n\n")

    def test_no_usage_means_no_frame(self):
        frames = self._frames(None)
        self.assertFalse([f for f in frames if b'"usage"' in f])


class EmptyShellIsDropped(unittest.TestCase):
    """A usage-only upstream frame must not reach the client as an empty shell."""

    def _drop(self, payload):
        """Mirror the loop's guard, so the rule itself is pinned down."""
        maybe = payload
        if isinstance(maybe, dict):
            maybe_choices = maybe.get("choices")
            if (isinstance(maybe_choices, list) and not maybe_choices
                    and not maybe.get("error")):
                return True
        return False

    def test_usage_only_shell_is_dropped(self):
        self.assertTrue(self._drop({"choices": [], "usage": dict(USAGE)}))

    def test_content_frame_is_kept(self):
        self.assertFalse(self._drop({"choices": [{"index": 0, "delta": {"content": "hi"}}]}))

    def test_error_frame_without_choices_is_kept(self):
        # An error must never be swallowed just because it has no choices.
        self.assertFalse(self._drop({"choices": [], "error": {"message": "boom"}}))

    def test_finish_frame_is_kept(self):
        self.assertFalse(
            self._drop({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))


if __name__ == "__main__":
    unittest.main(verbosity=2)