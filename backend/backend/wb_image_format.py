# -*- coding: utf-8 -*-
"""Vision image format compatibility.

Some model providers only accept png/jpeg/webp/gif. This module detects the
real format from magic bytes (never the extension alone) and converts the
unsupported union (TIFF/SVG/AVIF/HEIC/BMP/JP2/ICO/TGA) according to
``image_format_policy`` (off/png/jpeg/auto).

Conversion prefers ImageMagick (``convert``); ffmpeg is a fallback for common
formats. No Python image library is required, so the portable bundle does not
grow a new dependency. BMP also has a stdlib fast path.
"""
import base64
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib

POLICIES = ("off", "png", "jpeg", "auto")
DEFAULT_POLICY = "auto"
POLICY_ENV = "IMAGE_FORMAT_POLICY"


def _creation_flags():
    """CREATE_NO_WINDOW on Windows so convert/ffmpeg never flash a console.

    pythonw（看门狗拉起的网关）没有控制台，控制台子进程会新建可见窗口——
    实测 capture_output 管道接走 stdio 也挡不住，必须显式加此标志。
    有控制台时也无害：stdio 走管道，行为与原来逐字节一致。
    """
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

#: Formats the providers already accept; leave untouched.
NATIVE_FORMATS = ("png", "jpeg", "gif", "webp")
#: Formats we convert when policy != off.
TARGET_FORMATS = ("tiff", "svg", "avif", "heic", "heif", "bmp", "jp2", "ico", "tga")

FORMAT_BY_MIME = {
    "image/png": "png", "image/jpeg": "jpeg", "image/jpg": "jpeg",
    "image/gif": "gif", "image/webp": "webp",
    "image/tiff": "tiff", "image/tif": "tiff",
    "image/svg+xml": "svg", "image/svg": "svg",
    "image/avif": "avif",
    "image/heic": "heic", "image/heif": "heic",
    "image/bmp": "bmp", "image/x-ms-bmp": "bmp", "image/x-bmp": "bmp",
    "image/jp2": "jp2", "image/jpeg2000": "jp2", "image/jpx": "jp2",
    "image/x-icon": "ico", "image/vnd.microsoft.icon": "ico", "image/ico": "ico",
    "image/x-tga": "tga", "image/tga": "tga",
}
MIME_BY_FORMAT = {
    "png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "tiff": "image/tiff", "svg": "image/svg+xml",
    "avif": "image/avif", "heic": "image/heic", "bmp": "image/bmp",
    "jp2": "image/jp2", "ico": "image/x-icon", "tga": "image/x-tga",
}
EXT_BY_FORMAT = {"png": "png", "jpeg": "jpg", "gif": "gif", "webp": "webp",
                 "tiff": "tiff", "svg": "svg", "avif": "avif", "heic": "heic",
                 "bmp": "bmp", "jp2": "jp2", "ico": "ico", "tga": "tga"}

#: Limits protect against decompression bombs / memory exhaustion.
MAX_INPUT_BYTES = int(os.environ.get("IMAGE_CONVERT_MAX_BYTES", str(32 * 1024 * 1024)))
MAX_PIXELS = int(os.environ.get("IMAGE_CONVERT_MAX_PIXELS", str(40_000_000)))
CONVERT_TIMEOUT = float(os.environ.get("IMAGE_CONVERT_TIMEOUT", "20"))
JPEG_QUALITY = int(os.environ.get("IMAGE_CONVERT_JPEG_QUALITY", "85"))
JPEG_BACKGROUND = os.environ.get("IMAGE_CONVERT_JPEG_BACKGROUND", "white")
_SEMAPHORE = threading.BoundedSemaphore(int(os.environ.get("IMAGE_CONVERT_CONCURRENCY", "2")))
_LOGGER = None


class ImageConversionError(Exception):
    def __init__(self, src, dst, reason):
        self.src, self.dst, self.reason = src, dst, reason
        super().__init__("unsupported_image_conversion: %s -> %s %s"
                         % (src, dst, reason))


def set_logger(fn):
    global _LOGGER
    _LOGGER = fn


def _emit(event):
    if _LOGGER is None:
        return
    try:
        _LOGGER(event)
    except Exception:
        pass


