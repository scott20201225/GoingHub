"""T031: public compatibility routes with all three Go native routes enabled."""
import base64
from contextlib import closing, contextmanager, ExitStack
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sqlite3
import sys
import threading
import unittest
import wave

if __package__:
    from .test_compatibility import AUTH, CHAT, KEY, MODEL, TEXT, request, sandbox
else:
    from test_compatibility import AUTH, CHAT, KEY, MODEL, TEXT, request, sandbox

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS))
try:
    import _fake_codearts
    import _fake_raccoon
finally:
    sys.path.pop(0)

NATIVE = ["chat", "responses", "messages"]
IMAGE = "hunyuan-image-alpha"
VIDEO = "kling-video-v3"
VIDEO_BYTES = b"synthetic-video-content"
PCM = b"\x00\x80\xff\x7f\x00\x00"


def ledger(gw):
    path = Path(gw.usage_dir) / "ledger.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as cx:
        return [json.loads(raw) for raw, in cx.execute("SELECT raw FROM events ORDER BY id")]


class MediaHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, b""))
        if self.path != "/fixture.mp4":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(VIDEO_BYTES)))
        self.end_headers()
        self.wfile.write(VIDEO_BYTES)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls.append((self.path, raw))
        mime = "application/json"
        if self.path == "/v2/images/generations":
            result = {"data": [{"b64_json": _fake_raccoon.SAMPLE_PNG_B64}], "usage": {"credit": 2.75}}
            payload = json.dumps({"code": 0, "data": result}).encode()
        elif self.path == "/v2/videos/generations":
            payload = json.dumps({"code": 0, "data": {"id": "fixture-job"}}).encode()
        elif self.path == "/v2/videos/tasks":
            url = f"http://127.0.0.1:{self.server.server_port}/fixture.mp4"
            result = {"status": "completed", "data": [{"url": url}], "usage": {"credit": 12.5}}
            payload = json.dumps({"code": 0, "data": result}).encode()
        elif self.path == "/v2/embeddings":
            payload = json.dumps({"code": 0, "model": "bge-m3",
                                  "data": [{"index": 1, "embedding": [0, 1]},
                                           {"index": 0, "embedding": [1, 0]}],
                                  "usage": {"prompt_tokens": 9, "total_tokens": 9, "credit": 0.125}}).encode()
        elif self.path == "/v2/audio/speech":
            mime = "text/event-stream"
            frames = [{"type": "speech.audio.delta", "audio": {"data": base64.b64encode(part).decode()}}
                      for part in (PCM[:2], PCM[2:])]
            frames.append({"type": "speech.audio.done"})
            payload = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode()
        elif self.path == "/agenttool/v1/asr":
            payload = json.dumps({"code": 0, "text": "local transcript"}).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@contextmanager
def media_server():
    with ThreadingHTTPServer(("127.0.0.1", 0), MediaHandler) as server:
        server.calls = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def binary_request(gw, path, data=None, mime=None, *, headers=None):
    with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=12)) as conn:
        if data is None:
            conn.request("GET", path, headers=headers or {})  # M8 signed content URLs also work without a key.
        else:
            conn.request("POST", path, data, {**AUTH, "Content-Type": mime})
        with conn.getresponse() as response:
            return response.status, response.headers.get_content_type(), response.read()


def configure_providers(gw, codearts_url, state, raccoon_url):
    import wb_codearts as ca
    import wb_codearts_crypto as crypto
    import wb_raccoon as rac

    for module in (ca, rac):
        module.save_config(gw.acc_dir, {"enabled": True, "credits_auto_claim": False})
    ca.save_auth(gw.acc_dir, dict(user_id=state.user_id, user_name="mock", domain_id=state.domain_id,
                                 cloud_dragon_token=state.token, access_key_id=state.api_key,
                                 secret_access_key=state.secret_key, expiration=state.expiration,
                                 refresh_token=state.refresh_token, client_id=ca.CLIENT_ID,
                                 code_verifier="fixture", tasks_enabled=False,
                                 dpop_private_key=crypto.jwk_from_keypair(*crypto.generate_keypair())))
    rac.save_auth(gw.acc_dir, dict(uid="10086", access_token=_fake_raccoon.make_jwt("10086"),
                                  tasks_enabled=False))
    # All origins are pinned before the child imports either provider.
    gw.env.update(WB_CODEARTS_SNAP_HOST=codearts_url,
                  WB_CODEARTS_STS_HOST=codearts_url,
                  WB_CODEARTS_BENEFIT_HOST=codearts_url,
                  WB_CODEARTS_PORTAL_HOST=codearts_url + "/portal",
                  WB_CODEARTS_SNAP_MANAGER=codearts_url + "/snap-manager",
                  WB_RACCOON_ORIGIN=raccoon_url,
                  WB_RACCOON_LLM_BASE=raccoon_url + "/api/web/llm/v2",
                  WB_RACCOON_AUTH_BASE=raccoon_url + "/api/web/auth/v1",
                  WB_RACCOON_POINTS_BASE=raccoon_url + "/api/web/points/v1")


