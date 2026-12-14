#!/usr/bin/env python3
"""Build the checked-in Tailwind stylesheet used by dashboard.html.

The project ships a single static HTML file and must run without Node. Tailwind
is therefore a build-time tool only: npm installs the pinned CLI, this script
invokes it, and the generated CSS is committed both as a standalone asset and
inside dashboard.html.

The inlined copy is intentional. The panel serves the page behind an
X-Panel-Token header, so a normal <link rel=stylesheet> request would not carry
the token and could receive a 401. Keeping the generated CSS in the document
avoids a second HTTP path and keeps the portable build a single file.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INPUT = os.path.join(ROOT, "tailwind", "input.css")
OUTPUT = os.path.join(ROOT, "assets", "tailwind.css")
FRONTEND = os.path.join(ROOT, "frontend")
DASHBOARD = os.path.join(FRONTEND if os.path.isdir(FRONTEND) else ROOT, "dashboard.html")
START_MARKER = "/* TAILWIND:GENERATED:START */"
END_MARKER = "/* TAILWIND:GENERATED:END */"


def digest(path: str) -> str:
    value = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def injected_style(css: str) -> str:
    return START_MARKER + "\n" + css.rstrip() + "\n" + END_MARKER


def read_dashboard() -> str:
    with open(DASHBOARD, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def write_dashboard(value: str) -> None:
    with open(DASHBOARD, "w", encoding="utf-8", newline="") as handle:
        handle.write(value)


def inject_dashboard_css(html: str, css: str) -> str:
    if START_MARKER not in html or END_MARKER not in html:
        raise RuntimeError(
            "dashboard.html is missing the Tailwind generated markers; add "
            "<style id=\"tailwind-pilot\"> around the two markers first"
        )
    start = html.index(START_MARKER)
    end = html.index(END_MARKER, start) + len(END_MARKER)
    return html[:start] + injected_style(css) + html[end:]


def dashboard_css(html: str) -> str:
    if START_MARKER not in html or END_MARKER not in html:
        raise RuntimeError("dashboard.html is missing the Tailwind generated markers")
    start = html.index(START_MARKER) + len(START_MARKER)
    end = html.index(END_MARKER, start)
    return html[start:end].strip()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="fail if assets/tailwind.css is stale")
    args = parser.parse_args(argv)

    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        print("npx is required to build Tailwind CSS", file=sys.stderr)
        return 2
    if not os.path.isfile(os.path.join(ROOT, "node_modules", "@tailwindcss", "cli", "package.json")):
        print("Run npm ci before building Tailwind CSS", file=sys.stderr)
        return 2

    os.makedirs(os.path.dirname(OUTPUT), exist_ok=True)
    before = digest(OUTPUT) if os.path.isfile(OUTPUT) else None
    dashboard_before = read_dashboard()
    dashboard_css_before = dashboard_css(dashboard_before)
    command = [npx, "tailwindcss", "-i", INPUT, "-o", OUTPUT, "--minify"]
    if not args.check:
        subprocess.run(command, cwd=ROOT, check=True)
        with open(OUTPUT, "r", encoding="utf-8", newline="") as handle:
            css = handle.read()
        dashboard_after = inject_dashboard_css(read_dashboard(), css)
        if dashboard_after != dashboard_before:
            write_dashboard(dashboard_after)
        print("tailwind: wrote %s" % os.path.relpath(OUTPUT, ROOT))
        print("tailwind: updated dashboard.html inline copy")
        return 0

    temporary = OUTPUT + ".check"
    try:
        check_command = command[:]
        check_command[check_command.index(OUTPUT)] = temporary
        subprocess.run(check_command, cwd=ROOT, check=True)
        after = digest(temporary)
        with open(temporary, "r", encoding="utf-8", newline="") as handle:
            generated_css = handle.read()
        if before != after:
            print("tailwind: assets/tailwind.css is stale; run python scripts/build-tailwind.py",
                  file=sys.stderr)
            return 1
        if text_digest(dashboard_css_before) != text_digest(generated_css.strip()):
            print("tailwind: dashboard.html inline CSS is stale; run python scripts/build-tailwind.py",
                  file=sys.stderr)
            return 1
    finally:
        if os.path.isfile(temporary):
            os.remove(temporary)
    print("tailwind: checked in CSS and dashboard copy are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