def policy(accounts_dir=None, override=None):
    """Resolve off/png/jpeg/auto. Env wins over settings; bad values fall back."""
    raw = override
    if raw is None:
        raw = os.environ.get(POLICY_ENV)
    if raw is None or str(raw).strip() == "":
        try:
            import wb_settings
            raw = wb_settings.image_format_policy(accounts_dir) if accounts_dir else DEFAULT_POLICY
        except Exception:
            raw = DEFAULT_POLICY
    value = str(raw or "").strip().lower()
    if value not in POLICIES:
        _emit({"event": "image_format_policy_invalid", "value": str(raw)[:32],
               "fallback": DEFAULT_POLICY})
        return DEFAULT_POLICY
    return value


def format_from_mime(mime):
    return FORMAT_BY_MIME.get(str(mime or "").split(";")[0].strip().lower(), "")


def sniff_format(data, declared_mime=""):
    """Magic-byte detection; declared MIME only breaks ties (TGA/HEIF brands)."""
    if not data:
        return format_from_mime(declared_mime)
    head = data[:64]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"BM"):
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n":
        return "jp2"
    if head[:4] == b"\x00\x00\x01\x00":
        return "ico"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis",
                     b"hevm", b"hevs", b"mif1", b"msf1"):
            return "heic"
    text = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if text.startswith(b"<?xml") or text.startswith(b"<svg") or b"<svg" in text:
        return "svg"
    if data[-18:] == b"TRUEVISION-XFILE.\x00":
        return "tga"
    declared = format_from_mime(declared_mime)
    if declared == "tga" and len(data) >= 18:
        return "tga"
    return declared


# ---------------------------------------------------------------- PNG writer
def _png_chunk(tag, payload):
    return (struct.pack(">I", len(payload)) + tag + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))


def _png_encode(width, height, rows, has_alpha):
    color_type = 6 if has_alpha else 2
    raw = bytearray()
    for row in rows:
        raw.append(0)
        raw.extend(row)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _png_chunk(b"IEND", b""))


