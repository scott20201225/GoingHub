"""Inline the dashboard's packaged local modules without extra HTTP requests."""
import wb_layout
import hashlib
import re
from pathlib import Path

_WEB = wb_layout.FRONTEND / "web"
_ASSET = re.compile(rb"<!--wb-panel:([a-z0-9_-]+[.](?:html|css|js))-->")


def version():
    """Stable asset stamp for the dashboard ETag and compressed-body cache."""
    digest = hashlib.sha256()
    for path in sorted(_WEB.iterdir()):
        if path.suffix in (".css", ".js", ".html"):
            stat = path.stat()
            digest.update(f"{path.name}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    return digest.hexdigest()[:20]


def render(body):
    """Expand trusted template markers once, preserving bytes or str input."""
    binary = isinstance(body, bytes)
    if not binary and not isinstance(body, str):
        raise TypeError("dashboard template must be bytes or str")
    raw = body if binary else body.encode("utf-8")
    if b"<!--wb-panel:" not in raw:
        return body

    def inline(match):
        name = match.group(1).decode("ascii")
        return (_WEB / name).read_bytes()

    result = _ASSET.sub(inline, raw)
    return result if binary else result.decode("utf-8")
