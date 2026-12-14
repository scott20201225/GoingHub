# -*- coding: utf-8 -*-
"""Run golden compatibility matrix across engines and verify diffs & ledgers.

Supported engines:
  - baseline    : clean baseline checkout via --baseline-dir (optional)
  - python      : current code with --gateway-engine python
  - go          : current code with --gateway-engine go --gateway-native-routes chat,responses,messages

Run with: python tests/hybrid/run_matrix.py --engines python --seed 260 --out <dir>
"""
import argparse
import http.client
import json
import os
import re
import sqlite3
from contextlib import closing
import sys
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import BACKEND, app_dir, GatewayProcess, build_synthetic_env, gateway_binary_path  # noqa: E402
from mock_upstream import MockUpstreamServer  # noqa: E402
from reconcile import inspect_and_reconcile_ledger  # noqa: E402


FIXTURE_PATH = os.path.join(HERE, "fixtures", "golden_cases.json")
_VOLATILE_ID_RE = re.compile(r"\b(?:cmp_[A-Za-z0-9]+|chatcmpl-wb-[A-Za-z0-9]+|resp_[A-Za-z0-9]+|msg_[A-Za-z0-9]+|rs_[A-Za-z0-9]+|fc_[A-Za-z0-9]+|ctc_[A-Za-z0-9]+|ws_[A-Za-z0-9]+|toolu_[A-Za-z0-9]+)\b")


def _normalize_value(val: Any, id_map: Dict[str, str], parent_key: str = "") -> Any:
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            if k in ("created", "created_at", "first_chunk_at", "elapsed_ms") and isinstance(v, (int, float)):
                out[k] = "<TS>"
            else:
                out[k] = _normalize_value(v, id_map, parent_key=k)
        return out
    if isinstance(val, list):
        return [_normalize_value(x, id_map, parent_key=parent_key) for x in val]
    if isinstance(val, str) and parent_key in ("id", "item_id", "call_id", "response_id", "tool_use_id"):
        def _repl(m):
            raw = m.group(0)
            if raw not in id_map:
                prefix = raw.split("_", 1)[0].split("-", 1)[0]
                id_map[raw] = f"<{prefix}_{len(id_map)}>"
            return id_map[raw]
        return _VOLATILE_ID_RE.sub(_repl, val)
    return val


def _parse_sse_events(raw_bytes: bytes) -> List[Dict[str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
    events: List[Dict[str, Any]] = []
    cur_event = ""
    cur_data: List[str] = []
    for line in text.removesuffix("\n").split("\n"):
        if line == "":
            if cur_data:
                data_str = "\n".join(cur_data)
                if data_str == "[DONE]":
                    events.append({"event": cur_event or "message", "done": True})
                else:
                    try:
                        parsed = json.loads(data_str)
                    except Exception:
                        parsed = data_str
                    events.append({"event": cur_event or "message", "data": parsed})
            cur_event = ""
            cur_data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].lstrip())
    if cur_data:
        events.append({"event": cur_event or "message", "incomplete": True})
    return events