class ProviderCompatibility(unittest.TestCase):
    @contextmanager
    def delegated(self, gw, bucket, *, billed=True, outbound=1):
        before = gw.hybrid_status()
        self.assertEqual(before["mode"], "native")
        self.assertCountEqual(before["native_routes"], NATIVE)
        rows = ledger(gw)
        yield
        after = gw.hybrid_status()
        self.assertEqual(after["generation"], before["generation"])
        calls = after["outbound_calls"] - before["outbound_calls"]
        if outbound is None:  # Provider discovery and credit reads can accompany inference.
            self.assertGreaterEqual(calls, 1)
        else:
            self.assertEqual(calls, outbound)
        self.assertEqual(after["outbound_errors"], before["outbound_errors"])
        expected = before["hits"]
        expected["delegate"][bucket] += 1
        self.assertEqual(after["hits"], expected)
        self.assertEqual((after["pending_settlements"], after["unresolved"]), (0, 0))
        current = ledger(gw)
        if not billed:
            self.assertEqual(current, rows)
            return
        self.assertEqual(len(current), len(rows) + 1)
        self.assertEqual(current[:-1], rows)
        self.assertEqual(current[-1]["outcome"], "completed")
        self.assertNotIn("gateway_event_id", current[-1])

    def test_gemini_unary_and_stream(self):
        with sandbox("go", native=NATIVE) as (gw, up), gw:
            before = gw.hybrid_status()
            status, result = request(gw, "/v1/chat/completions", CHAT, AUTH)
            self.assertEqual(status, 200, result)
            self.assertEqual(gw.hybrid_status()["hits"]["native"]["chat"],
                             before["hits"]["native"]["chat"] + 1)
            self.assertEqual(len(up.state.snapshot()["calls"]), 1)
            body = {"contents": [{"role": "user", "parts": [{"text": TEXT}]}]}
            for count, method in enumerate(("generateContent", "streamGenerateContent?alt=sse"), 2):
                with self.subTest(method=method):
                    prior = gw.hybrid_status()
                    status, reply = request(gw, f"/v1beta/models/{MODEL}:{method}", body, AUTH)
                    self.assertEqual(status, 200, reply)
                    self.assertEqual(isinstance(reply, list), method.startswith("stream"))
                    frames = reply if isinstance(reply, list) else [reply]
                    parts = [part for frame in frames for candidate in frame.get("candidates", [])
                             for part in candidate.get("content", {}).get("parts", [])]
                    self.assertEqual("".join(p.get("text", "") for p in parts), "tail-ok")
                    calls = up.state.snapshot()["calls"]
                    self.assertEqual(len(calls), count)
                    self.assertEqual(calls[-1]["model"], MODEL)
                    after = gw.hybrid_status()
                    self.assertEqual(after["hits"]["native"]["chat"], prior["hits"]["native"]["chat"] + 1)
                    self.assertEqual(after["outbound_calls"], prior["outbound_calls"])
                    self.assertEqual(len(ledger(gw)), count)
                    row = ledger(gw)[-1]
                    self.assertTrue(row["gateway_event_id"])
                    self.assertEqual((row["realm"], row["total_tokens"]), ("cn", calls[-1]["total_tokens"]))
                    self.assertAlmostEqual(row["credit"], calls[-1]["credit"])

    @contextmanager
    def media_gateway(self, *, settings=None, independent=False):
        with media_server() as server, sandbox("go", native=NATIVE, settings=settings, overrides={
                "WB_GATEWAY_DEEP": "1" if independent else "0",
                "WB_CN_CHAT_UPSTREAM": f"http://127.0.0.1:{server.server_port}"}) as (gw, up):
            catalog = Path(gw.env["WB_PROXY_CATALOG_DIR"])
            catalog.mkdir(exist_ok=True)
            models = [{"id": IMAGE, "name": IMAGE, "tags": ["text-to-image"]}]
            models.append({"id": VIDEO, "name": VIDEO, "tags": ["text-to-video"],
                           "videoGeneration": {"minSeconds": 3, "maxSeconds": 15,
                                               "resolutions": ["720P"], "defaultResolution": "720P",
                                               "defaultSeconds": 5, "maxPromptLength": 2500}})
            (catalog / "product-config-cn.json").write_text(json.dumps({"code": 0, "data": {"models": models}}))
            with gw:
                yield gw, server
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_embeddings(self):
        with self.media_gateway(settings={"embeddings": {"enabled": True}}) as (gw, server):
            body = {"model": "bge-m3", "input": ["first", "second"]}
            with self.delegated(gw, "other"):
                status, reply = request(gw, "/v1/embeddings", body, AUTH)
                self.assertEqual(status, 200, reply)
                self.assertEqual([item["embedding"] for item in reply["data"]], [[1, 0], [0, 1]])
            self.assertEqual([(path, json.loads(raw)) for path, raw in server.calls], [("/v2/embeddings", body)])
            row, = ledger(gw)
            self.assertEqual((row["kind"], row["total_tokens"], row["credit"]), ("embedding", 9, 0.125))

    def test_image_speech_and_transcription(self):
        # Audio is opt-in. Enable it only for this disposable positive fixture.
        settings = {"tts_enabled": True, "asr_enabled": True}
        with self.media_gateway(settings=settings) as (gw, server):
            with self.delegated(gw, "other"):
                body = dict(model=IMAGE, prompt="fixture image", response_format="b64_json")
                status, reply = request(gw, "/v1/images/generations", body, AUTH)
                self.assertEqual(status, 200, reply)
                self.assertEqual(reply["data"], [{"b64_json": _fake_raccoon.SAMPLE_PNG_B64}])
                self.assertEqual(json.loads(server.calls[-1][1])["prompt"], body["prompt"])
            with self.delegated(gw, "other"):
                body = json.dumps({"model": "tts-1", "input": "fixture speech"}).encode()
                status, mime, wav = binary_request(gw, "/v1/audio/speech", body, "application/json")
                self.assertEqual((status, mime), (200, "audio/wav"), wav[:300])
                with wave.open(io.BytesIO(wav)) as audio:
                    self.assertEqual(audio.getframerate(), 24000)
                    self.assertEqual(audio.readframes(audio.getnframes()), PCM)
                self.assertEqual(json.loads(server.calls[-1][1])["speech"]["input"], "fixture speech")
            with self.delegated(gw, "other"):
                form = (b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="sample.wav"'
                        b'\r\nContent-Type: audio/wav\r\n\r\n' + wav + b'\r\n--fixture--\r\n')
                status, mime, raw = binary_request(gw, "/v1/audio/transcriptions", form,
                                                "multipart/form-data; boundary=fixture")
                self.assertEqual((status, mime), (200, "application/json"), raw[:300])
                self.assertEqual(json.loads(raw), {"text": "local transcript"})
                self.assertIn(b'name="audio"', server.calls[-1][1])
                self.assertIn(wav, server.calls[-1][1])
            self.assertEqual([path for path, _ in server.calls],
                             ["/v2/images/generations", "/v2/audio/speech", "/agenttool/v1/asr"])
            self.assertEqual([(r["kind"], r["credit"]) for r in ledger(gw)],
                             [("image", 2.75), ("tts", 0), ("asr", 0)])

    def test_video_submit_status_and_signed_download(self):
        with self.media_gateway() as (gw, server):
            with self.delegated(gw, "other", outbound=3):
                body = dict(model=VIDEO, prompt="fixture clip", seconds="5")
                status, job = request(gw, "/v1/videos?wait=1", body, AUTH)
                self.assertEqual(status, 202, job)
                self.assertEqual(job["status"], "completed", job)
                self.assertEqual((job["model"], job["seconds"], job["credit"]), (VIDEO, "5", 12.5))
                self.assertEqual(json.loads(server.calls[-2][1])["task_id"], "fixture-job")
            with self.delegated(gw, "other", billed=False, outbound=0):
                status, detail = request(gw, "/v1/videos/" + job["id"], headers=AUTH)
                self.assertEqual((status, detail["id"], detail["status"]), (200, job["id"], "completed"))
                self.assertTrue(detail["url"].startswith("/v1/videos/" + job["id"] + "/content?"))
            with self.delegated(gw, "other", billed=False, outbound=0):
                self.assertEqual(binary_request(gw, detail["url"]), (200, "video/mp4", VIDEO_BYTES))
            self.assertEqual([path for path, _ in server.calls],
                             ["/v2/videos/generations", "/v2/videos/tasks", "/fixture.mp4"])
            self.assertEqual([(r["kind"], r["credit"]) for r in ledger(gw)], [("video", 12.5)])

    def test_provider_bound_keys(self):
        keys = [dict(id=name, realm=name, key=KEY + name, enabled=True) for name in ("codearts", "raccoon")]
        with ExitStack() as stack:
            ca_server, ca_url, ca = _fake_codearts.start_server()
            stack.callback(_fake_codearts.stop_server, ca_server)
            rac_server, rac, rac_url = _fake_raccoon.start_server()
            stack.callback(_fake_raccoon.stop_server, rac_server)
            gw, up = stack.enter_context(sandbox("go", native=NATIVE, settings={"api_keys": keys}))
            configure_providers(gw, ca_url, ca, rac_url)
            stack.enter_context(gw)
            initial = gw.hybrid_status()["outbound_calls"]
            initial_requests = len(ca.requests) + len(rac.requests)
            counts = {"codearts": 0, "raccoon": 0}
            for name, model, text, tokens in (("codearts", "GLM-5.2", ca.chat_text, 5),
                                              ("raccoon", "sn-kimi-k3", rac.chat_text, 18)):
                headers = {"X-Api-Key": KEY + name}
                for bucket, path, body in (
                    ("chat", "/v1/chat/completions", dict(CHAT, model=model)),
                    ("responses", "/v1/responses", dict(model=model, input=TEXT)),
                    ("messages", "/v1/messages", dict(CHAT, model=model, max_tokens=128)),
                ):
                    with self.subTest(provider=name, path=path), self.delegated(gw, bucket, outbound=None):
                        status, reply = request(gw, path, body, headers)
                        self.assertEqual(status, 200, reply)
                        if bucket == "chat":
                            output = reply["choices"][0]["message"]["content"]
                        elif bucket == "responses":
                            output = reply["output_text"]
                        else:
                            output = "".join(p["text"] for p in reply["content"] if p["type"] == "text")
                        self.assertEqual(output, text)
                        counts[name] += 1
                        self.assertEqual(sum(r["path"] == "/api/v2/chat/completions" for r in ca.requests),
                                         counts["codearts"])
                        self.assertEqual(rac.requests.count(("POST", "/api/web/llm/v2/chat/completions")),
                                         counts["raccoon"])
                        row = ledger(gw)[-1]
                        self.assertEqual((row["realm"], row["key"], row["total_tokens"]), (name, name, tokens))
            self.assertEqual(counts, {"codearts": 3, "raccoon": 3})
            for call in ca.requests:
                if call["path"] == "/api/v2/chat/completions":
                    headers = call["headers"]
                    self.assertEqual(headers["host"], ca_url.split("://")[1])
                    self.assertEqual(headers["x-sdk-content-sha256"],
                                     hashlib.sha256(call["body"].encode()).hexdigest())
                    self.assertTrue(headers["authorization"].startswith("SDK-HMAC-SHA256 "))
                    self.assertTrue(headers["chat-id"] and headers["session-id"])
                    self.assertFalse(any(k.startswith("x-wb-") for k in headers))
            self.assertTrue(rac.last_chat_headers["Authorization"].startswith("Bearer "))
            self.assertFalse(any(k.lower().startswith("x-wb-") for k in rac.last_chat_headers))
            for action, target in (("generations", "gen"), ("edits", "edits")):
                body = dict(model="raccoon-image-gen", prompt="fixture", response_format="b64_json")
                if action == "edits":
                    body["image"] = "data:image/png;base64," + _fake_raccoon.SAMPLE_PNG_B64
                with self.subTest(action=action), self.delegated(gw, "other"):
                    status, reply = request(gw, "/v1/images/" + action, body, {"X-Api-Key": KEY + "raccoon"})
                    self.assertEqual(status, 200, reply)
                    self.assertEqual(reply["data"][0]["b64_json"], _fake_raccoon.SAMPLE_PNG_B64)
                    self.assertEqual(rac.requests.count(("POST", "/api/web/llm/v2/images/" + target)), 1)
                    if action == "edits":
                        self.assertIn(base64.b64decode(_fake_raccoon.SAMPLE_PNG_B64), rac.last_raw_body)
                    row = ledger(gw)[-1]
                    self.assertEqual((row["kind"], row["realm"]), ("image", "raccoon"))
            self.assertEqual(gw.hybrid_status()["outbound_calls"] - initial,
                             len(ca.requests) + len(rac.requests) - initial_requests)
            self.assertEqual(up.state.snapshot()["total_calls"], 0)


if __name__ == "__main__":
    unittest.main()
