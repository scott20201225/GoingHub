#!/usr/bin/env python3
"""Static guardrails for the Tailwind styling layer.

Tailwind is a build-time tool here. The generated stylesheet must stay scoped
to the console pages and the dashboard must not start depending on a runtime
Node process or an external stylesheet.
"""

import os
import re


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASHBOARD = os.path.join(ROOT, "frontend", "dashboard.html")
CSS = os.path.join(ROOT, "assets", "tailwind.css")
INPUT = os.path.join(ROOT, "tailwind", "input.css")
BUILDER = os.path.join(ROOT, "scripts", "build-tailwind.py")


def read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def main():
    html = read(DASHBOARD)
    css = read(CSS)
    source = read(INPUT)
    builder = read(BUILDER)
    checks = []

    def check(ok, message):
        checks.append((bool(ok), message))

    check('<style id="tailwind-pilot">' in html, "dashboard must inline the pilot CSS")
    check("TAILWIND:GENERATED:START" in html and "TAILWIND:GENERATED:END" in html,
          "generated CSS markers must exist")
    check('rel="stylesheet"' not in html or "tailwind.css" not in html,
          "the panel must not load Tailwind over a tokenless stylesheet request")
    check("Preflight" in source and "tailwindcss/theme.css" in source,
          "input must document why Preflight is omitted")
    check("tailwindcss/utilities.css" in source and "source(none)" in source,
          "utility generation must be explicitly source-limited")
    check("@source" not in source, "the pilot must not scan the whole dashboard")
    check(".hidden{" not in css and ".flex{" not in css and ".grid{" not in css,
          "global utility selectors must not leak from the pilot")
    check(":is(#pageOverview,#pageGateway,#pageAccounts,#pageTasks,#pageMedia" in css,
          "shared recipes must be scoped to console pages")
    check(".tw-page-head{" in css and ".tw-section-head{" in css,
          "page and section heading recipes must be generated")
    check(".tw-control{" in css and ".tw-form-row{" in css,
          "form recipes must be generated")
    check("#pageApi .tw-api-button{" in css, "button recipe must be scoped to #pageApi")
    check("#pageApi .tw-api-input{" in css, "input recipe must be scoped to #pageApi")
    check("#pageApi .tw-api-table{" in css, "table recipe must be scoped to #pageApi")
    check("#pageApi .tw-api-hidden{" in css, "visibility helper must be scoped to #pageApi")
    check("display:none!important" not in css.split(".tw-hidden{", 1)[1][:80],
          ".tw-hidden must not override inline display toggles")
    check("subprocess.run(command" in builder and "inject_dashboard_css" in builder,
          "builder must generate and inline the stylesheet")
    check("--check" in builder and "stale" in builder,
          "builder must support a deterministic staleness check")

    settings_start = html.index('<div id="pageSettings"')
    settings_end = html.index('<div id="pageApi"', settings_start)
    settings = html[settings_start:settings_end]
    check(settings.count('style="') < 100,
          "settings should use semantic recipes instead of hundreds of inline styles")
    for recipe in (
        "tw-section-head",
        "tw-settings-grid",
        "tw-settings-stack",
        "tw-settings-picker",
        "tw-settings-account-list",
        "tw-settings-model-list",
        "tw-settings-table",
        "tw-textarea",
        "tw-check-row",
    ):
        check(recipe in settings and ("." + recipe) in css,
              "settings recipe %s must be used and generated" % recipe)
    check("style=\"display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;flex-wrap:wrap;gap:10px\"" not in settings,
          "settings must not repeat the old section-head inline layout")
    check("style=\"font-size:12px;color:var(--dim);margin-top:4px\"" not in settings,
          "settings must not repeat the old help-text inline style")

    page_start = html.index('<div id="pageOverview"')
    page_end = html.index('<div id="pageAgents"', page_start)
    page = html[page_start:page_end]
    utility = re.compile(
        r'class="[^"]*(?:^|\s)(?:flex|grid|hidden|mt-|mb-|gap-|text-\[|col-span|min-w-|w-full|flex-1|whitespace-nowrap)')
    check(not utility.search(page), "console markup must use semantic tw-* recipes")

    failed = [message for ok, message in checks if not ok]
    for ok, message in checks:
        print(("  [PASS] " if ok else "  [FAIL] ") + message)
    print("\n  %d passed, %d failed" % (len(checks) - len(failed), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