def _send_case(base_url: str, case: Dict[str, Any], default_key: str) -> Dict[str, Any]:
    parsed = urllib.parse.urlsplit(base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=30.0)
    try:
        method = case.get("method", "POST")
        route = case["route"]
        headers = {"Content-Type": "application/json"}
        api_key = case.get("api_key", default_key)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = case.get("body")
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        conn.request(method, route, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw_resp = resp.read()
        ctype = resp.getheader("Content-Type", "")
        id_map: Dict[str, str] = {}
        if case.get("stream") and resp.status == 200:
            norm = _normalize_value(_parse_sse_events(raw_resp), id_map)
        else:
            try:
                norm = _normalize_value(json.loads(raw_resp.decode("utf-8")), id_map)
            except Exception:
                norm = raw_resp.decode("utf-8", errors="replace")
        return {
            "id": case["id"],
            "status": resp.status,
            "content_type": ctype.split(";")[0].strip().lower(),
            "body": norm,
            "raw_bytes": len(raw_resp),
        }
    finally:
        conn.close()


def _compare_normalized(ref: Any, got: Any, path: str = "$") -> List[str]:
    diffs: List[str] = []
    if type(ref) is not type(got):
        return [f"{path}: type {type(ref).__name__} != {type(got).__name__}"]
    if isinstance(ref, dict):
        for k in sorted(set(ref.keys()) | set(got.keys())):
            if k not in ref:
                diffs.append(f"{path}.{k}: unexpected key")
            elif k not in got:
                diffs.append(f"{path}.{k}: missing key")
            else:
                diffs.extend(_compare_normalized(ref[k], got[k], f"{path}.{k}"))
    elif isinstance(ref, list):
        if len(ref) != len(got):
            diffs.append(f"{path}: len {len(ref)} != {len(got)}")
        else:
            for i, (a, b) in enumerate(zip(ref, got)):
                diffs.extend(_compare_normalized(a, b, f"{path}[{i}]"))
    else:
        if ref != got:
            diffs.append(f"{path}: {ref!r} != {got!r}")
    return diffs


def _expected_usage(route, call):
    prompt, completion = call["prompt_tokens"], call["completion_tokens"]
    cached, reasoning = call["cached_tokens"], call["reasoning_tokens"]
    if route.startswith("/v1/messages"):
        return dict(input_tokens=prompt - cached, output_tokens=completion,
                    cache_creation_input_tokens=0, cache_read_input_tokens=cached)
    if route.startswith("/v1/responses"):
        return dict(input_tokens=prompt, output_tokens=completion, total_tokens=call["total_tokens"],
                    input_tokens_details=dict(cached_tokens=cached),
                    output_tokens_details=dict(reasoning_tokens=reasoning))
    usage = dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=call["total_tokens"],
                 credit=call["credit"], prompt_tokens_details=dict(cached_tokens=cached),
                 completion_tokens_details=dict(reasoning_tokens=reasoning))
    if cached:
        usage.update(cache_read_input_tokens=cached, cached_tokens=cached, prompt_cache_hit_tokens=cached)
    return usage


def _golden_diffs(case, result, template, calls):
    errors = []
    mime = "text/event-stream" if case["stream"] else "application/json"
    if result["content_type"] != mime:
        errors.append(f"expected {mime}")
    if len(calls) != case["expect_calls"]:
        return errors + [f"expected {case['expect_calls']} upstream calls, got {len(calls)}"]
    if calls:
        call = calls[0]
        if call["model"] != case["body"]["model"]:
            errors.append("unexpected upstream model")
        usage = _expected_usage(case["route"], call)
        template = json.loads(json.dumps(template).replace('"$usage"', json.dumps(usage)))
    return errors + _compare_normalized(template, result["body"])


def _path_diffs(engine, case, before, after):
    active = "go" if engine == "go" else "python"
    if any(not isinstance(s, dict) or s.get("active_engine") != active for s in (before, after)):
        return [f"expected active_engine={active}"]
    if active == "python":
        return []
    buckets = ("native", "delegate", "rejected")
    for snapshot in (before, after):
        hits = snapshot.get("hits")
        if not isinstance(hits, dict) or not hits or any(
                name not in buckets or not isinstance(counts, dict) for name, counts in hits.items()):
            return ["missing or malformed runtime hit counters"]
    if before.get("generation") is None or before.get("generation") != after.get("generation"):
        return ["gateway restarted during case"]
    route = case["route"].split("/")[2]
    route = route if route in ("chat", "responses", "messages") else "other"
    kind = case["expect_route_kind"]
    # Passthrough delegates authentication to Python. Reserved paths always
    # terminate at ingress, and native prepare must reject invalid credentials.
    bucket = "delegate"
    if kind == "reject" and (engine == "go" or route == "other"):
        bucket = "rejected"
    elif kind == "native_" + route:
        bucket = "native" if engine == "go" else "delegate"
    elif kind not in ("delegate", "reject"):
        return ["invalid expected route kind"]
    delta = {}
    for name in buckets:
        previous = before.get("hits", {}).get(name, {})
        current = after.get("hits", {}).get(name, {})
        for key in previous.keys() | current.keys():
            a, b = previous.get(key, 0), current.get(key, 0)
            if type(a) is not int or type(b) is not int or a < 0 or b < a:
                return ["invalid runtime hit counter"]
            if a != b:
                delta[name, key] = b - a
    if delta != {(bucket, route): 1}:
        return [f"expected one {bucket}/{route} hit, observed {delta}"]
    return []


