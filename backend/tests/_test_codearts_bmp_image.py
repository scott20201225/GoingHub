"""CodeArts: image/bmp must be converted to PNG before the upstream sees it.

CodeArts deepseek only accepts gif/jpeg/jpg/png/webp; BMP is rejected with
400 "Unsupported file type image/bmp". The gateway normalizes it in
build_chat_body, so these assertions cover both the codec and the request
shape (OpenAI image_url and Anthropic image.source).
"""
import base64
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-codearts-bmp-")
os.environ.setdefault("ACCOUNTS_DIR", _TMP.name)

import wb_codearts as C  # noqa: E402
import wb_image_format as F  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def make_bmp(width=2, height=2, bpp=24):
    row_size = ((bpp * width + 31) // 32) * 4
    data = bytearray()
    for row in (b"\xff\x00\x00" * width, b"\x00\xff\x00" * width):
        data += row + b"\x00" * (row_size - len(row))
    offset = 54
    size = offset + len(data)
    file_header = b"BM" + struct.pack("<IHHI", size, 0, 0, offset)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, bpp, 0,
                       len(data), 2835, 2835, 0, 0)
    return bytes(file_header + info + data)


def dims(png):
    return struct.unpack_from(">II", png, 16)


print("== BMP -> PNG ==")
bmp = make_bmp()
png, mime, src, dst = F.convert_bytes(bmp, "image/bmp")
check("PNG 签名", png[:8] == b"\x89PNG\r\n\x1a\n")
check("尺寸 2x2", dims(png) == (2, 2), dims(png))
check("输出是合法 zlib PNG 块",
      b"IHDR" in png[:40] and b"IDAT" in png and png.endswith(b"IEND\xaeB`\x82"))
check("MIME 变 png", mime == "image/png", mime)

print("== OpenAI image_url ==")
url = "data:image/bmp;base64," + base64.b64encode(bmp).decode()
messages = [{"role": "user", "content": [
    {"type": "text", "text": "看图"},
    {"type": "image_url", "image_url": {"url": url}},
]}]
changed = C._normalize_bmp_images(messages)
out = messages[0]["content"][1]["image_url"]["url"]
check("替换数量", changed == 1, changed)
check("改成 image/png", out.startswith("data:image/png;base64,"), out[:40])

print("== Anthropic image.source ==")
msgs2 = [{"role": "user", "content": [
    {"type": "image", "source": {"type": "base64", "media_type": "image/bmp",
                                 "data": base64.b64encode(bmp).decode()}},
]}]
changed2 = C._normalize_bmp_images(msgs2)
check("Anthropic 也被转码", changed2 == 1, changed2)
check("Anthropic 输出 png",
      msgs2[0]["content"][0]["source"]["media_type"] == "image/png",
      msgs2[0]["content"][0]["source"].get("media_type"))

print("== build_chat_body 集成 ==")
body = C.build_chat_body({"model": "deepseek-v4.1-flash-1017",
                          "messages": messages, "stream": True}, None)
part = body["messages"][0]["content"][1]["image_url"]["url"]
check("请求体里是 png", part.startswith("data:image/png;base64,"), part[:40])

print("== PNG 不重复转换 ==")
msgs4 = [{"role": "user", "content": [
    {"type": "image_url", "image_url": {"url": part}}]}]
check("PNG 保持原样", C._normalize_bmp_images(msgs4) == 0)

print("== 损坏 BMP ==")
try:
    C._normalize_bmp_images([{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/bmp;base64,AAAA"}}]}])
    check("应抛 CodeArtsBadRequest", False)
except C.CodeArtsBadRequest as exc:
    check("应抛 CodeArtsBadRequest", "图片格式转换失败" in str(exc), str(exc)[:60])

print("\nPASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