def _bmp_to_png(data):
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError("not a BMP file")
    offset = struct.unpack_from("<I", data, 10)[0]
    header = struct.unpack_from("<I", data, 14)[0]
    width = struct.unpack_from("<i", data, 18)[0]
    height = struct.unpack_from("<i", data, 22)[0]
    planes = struct.unpack_from("<H", data, 26)[0]
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0] if header >= 40 else 0
    if planes != 1 or width <= 0 or height == 0 or compression not in (0, 3) or bpp not in (24, 32):
        raise ValueError("unsupported BMP variant")
    topdown = height < 0
    height = abs(height)
    row_size = ((bpp * width + 31) // 32) * 4
    if offset + row_size * height > len(data):
        raise ValueError("truncated BMP")
    rows, alpha_used, has_alpha = [], False, bpp == 32
    for y in range(height):
        src_y = y if topdown else height - 1 - y
        base = offset + src_y * row_size
        row = bytearray()
        for x in range(width):
            pos = base + x * (bpp // 8)
            b, g, r = data[pos], data[pos + 1], data[pos + 2]
            if bpp == 32:
                a = data[pos + 3]
                alpha_used = alpha_used or bool(a)
                row.extend((r, g, b, a))
            else:
                row.extend((r, g, b))
        rows.append(bytes(row))
    if has_alpha and not alpha_used:
        rows = [bytes(v for i, v in enumerate(row) if i % 4 != 3) for row in rows]
        has_alpha = False
    return _png_encode(width, height, rows, has_alpha)


# ---------------------------------------------------------------- conversion
def _identify(path):
    fmt = "%w %h %[opaque] %[colors]"
    attempts = []
    if shutil.which("identify"):
        attempts.append(["identify", "-format", fmt + "\n", path + "[0]"])
    conv = _converter_available()
    if conv == "magick":
        attempts.append(["magick", "identify", "-format", fmt + "\n", path + "[0]"])
        attempts.append(["magick", path + "[0]", "-format", fmt, "info:"])
    elif conv == "convert":
        attempts.append(["convert", path + "[0]", "-format", fmt, "info:"])
    last = "identify failed"
    for cmd in attempts:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=CONVERT_TIMEOUT,
                                  creationflags=_creation_flags())
        except Exception as exc:
            last = str(exc)[:160]
            continue
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            parts = out.splitlines()[0].split()
            if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit():
                opaque, colors = parts[2], parts[3]
                return {"width": int(parts[0]), "height": int(parts[1]),
                        "opaque": opaque.lower() == "true",
                        "colors": int(colors) if colors.isdigit() else 0}
        last = (proc.stderr or "identify failed").strip()[:160]
    raise RuntimeError(last)


def _auto_target(fmt, info):
    if not info["opaque"]:
        return "png"
    if fmt in ("svg", "ico"):
        return "png"
    # 尺寸未知（identify 不可用或读不出）时无法判断照片/线条图，回退 PNG：
    # PNG 无外部编码器依赖、无损且体积可控，比在无 ImageMagick 环境里猜 jpeg 更安全。
    if not info.get("width") or not info.get("height"):
        return "png"
    if info["colors"] and info["colors"] <= 4096:
        return "png"           # screenshot / UI / line art / text
    return "jpeg"


_CONVERTER_CACHE = None


def _converter_available():
    """Return 'magick' / 'convert' / 'ffmpeg' / None, ImageMagick verified.

    注意：Windows 自带 NTFS 的 convert.exe（同名），不能只看 shutil.which；
    必须 `-version` 输出里含 "ImageMagick" 才算数。ImageMagick 7 优先用 `magick`。
    """
    global _CONVERTER_CACHE
    if _CONVERTER_CACHE is not None:
        return _CONVERTER_CACHE or None
    chosen = ""
    if shutil.which("magick"):
        chosen = "magick"
    else:
        cvt = shutil.which("convert")
        if cvt:
            try:
                proc = subprocess.run([cvt, "-version"], capture_output=True,
                                      timeout=5, creationflags=_creation_flags())
                blob = (proc.stdout or b"") + (proc.stderr or b"")
                if b"ImageMagick" in blob:
                    chosen = "convert"
            except Exception:
                pass
    if not chosen and shutil.which("ffmpeg"):
        chosen = "ffmpeg"
    _CONVERTER_CACHE = chosen
    return chosen or None


def _convert(data, src, dst, info):
    """ImageMagick 优先，失败时 ffmpeg 兜底（BMP 另有 stdlib 快路径）。"""
    if src == "bmp" and dst == "png":
        return _bmp_to_png(data)
    work = tempfile.mkdtemp(prefix="wbimg-")
    src_path = os.path.join(work, "in." + EXT_BY_FORMAT.get(src, "img"))
    dst_path = os.path.join(work, "out." + EXT_BY_FORMAT[dst])
    try:
        with open(src_path, "wb") as fh:
            fh.write(data)
        source = src_path + ("[0]" if src in ("tiff", "ico") else "")
        conv = _converter_available()
        if conv in ("magick", "convert"):
            cmd = ([conv, "convert"] if conv == "magick" else ["convert"])
            cmd += ["-limit", "memory", "256MiB", "-limit", "map", "512MiB", source]
            if dst == "jpeg":
                cmd += ["-background", JPEG_BACKGROUND, "-alpha", "remove", "-alpha", "off",
                        "-quality", str(JPEG_QUALITY)]
            cmd.append(dst_path)
            proc = subprocess.run(cmd, capture_output=True,
                                  timeout=CONVERT_TIMEOUT,
                                  creationflags=_creation_flags())
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or b"convert failed").decode("utf-8", "replace").strip()[:160])
        elif conv == "ffmpeg":
            codec = "png" if dst == "png" else "mjpeg"
            proc = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src_path,
                                   "-frames:v", "1", "-c:v", codec, dst_path],
                                  capture_output=True, timeout=CONVERT_TIMEOUT,
                                  creationflags=_creation_flags())
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or b"ffmpeg failed").decode("utf-8", "replace").strip()[:160])
        else:
            raise RuntimeError("no image converter available (convert/ffmpeg)")
        with open(dst_path, "rb") as fh:
            return fh.read()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def convert_bytes(data, declared_mime="", policy_name=None, accounts_dir=None):
    """Return (data, mime, src_format, dst_format or '') after policy handling."""
    policy_name = policy_name or policy(accounts_dir)
    src = sniff_format(data, declared_mime)
    if not src or policy_name == "off" or src in NATIVE_FORMATS:
        return data, MIME_BY_FORMAT.get(src, declared_mime or "application/octet-stream"), src, ""
    if src not in TARGET_FORMATS:
        return data, MIME_BY_FORMAT.get(src, declared_mime or "application/octet-stream"), src, ""
    if len(data) > MAX_INPUT_BYTES:
        raise ImageConversionError(src, policy_name, "input exceeds %d bytes" % MAX_INPUT_BYTES)
    if _converter_available() is None and not (src == "bmp"):
        raise ImageConversionError(src, policy_name, "no image converter available")
    started = time.time()
    with _SEMAPHORE:
        with tempfile.NamedTemporaryFile(suffix="." + EXT_BY_FORMAT.get(src, "img"), delete=False) as fh:
            fh.write(data)
            probe_path = fh.name
        try:
            try:
                info = _identify(probe_path)
            except Exception:
                # 让转换阶段给出统一错误；识别失败不单独抛出底层 stderr。
                info = {"width": 0, "height": 0, "opaque": True, "colors": 0}
        finally:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
        if info["width"] and info["height"] and info["width"] * info["height"] > MAX_PIXELS:
            raise ImageConversionError(src, policy_name, "pixels exceed %d" % MAX_PIXELS)
        if policy_name == "auto":
            dst = _auto_target(src, info)
        else:
            dst = policy_name
        try:
            out = _convert(data, src, dst, info)
        except Exception as exc:
            raise ImageConversionError(src, dst, str(exc)[:160])
        elapsed = int((time.time() - started) * 1000)
        _emit({"event": "image_format_converted", "src": src, "dst": dst,
               "policy": policy_name, "src_bytes": len(data), "dst_bytes": len(out),
               "elapsed_ms": elapsed, "width": info["width"], "height": info["height"]})
        return out, MIME_BY_FORMAT[dst], src, dst


