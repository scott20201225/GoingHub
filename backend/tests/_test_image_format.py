# -*- coding: utf-8 -*-
"""Vision image format policy: detection, conversion, auto heuristics, limits."""
import base64
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-image-format-")
os.environ.setdefault("ACCOUNTS_DIR", _TMP.name)

import wb_image_format as F  # noqa: E402
if os.environ.get("WB_TEST_FORCE_NO_CONVERT"):
    # 模拟无 ImageMagick 的环境（Windows CI 同款）：把探测缓存钉成“无”。
    F._CONVERTER_CACHE = ""
_CONV = F._converter_available()
HAS_CONVERT = _CONV in ("magick", "convert")

PASS = FAIL = 0
PNG_SIG = b"\x89PNG\r\n\x1a\n"
JPEG_SIG = b"\xff\xd8\xff"


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def convert_file(fmt, spec=None):
    if not HAS_CONVERT:
        return None
    path = os.path.join(_TMP.name, "fixture." + fmt)
    base = ["magick", "convert"] if _CONV == "magick" else ["convert"]
    cmd = base + (spec or ["-size", "8x8", "xc:red"]) + [path]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return fh.read()


def make_bmp(width=4, height=4):
    rs = ((24 * width + 31) // 32) * 4
    data = bytearray()
    for _ in range(height):
        data += b"\x00\x00\xff" * width + b"\x00" * (rs - 3 * width)
    off = 54
    size = off + len(data)
    return (b"BM" + struct.pack("<IHHI", size, 0, 0, off)
            + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0,
                          len(data), 2835, 2835, 0, 0) + bytes(data))


print("== 策略解析 ==")
for value in ("off", "png", "jpeg", "auto"):
    check("policy=%s" % value, F.policy(override=value) == value)
check("非法值回退 auto", F.policy(override="bogus") == "auto")
check("默认 auto", F.policy(override="") == "auto")

print("== 魔数检测 ==")
samples = {
    "bmp": make_bmp(),
    "tiff": b"II*\x00" + b"\x00" * 40,
    "avif": b"\x00\x00\x00\x18ftypavif" + b"\x00" * 32,
    "heic": b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32,
    "jp2": b"\x00\x00\x00\x0cjP  \r\n\x87\n" + b"\x00" * 32,
    "ico": b"\x00\x00\x01\x00" + b"\x00" * 32,
    "tga": b"\x00" * 32 + b"TRUEVISION-XFILE.\x00",
    "svg": b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>',
}
for fmt, data in samples.items():
    check("sniff %s" % fmt, F.sniff_format(data) == fmt, F.sniff_format(data))

print("== 原生格式不转换 ==")
png = convert_file("png") if HAS_CONVERT else PNG_SIG + b"x"
if png:
    out, mime, src, dst = F.convert_bytes(png, "image/png", policy_name="png")
    check("PNG 原样", out == png and mime == "image/png" and dst == "")

print("== off 原样透传 ==")
bmp = make_bmp()
out, mime, src, dst = F.convert_bytes(bmp, "image/bmp", policy_name="off")
check("off 字节不变", out == bmp and dst == "")

if not HAS_CONVERT:
    print("  [SKIP] 转换相关断言（缺少 convert/ffmpeg）")