def run_engine_matrix(
    engine: str,
    cases: List[Dict[str, Any]],
    seed: int,
    out_dir: str,
    baseline_dir: Optional[str] = None,
) -> Dict[str, Any]:
    if engine not in ("baseline", "python", "go"):
        raise ValueError("unknown engine")
    # Bodies are pinned independently of the selected reference engine.
    # Only usage is expanded from the mock so alternate seeds remain testable.
    with open(os.path.join(HERE, "fixtures", "golden_bodies.json"), encoding="utf-8") as fh:
        golden = json.load(fh)
    if engine == "baseline" and (not baseline_dir or os.path.samefile(app_dir(baseline_dir), BACKEND)):
        raise ValueError("--baseline-dir is required when running engine 'baseline'")
    if engine == "go" and not os.path.isfile(gateway_binary_path()):
        return {
            "engine": engine,
            "ok": False,
            "status": "blocked",
            "error": f"wb-gateway binary not built at {gateway_binary_path()}",
        }

    repo_dir = baseline_dir if engine == "baseline" else ROOT
    gw_engine = "python" if engine in ("baseline", "python") else "go"
    native_routes = ["chat", "responses", "messages"] if engine == "go" else []
    extra_args: List[str] = []
    if engine == "go":
        extra_args.extend(["--gateway-engine", gw_engine])
        if native_routes:
            extra_args.extend(["--gateway-native-routes", ",".join(native_routes)])

    eng_out = os.path.join(out_dir, engine)
    os.makedirs(eng_out, exist_ok=True)
    results: List[Dict[str, Any]] = []
    status_snapshot: Optional[Dict[str, Any]] = None

    with MockUpstreamServer(seed=seed) as upstream:
        with tempfile.TemporaryDirectory(prefix=f"wb-matrix-{engine}-") as tmp:
            acc_dir, usage_dir, env = build_synthetic_env(
                tmp,
                upstream.base_url,
                gateway_engine=gw_engine,
                native_routes=native_routes,
                enable_messages=True,
            )
            log_p = os.path.join(eng_out, "gateway.log")
            with GatewayProcess(
                acc_dir, usage_dir, env, extra_args=extra_args, log_path=log_p, repo_dir=repo_dir
            ) as gw:
                status_snapshot = gw.hybrid_status()
                truth_calls = []
                for case in cases:
                    res = _send_case(gw.base_url, case, "wb-test-key-01")
                    after = gw.hybrid_status()
                    res["path_diffs"] = _path_diffs(engine, case, status_snapshot, after)
                    status_snapshot = after
                    calls = upstream.state.snapshot()["calls"][len(truth_calls):]
                    for call in calls:
                        # Client key and realm come from the isolated harness contract,
                        # never from the ledger being checked.
                        call.update(case_id=case["id"], key="k_test_1", realm="cn")
                        if case["route"] != "/v1/chat/completions":
                            call["msgs_sha"] = call["without_system_sha"]
                    truth_calls.extend(calls)
                    res["golden_diffs"] = _golden_diffs(case, res, golden[case["id"]], calls)
                    res["expect_status"] = case["expect_status"]
                    res["status_ok"] = res["status"] == case["expect_status"]
                    results.append(res)
            # Include committed WAL pages even if shutdown left a sidecar.
            with closing(sqlite3.connect(os.path.join(usage_dir, "ledger.sqlite3"))) as src:
                with closing(sqlite3.connect(os.path.join(eng_out, "ledger.sqlite3"))) as dst:
                    src.backup(dst)
            truth = upstream.state.snapshot()
            # A late call changes total_calls and fails strict reconciliation.
            truth["calls"] = truth_calls
            with open(os.path.join(eng_out, "truth.json"), "w", encoding="utf-8") as fh:
                json.dump(truth, fh, ensure_ascii=False, indent=2)

    rec = inspect_and_reconcile_ledger(
        os.path.join(eng_out, "ledger.sqlite3"),
        os.path.join(eng_out, "truth.json"),
        strict=True,
    )
    all_status_ok = bool(results) and all(
        r["status_ok"] and not r["golden_diffs"] and not r["path_diffs"] for r in results
    )
    out = {
        "engine": engine,
        "ok": all_status_ok and bool(rec.get("ok")),
        "cases": results,
        "truth_calls": truth["total_calls"],
        "reconcile": rec,
        "status_snapshot": status_snapshot,
    }
    with open(os.path.join(eng_out, "results.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    return out


def main():
    ap = argparse.ArgumentParser(description="Run hybrid golden matrix & reconciliation")
    ap.add_argument("--engines", default="python", help="Comma-separated engines: baseline,python,go")
    ap.add_argument("--seed", type=int, default=260)
    ap.add_argument("--out", required=True, help="Artifact output directory")
    ap.add_argument("--baseline-dir", default=None, help="Path to clean baseline checkout for 'baseline' engine")
    args = ap.parse_args()

    with open(FIXTURE_PATH, "r", encoding="utf-8") as fh:
        fixture = json.load(fh)
    cases = fixture["cases"]
    if len({c["id"] for c in cases}) != len(cases):
        ap.error("duplicate golden case id")
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    if not engines:
        ap.error("at least one engine required")
    os.makedirs(args.out, exist_ok=True)

    runs: Dict[str, Any] = {}
    for eng in engines:
        try:
            runs[eng] = run_engine_matrix(eng, cases, args.seed, args.out, baseline_dir=args.baseline_dir)
        except RuntimeError as exc:
            runs[eng] = {"ok": False, "error": str(exc)}

    # Golden diff against reference engine (baseline if present, else python)
    ref_eng = "baseline" if "baseline" in runs and runs["baseline"].get("cases") else (
        "python" if "python" in runs and runs["python"].get("cases") else None
    )
    diffs: Dict[str, Any] = {}
    all_ok = all(r.get("ok") for r in runs.values())
    if ref_eng:
        ref_by_id = {c["id"]: c for c in runs[ref_eng]["cases"]}
        for eng, run in runs.items():
            if eng == ref_eng or not run.get("cases"):
                continue
            eng_diffs = {}
            for got in run["cases"]:
                ref = ref_by_id.get(got["id"])
                if not ref:
                    continue
                d: List[str] = []
                if ref["status"] != got["status"]:
                    d.append(f"status {ref['status']} != {got['status']}")
                if ref["content_type"] != got["content_type"]:
                    d.append(f"content_type {ref['content_type']} != {got['content_type']}")
                d.extend(_compare_normalized(ref["body"], got["body"]))
                if d:
                    eng_diffs[got["id"]] = d
                    all_ok = False
            diffs[eng] = eng_diffs

    summary = {
        "ok": all_ok,
        "seed": args.seed,
        "engines": engines,
        "reference": ref_eng,
        "diffs": diffs,
        "runs": {
            k: {
                "ok": v.get("ok"),
                "error": v.get("error"),
                "failed_cases": [c["id"] for c in v.get("cases", [])
                                 if not c["status_ok"] or c["golden_diffs"] or c["path_diffs"]],
                "truth_calls": v.get("truth_calls"),
                "reconcile_ok": (v.get("reconcile") or {}).get("ok"),
                "reconcile_events": (v.get("reconcile") or {}).get("event_count"),
                "duplicates": len((v.get("reconcile") or {}).get("duplicate_gateway_event_ids") or []),
            }
            for k, v in runs.items()
        },
    }
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
