"""Provider transport tests with explicit account proxies and no external traffic."""
from contextlib import ExitStack
import io
import unittest
from unittest.mock import patch
import urllib.error

if __package__:
    from . import test_provider_compat as compat
else:
    import test_provider_compat as compat

import wb_codearts
import wb_go_outbound
import wb_raccoon


def observe_proxy(server, origin):
    """The fixture also acts as a non-forwarding HTTP proxy for its own URLs."""
    paths = []

    class ProxyHandler(server.RequestHandlerClass):
        def parse_request(self):
            if not super().parse_request():
                return False
            if self.path.startswith(origin + "/"):
                self.path = self.path[len(origin):]
                paths.append(self.path)
            return True

    server.RequestHandlerClass = ProxyHandler
    return paths


class ProviderOutbound(unittest.TestCase):
    def test_account_proxy_and_public_sse(self):
        with ExitStack() as stack:
            cs, cu, ca = compat._fake_codearts.start_server()
            stack.callback(compat._fake_codearts.stop_server, cs)
            rs, rac, ru = compat._fake_raccoon.start_server()
            stack.callback(compat._fake_raccoon.stop_server, rs)
            ca_paths = observe_proxy(cs, cu)
            rac_paths = observe_proxy(rs, ru)
            settings = {
                "api_keys": [dict(id=name, realm=name, key=compat.KEY + name, enabled=True)
                             for name in ("codearts", "raccoon")],
                "proxy_slots": [dict(id="slot-1", url=cu), dict(id="slot-2", url=ru)],
            }
            gw, up = stack.enter_context(compat.sandbox("go", native=["messages"], settings=settings))
            compat.configure_providers(gw, cu, ca, ru)
            for module, slot in ((wb_codearts, "slot-1"), (wb_raccoon, "slot-2")):
                auth, = module.load_auths(gw.acc_dir)
                module.save_auth(gw.acc_dir, dict(auth, proxySlot=slot))
            stack.enter_context(gw)
            for name, model, text, paths, target in (
                    ("codearts", "GLM-5.2", ca.chat_text, ca_paths, "/api/v2/chat/completions"),
                    ("raccoon", "sn-kimi-k3", rac.chat_text, rac_paths, "/api/web/llm/v2/chat/completions")):
                with self.subTest(name=name):
                    before = gw.hybrid_status()
                    status, frames = compat.request(
                        gw, "/v1/chat/completions", dict(compat.CHAT, model=model, stream=True),
                        {"X-Api-Key": compat.KEY + name})
                    self.assertEqual(status, 200, frames)
                    self.assertIsInstance(frames, list)
                    choices = [choice for frame in frames for choice in frame.get("choices", [])]
                    self.assertEqual("".join(c.get("delta", {}).get("content") or "" for c in choices), text)
                    self.assertEqual([c["finish_reason"] for c in choices if c.get("finish_reason")], ["stop"])
                    self.assertEqual(paths.count(target), 1)
                    after = gw.hybrid_status()
                    self.assertEqual(after["generation"], before["generation"])
                    self.assertEqual(after["hits"]["delegate"]["chat"], before["hits"]["delegate"]["chat"] + 1)
                    self.assertGreater(after["outbound_calls"], before["outbound_calls"])
                    self.assertEqual(after["outbound_errors"], before["outbound_errors"])
            self.assertEqual([(r["realm"], r["outcome"], r["total_tokens"]) for r in compat.ledger(gw)],
                             [("codearts", "completed", 5), ("raccoon", "completed", 18)])
            self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_python_fallback_uses_original_proxy_and_timeout(self):
        self.assertFalse(wb_go_outbound.active())
        for provider in (wb_codearts, wb_raccoon):
            with self.subTest(provider=provider.__name__), patch.object(provider, "_opener") as opener:
                response = io.BytesIO(b"fixture")
                response.status = 200
                opener.return_value.open.return_value = response
                proxy = "socks5h://127.0.0.1:1"
                reply = provider._http("POST", "http://127.0.0.1:1/mock", body=b"payload",
                                       timeout=7.5, proxy=proxy)
                self.assertEqual(reply, (200, b"fixture"))
                opener.assert_called_once_with(proxy)
                send = opener.return_value.open
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0].data, b"payload")
                self.assertEqual(send.call_args.kwargs["timeout"], 7.5)
                self.assertTrue(response.closed)

    def test_http_error_never_replays_in_python(self):
        for provider in (wb_codearts, wb_raccoon):
            with self.subTest(provider=provider.__name__), patch.object(provider, "_opener") as opener:
                err = urllib.error.HTTPError("http://127.0.0.1:1/mock", 429, "busy", {}, io.BytesIO(b"busy"))
                with patch.object(wb_go_outbound, "urlopen", side_effect=err) as outbound:
                    self.assertEqual(provider._http("GET", err.url, timeout=9), (429, b"busy"))
                    outbound.assert_called_once()
                    self.assertEqual(outbound.call_args.kwargs["timeout"], 9)
                opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
