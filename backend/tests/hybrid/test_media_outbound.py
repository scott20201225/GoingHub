"""M6, synthetic loopback only. Verify the Go hop separately from delegation."""
import base64
from contextlib import contextmanager
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request
import wave

if __package__:
    from . import test_provider_compat as fixtures
    from .test_compatibility import AUTH, request, sandbox
else:
    import test_provider_compat as fixtures
    from test_compatibility import AUTH, request, sandbox

import wb_media
import wb_media_client as media

SIGNED = "?part=1%2B2%2F3&part=z%3D"
REFERENCE = b"local-reference\x00\xff"
IMAGE_BYTES = b"\x89PNG\r\n\x1a\nfixture"


class MediaOrigin(fixtures.MediaHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        # Record only presence of credentials, never their contents.
        self.server.wire.append((self.command, self.path, bool(self.headers.get("Authorization")),
                                 any(k.lower().startswith("x-wb-internal-") or k.lower() == "x-wb-plan"
                                     for k in self.headers)))
        return True

    def reply(self, code, data=b"", location=None):
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path not in (media.IMAGE_EDITS_PATH, media.UPLOAD_PRESIGN_PATH):
            return super().do_POST()
        self.server.calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
        if self.path == media.UPLOAD_PRESIGN_PATH:
            data = {"items": [{"upload_url": self.server.base + "/upload" + SIGNED,
                               "download_url": self.server.base + "/reference" + SIGNED}]}
        else:
            data = {"data": [{"url": self.server.base + "/redirect" + SIGNED}],
                    "usage": {"credit": 1.25}}
        self.reply(200, json.dumps({"code": 0, "data": data}).encode())

    def do_GET(self):
        if self.path == "/redirect" + SIGNED:
            return self.reply(302, location="/image" + SIGNED)
        if self.path == "/image" + SIGNED:
            return self.reply(200, IMAGE_BYTES)
        return super().do_GET()

    def do_PUT(self):
        self.server.calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
        self.reply(204 if self.path == "/upload" + SIGNED else 400)


class MediaTransportPolicy(unittest.TestCase):
    def setUp(self):
        self.account = SimpleNamespace(proxy="http://127.0.0.1:1",
                                       chat_base_url=lambda: "http://127.0.0.1:2",
                                       headers=lambda **kw: {"Authorization": "Bearer local-fixture"})

    def test_catalog_proxy_timeout_and_python_fallback(self):
        response = io.BytesIO(b'{"code":0,"data":{"models":[]}}')
        with mock.patch.object(media.wb_accounts, "urlopen", return_value=response) as python_open, \
                mock.patch.object(media.wb_go_outbound, "urlopen",
                                  wraps=media.wb_go_outbound.urlopen) as dispatch:
            self.assertEqual(media.fetch_media_models(self.account, timeout=7), [])
        dispatch.assert_called_once()
        req, = dispatch.call_args.args
        self.assertIsInstance(req, urllib.request.Request)
        self.assertEqual(req.full_url, self.account.chat_base_url() + media.CONFIG_PATH)
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(dispatch.call_args.kwargs["proxy"], self.account.proxy)
        self.assertEqual(dispatch.call_args.kwargs["timeout"], 7)
        python_open.assert_called_once_with(req, timeout=7, proxy=self.account.proxy)

    def test_failed_post_does_not_retry_or_forward_credentials(self):
        url = self.account.chat_base_url() + media.VIDEO_GENERATIONS_PATH
        for code, expected in ((302, "UPSTREAM"), (400, "REJECTED")):
            error = urllib.error.HTTPError(url, code, "fixture", {"Location": "http://127.0.0.1:3/other"},
                                           io.BytesIO(b'{"code":1,"msg":"fixture"}'))
            with self.subTest(code=code), error, \
                    mock.patch.object(media.wb_go_outbound, "active", return_value=True), \
                    mock.patch.object(media.wb_go_outbound, "urlopen", side_effect=error) as dispatch, \
                    mock.patch.object(media.wb_accounts, "urlopen") as python_open:
                with self.assertRaises(wb_media.MediaError) as caught:
                    media.submit_video(self.account, {"prompt": "single submission"})
                self.assertEqual(caught.exception.code, expected)
                dispatch.assert_called_once()
                python_open.assert_not_called()


class MediaOutbound(unittest.TestCase):
    @contextmanager
    def gateway(self):
        with fixtures.media_server() as origin:
            origin.RequestHandlerClass = MediaOrigin
            origin.base = f"http://127.0.0.1:{origin.server_port}"
            origin.wire = []
            with sandbox("go", native=fixtures.NATIVE,
                         settings={"tts_enabled": True, "asr_enabled": True},
                         overrides={"WB_CN_CHAT_UPSTREAM": origin.base}) as (gw, unused):
                catalog = Path(gw.env["WB_PROXY_CATALOG_DIR"])
                catalog.mkdir(exist_ok=True)
                models = [{"id": fixtures.IMAGE, "name": fixtures.IMAGE,
                           "tags": ["text-to-image", "image-to-image"]},
                          {"id": fixtures.VIDEO, "name": fixtures.VIDEO, "tags": ["text-to-video"],
                           "videoGeneration": {"minSeconds": 3, "maxSeconds": 15,
                                               "resolutions": ["720P"], "defaultResolution": "720P",
                                               "defaultSeconds": 5, "maxReferenceVideos": 1}}]
                (catalog / "product-config-cn.json").write_text(
                    json.dumps({"code": 0, "data": {"models": models}}), encoding="utf8")
                with gw:
                    yield gw, origin
                    self.assertEqual(unused.state.snapshot()["total_calls"], 0)

    @contextmanager
    def outbound(self, gw, origin, expected):
        before = gw.hybrid_status()
        start = len(origin.wire)
        yield
        after = gw.hybrid_status()
        self.assertEqual(after["generation"], before["generation"])
        self.assertEqual(after["outbound_calls"] - before["outbound_calls"], len(expected))
        self.assertEqual(after["outbound_active"], 0)
        self.assertEqual(after["outbound_errors"], before["outbound_errors"])
        self.assertEqual(origin.wire[start:], [(*item, False) for item in expected])

    def test_images_and_video(self):
        with self.gateway() as (gw, origin):
            image = dict(model=fixtures.IMAGE, prompt="合成素材", response_format="b64_json")
            with self.outbound(gw, origin, [("POST", media.IMAGE_GENERATIONS_PATH, True)]):
                status, reply = request(gw, "/v1/images/generations", image, AUTH)
                self.assertEqual(status, 200, reply)
                self.assertTrue(reply["data"][0]["b64_json"])
                self.assertEqual(json.loads(origin.calls[-1][1])["prompt"], image["prompt"])
            image["image"] = "data:image/png;base64," + reply["data"][0]["b64_json"]
            with self.outbound(gw, origin, [("POST", media.IMAGE_EDITS_PATH, True),
                                            ("GET", "/redirect" + SIGNED, False),
                                            ("GET", "/image" + SIGNED, False)]):
                status, reply = request(gw, "/v1/images/edits", image, AUTH)
                self.assertEqual(status, 200, reply)
                self.assertEqual(base64.b64decode(reply["data"][0]["b64_json"]), IMAGE_BYTES)
            with self.outbound(gw, origin, []):
                image["image"] = origin.base + "/redirect" + SIGNED
                self.assertEqual(request(gw, "/v1/images/edits", image, AUTH)[0], 400)
            with self.outbound(gw, origin, [("POST", media.UPLOAD_PRESIGN_PATH, True),
                                            ("PUT", "/upload" + SIGNED, False),
                                            ("POST", media.VIDEO_GENERATIONS_PATH, True),
                                            ("POST", media.VIDEO_TASKS_PATH, True),
                                            ("GET", "/fixture.mp4", False)]):
                ref = "data:video/mp4;base64," + base64.b64encode(REFERENCE).decode()
                video = dict(model=fixtures.VIDEO, prompt="clip", seconds="5", reference_videos=[ref])
                status, job = request(gw, "/v1/videos?wait=1", video, AUTH)
                self.assertEqual(status, 202, job)
                self.assertEqual(job["status"], "completed", job)
                calls = dict(origin.calls)
                self.assertEqual(calls["/upload" + SIGNED], REFERENCE)
                self.assertEqual(json.loads(calls[media.VIDEO_GENERATIONS_PATH])["reference_videos"],
                                 [{"video_url": origin.base + "/reference" + SIGNED}])
            self.assertEqual([r["credit"] for r in fixtures.ledger(gw)], [2.75, 1.25, 12.5])

    def test_audio(self):
        with self.gateway() as (gw, origin):
            with self.outbound(gw, origin, [("POST", "/v2/audio/speech", True)]):
                data = json.dumps({"model": "tts-1", "input": "speech"}).encode()
                status, mime, wav = fixtures.binary_request(gw, "/v1/audio/speech", data, "application/json")
                self.assertEqual((status, mime), (200, "audio/wav"))
                with wave.open(io.BytesIO(wav)) as audio:
                    self.assertEqual(audio.readframes(audio.getnframes()), fixtures.PCM)
            with self.outbound(gw, origin, [("POST", "/agenttool/v1/asr", True)]):
                form = (b'--local\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"'
                        b'\r\nContent-Type: audio/wav\r\n\r\n' + wav + b'\r\n--local--\r\n')
                status, _, raw = fixtures.binary_request(gw, "/v1/audio/transcriptions", form,
                                                         "multipart/form-data; boundary=local")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw), {"text": "local transcript"})
                self.assertIn(wav, origin.calls[-1][1])
            self.assertEqual([r["kind"] for r in fixtures.ledger(gw)], ["tts", "asr"])


if __name__ == "__main__":
    unittest.main()
