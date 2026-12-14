"""Build a separate Windows distribution from a verified portable release."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

GATEWAY = Path(__file__).resolve().parents[1] / "gateway"
ROOT = "WorkBuddy2API/"
EXE = "WorkBuddy2API.exe"


def build(source, sha256, output):
    if source.resolve() == output.resolve():
        raise ValueError("use a separate output file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, source.open("rb") as raw:
        if hashlib.sha256(raw.read()).hexdigest() != sha256.lower():
            raise ValueError("portable ZIP checksum mismatch")
        raw.seek(0)
        # Go runs in gateway/, even when --out is relative to the caller.
        binary = Path(tmp).resolve() / EXE
        subprocess.run(["go", "build", "-trimpath", "-buildvcs=false",
                        "-ldflags=-s -w -buildid=", "-o", str(binary), "./cmd/wb-portable"],
                       cwd=GATEWAY, env=dict(os.environ, GOOS="windows", GOARCH="amd64",
                                            CGO_ENABLED="0"), check=True)
        dest = Path(tmp) / "clean.zip"
        with ZipFile(raw) as src, ZipFile(dest, "w", ZIP_DEFLATED) as out:
            manifest = json.loads(src.read("release-manifest.json"))
            if manifest["root"] != "wb-proxy" or manifest["name"] != "workbuddy2api-hub":
                raise ValueError("unsupported portable layout")
            for path in ("wb_upgrade.py", "wb_proxy.py", "python/python.exe",
                         "bin/wb-gateway-windows-amd64.exe"):
                src.getinfo("wb-proxy/" + path)
            out.write(binary, ROOT + EXE)
            out.writestr(ROOT + "data/", b"")
            for item in src.infolist():
                name = item.filename
                if (name != "release-manifest.json" and not name.startswith("wb-proxy/")) or (
                        ".." in name.split("/") or chr(92) in name or ":" in name):
                    raise ValueError("unexpected portable entry: " + name)
                out.writestr(ROOT + "internal/" + name, src.read(item))
        os.replace(dest, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    build(args.source, args.sha256, args.out)