def normalize_data_url(url, policy_name=None, accounts_dir=None):
    """Convert a data:image/...;base64 URL; return (url, info or None)."""
    if not isinstance(url, str) or not url[:16].lower().startswith("data:image/"):
        return url, None
    comma = url.find(",", 0, 512)
    if comma < 0:
        return url, None
    head = url[:comma]
    if "base64" not in head.lower():
        return url, None
    mime = head[5:].split(";")[0].strip().lower()
    src = sniff_format(b"", mime)
    if not src or src in NATIVE_FORMATS:
        return url, None
    payload = url[comma + 1:]
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return url, None
    data, out_mime, src_fmt, dst = convert_bytes(raw, mime, policy_name, accounts_dir)
    return "data:%s;base64,%s" % (out_mime, base64.b64encode(data).decode("ascii")), {
        "src": src_fmt, "dst": dst or src_fmt, "src_bytes": len(raw), "dst_bytes": len(data)}


def _normalize_content_parts(parts, policy_name, accounts_dir):
    count = 0
    for part in parts or ():
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("image", "input_image") and isinstance(part.get("source"), dict):
            source = part["source"]
            if str(source.get("type") or "") == "base64" and source.get("data"):
                mime = str(source.get("media_type") or "image/png")
                if format_from_mime(mime) not in NATIVE_FORMATS:
                    url = "data:%s;base64,%s" % (mime, source["data"])
                    new_url, info = normalize_data_url(url, policy_name, accounts_dir)
                    if info:
                        source["media_type"] = new_url[5:new_url.find(";")]
                        source["data"] = new_url.split(",", 1)[1]
                        count += 1
        holder = part.get("image_url")
        url = holder.get("url") if isinstance(holder, dict) else holder
        if not isinstance(url, str):
            url = part.get("url")
        new_url, info = normalize_data_url(url, policy_name, accounts_dir)
        if info:
            if isinstance(holder, dict):
                holder["url"] = new_url
            elif isinstance(holder, str):
                part["image_url"] = new_url
            else:
                part["url"] = new_url
            count += 1
    return count


def normalize_payload(payload, accounts_dir=None, policy_name=None):
    """Walk chat/responses/edits payloads and convert unsupported image fields."""
    if not isinstance(payload, dict):
        return 0
    policy_name = policy_name or policy(accounts_dir)
    if policy_name == "off":
        return 0
    count = 0
    for message in payload.get("messages") or ():
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            count += _normalize_content_parts(message["content"], policy_name, accounts_dir)
    for item in payload.get("input") or ():
        if isinstance(item, dict) and isinstance(item.get("content"), list):
            count += _normalize_content_parts(item["content"], policy_name, accounts_dir)
        elif isinstance(item, dict):
            count += _normalize_content_parts([item], policy_name, accounts_dir)
    for key in ("image", "images", "mask"):
        value = payload.get(key)
        if isinstance(value, str):
            new_url, info = normalize_data_url(value, policy_name, accounts_dir)
            if info:
                payload[key] = new_url
                count += 1
        elif isinstance(value, list):
            out = []
            for item in value:
                new_url, info = normalize_data_url(item, policy_name, accounts_dir) if isinstance(item, str) else (item, None)
                out.append(new_url)
                if info:
                    count += 1
            payload[key] = out
    return count
