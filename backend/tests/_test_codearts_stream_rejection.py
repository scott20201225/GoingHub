"""同一个上游错误在「首包」与「流中」两种位置含义不同。

CodeArts 用同一句话 ``The request param is invalid, Please check it`` 回应所有
字段层面的拒绝。但它在流里的出现时机决定了它是不是终态：

  * **首包**就被拒 —— 请求确实不合法，客户端应当修正后重发；
  * **流已经跑起来之后**才吐 —— 上游中途放弃。实测这类失败的耗时集中在
    138~142 秒，而同样的请求紧接着重试往往就成功（同一会话同规模请求，
    前一次 200、后一次 400）。

第二种当成终态 400 会让客户端把整轮判为 ``retryable=false`` 并放弃，
所以这里必须改成 429：客户端按退避重试，账号只走软冷却。

无网络：上游响应是合成的一段 SSE。
"""
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_codearts as C


REJECTION = (
    b'data: {"error_code":"invalid_param","error_msg":'
    b'"The request param is invalid, Please check it"}\n\n'
)


class _Pool:
    config = {}


class _Account:
    """Only ``uid`` / ``nickname`` / ``pool`` are touched on this path."""

    uid = "test-account"
    nickname = "test"
    pool = _Pool()


def _stream():
    stream = C.CodeArtsStream(io.BytesIO(REJECTION), "deepseek-v4.1-flash-1017",
                              _Account(), _Account.pool)
    return stream


class FirstFrameIsTerminal(unittest.TestCase):
    """A rejection before any content means the request itself is wrong."""

    def test_first_frame_raises_400(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            stream.preflight()
        self.assertEqual(ctx.exception.status, 400)

    def test_first_frame_keeps_the_upstream_code(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsBadRequest) as ctx:
            stream.preflight()
        self.assertEqual(str(ctx.exception.code), "invalid_param")


class MidStreamIsRetryable(unittest.TestCase):
    """The same sentence after streaming started is the upstream giving up."""

    def test_mid_stream_raises_429(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertEqual(ctx.exception.status, 429)

    def test_mid_stream_uses_a_distinct_code(self):
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertEqual(ctx.exception.code, "UPSTREAM_STREAM_REJECTED")

    def test_mid_stream_is_not_a_bad_request(self):
        # The 400 type makes the client stop retrying; this path must not use it.
        stream = _stream()
        with self.assertRaises(C.CodeArtsUpstreamError) as ctx:
            list(stream)
        self.assertNotIsInstance(ctx.exception, C.CodeArtsBadRequest)


if __name__ == "__main__":
    unittest.main(verbosity=2)