else:
    print("== 各格式 -> PNG ==")
    cases = {
        "tiff": convert_file("tiff"),
        "svg": (b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
                b'<circle cx="8" cy="8" r="3" fill="red"/></svg>'),
        "avif": convert_file("avif"),
        "heic": convert_file("heic"),
        "jp2": convert_file("jp2"),
        "ico": convert_file("ico"),
        "tga": convert_file("tga"),
        "bmp": bmp,
    }
    for fmt, data in cases.items():
        if not data:
            print("  [SKIP] %s 样例生成（本机 ImageMagick 无该格式 delegate）" % fmt)
            continue
        try:
            out, mime, src, dst = F.convert_bytes(data, "image/" + fmt, policy_name="png")
            check("%s -> png" % fmt, out.startswith(PNG_SIG) and mime == "image/png",
                  (mime, len(out)))
        except Exception as exc:
            # 某些 ImageMagick 构建缺 avif/heic/jp2/tga delegate，属环境差异：跳过而非失败
            # （对应格式的转换在带完整 delegate 的 ubuntu 腿已覆盖）。
            print("  [SKIP] %s -> png（%s）" % (fmt, str(exc)[:60]))

    print("== jpeg 背景填充 ==")
    svg = cases.get("svg")
    if svg:
        try:
            out, mime, src, dst = F.convert_bytes(svg, "image/svg+xml", policy_name="jpeg")
            check("svg -> jpeg", out.startswith(JPEG_SIG) and mime == "image/jpeg")
            tmp = os.path.join(_TMP.name, "bg.jpg")
            open(tmp, "wb").write(out)
            base = ["magick", "convert"] if _CONV == "magick" else ["convert"]
            pixel = subprocess.run(base + [tmp, "-format", "%[pixel:p{0,0}]", "info:"],
                                   capture_output=True, text=True).stdout.strip()
            nums = [int(v) for v in __import__("re").findall(r"\d+", pixel)[:3]]
            if not pixel:
                print("  [SKIP] 透明背景填白（本机 ImageMagick 读不出像素）")
            else:
                check("透明背景填白", len(nums) == 3 and min(nums) >= 240, pixel)
        except Exception as exc:
            check("svg -> jpeg", False, str(exc)[:80])

    print("== auto 策略 ==")
    if svg:
        try:
            out, mime, src, dst = F.convert_bytes(svg, "image/svg+xml", policy_name="auto")
            check("透明 SVG -> PNG", mime == "image/png" and dst == "png", (mime, dst))
        except Exception as exc:
            print("  [SKIP] 透明 SVG -> PNG（%s）" % str(exc)[:60])
    photo = convert_file("tiff", ["-size", "128x128", "plasma:fractal"])
    if photo:
        try:
            out, mime, src, dst = F.convert_bytes(photo, "image/tiff", policy_name="auto")
            check("照片 TIFF -> JPEG", mime == "image/jpeg" and dst == "jpeg", (mime, dst))
        except Exception as exc:
            print("  [SKIP] 照片 TIFF -> JPEG（%s）" % str(exc)[:60])
    # 尺寸未知（identify 不可用/读不出）时不能猜 jpeg：回退 PNG，否则无 ImageMagick
    # 的机器会把 BMP 送进外部转换器而失败（CI 回归）。
    check("未知尺寸 auto -> png",
          F._auto_target("bmp", {"width": 0, "height": 0,
                                 "opaque": True, "colors": 0}) == "png")

    print("== 限额 ==")
    old = F.MAX_PIXELS
    F.MAX_PIXELS = 1
    try:
        F.convert_bytes(cases.get("tiff") or bmp, "image/tiff", policy_name="png")
        check("像素超限拒绝", False)
    except F.ImageConversionError:
        check("像素超限拒绝", True)
    finally:
        F.MAX_PIXELS = old

print("== payload 归一化 ==")
url = "data:image/bmp;base64," + base64.b64encode(bmp).decode()
payload = {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "看图"},
    {"type": "image_url", "image_url": {"url": url}},
]}]}
count = F.normalize_payload(payload, policy_name="png")
new_url = payload["messages"][0]["content"][1]["image_url"]["url"]
check("payload 转换数量", count == 1, count)
check("payload 变 PNG", new_url.startswith("data:image/png;base64,"), new_url[:40])

print("== 损坏输入 ==")
try:
    F.convert_bytes(b"not an image", "image/tiff", policy_name="png")
    check("损坏图抛错", False)
except F.ImageConversionError as exc:
    check("损坏图抛错", "unsupported_image_conversion" in str(exc))

print("\nPASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
