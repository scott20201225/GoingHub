"""`/v1/models?realm=codearts`：本地账号目录的并集、Key 过滤与种子兜底。"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-codearts-models-")
ACCOUNTS = os.environ["ACCOUNTS_DIR"]

import wb_codearts as C  # noqa: E402
import wb_codearts_crypto as crypto  # noqa: E402
import wb_proxy  # noqa: E402
import wb_settings  # noqa: E402
from _fake_codearts import start_server, stop_server  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def get(url, key):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


srv, base, state = start_server()
C.SNAP_HOST = base
C.SNAP_MANAGER = base + "/snap-manager"
C.STS_HOST = base
C.BENEFIT_HOST = base
C.PORTAL_HOST = base + "/portal"

hub = wb_proxy.GatewayServer(("127.0.0.1", 0), wb_proxy.Handler)
threading.Thread(target=hub.serve_forever, daemon=True).start()
HUB = "http://127.0.0.1:%d" % hub.server_address[1]

try:
    wb_settings.set_api_keys(ACCOUNTS, [{
        "key": "hub-key-1234", "name": "test", "realm": "codearts",
    }])
    wb_proxy.API_KEY = None
    C.save_config(ACCOUNTS, {"enabled": True})
    C.invalidate_models()

    # 没有账号：种子目录
    status, payload = get(HUB + "/v1/models?realm=codearts", "hub-key-1234")
    check("seed status", status == 200, (status, payload))
    check("seed has GLM-5.2", any(m["id"] == "GLM-5.2" for m in payload["data"]),
          payload)
    check("seed glm-5.3-flash is regular",
          any(m["id"] == "glm-5.3-flash" and not m.get("benefit")
              for m in payload["data"]), payload)

    # 加一个账号
    auth = {
        "user_id": "u1", "user_name": "账号一", "domain_id": "d1",
        "cloud_dragon_token": state.token,
        "access_key_id": state.api_key, "secret_access_key": state.secret_key,
        "expiration": state.expiration, "refresh_token": state.refresh_token,
        "code_verifier": "v", "client_id": C.CLIENT_ID,
        "dpop_private_key": crypto.jwk_from_keypair(*crypto.generate_keypair()),
    }
    C.pool_for(ACCOUNTS).add(C.save_auth(ACCOUNTS, auth))
    C.invalidate_models()

    status, payload = get(HUB + "/v1/models?realm=codearts", "hub-key-1234")
    check("status 200", status == 200, (status, payload))
    ids = [m["id"] for m in payload["data"]]
    check("ids", set(ids) == {"GLM-5.2", "GLM-4.7", "Qwen3-VL-235B",
                              "deepseek-v4-pro-0813"}, ids)
    catalog_path = os.path.join(ACCOUNTS, "codearts", "provider-catalog.json")
    check("provider catalog persisted", os.path.exists(catalog_path), catalog_path)
    if os.path.exists(catalog_path):
        with open(catalog_path, encoding="utf-8") as fh:
            persisted = json.load(fh)
        routed = persisted["accounts"]["u1"]["models"]
        check("provider catalog excludes benefit model from routing list",
              "deepseek-v4-pro-0813" not in routed, routed)
        check("provider catalog has discovered chat ids",
              {"GLM-5.2", "GLM-4.7", "Qwen3-VL-235B"} <= set(routed), routed)
        glm_meta = persisted["metadata"].get("glm-5.2", {})
        check("provider catalog persists reasoning metadata",
              glm_meta.get("supportsReasoning") is True
              and "none" in glm_meta.get("reasoning", {}).get("supportedEfforts", []),
              glm_meta)
    check("owned_by", payload["data"][0]["owned_by"] == "codearts")
    check("provider", payload["data"][0]["provider"] == "codearts")
    check("catalog source", payload["catalog"]["source"] == "codearts")
    check("benefit flag", any(m.get("benefit") for m in payload["data"]
                              if m["id"] == "deepseek-v4-pro-0813"), payload)
    vision = next(m for m in payload["data"] if m["id"] == "Qwen3-VL-235B")
    text = next(m for m in payload["data"] if m["id"] == "GLM-5.2")
    check("vision flag", vision.get("supports_vision") is True, vision)
    check("vision image modality", "image" in vision.get("input_modalities", []),
          vision)
    check("vision architecture",
          vision.get("architecture", {}).get("modality") == "text+image->text",
          vision)
    check("text model not vision", text.get("supports_vision") is False, text)
    check("context limits exposed",
          vision.get("context_window") == 131072
          and vision.get("max_output_tokens") == 8192, vision)
    glm = next(m for m in payload["data"] if m["id"] == "GLM-5.2")
    check("reasoning metadata", glm.get("supports_reasoning") is True
          and "high" in glm.get("reasoning_efforts", []), glm)
    check("credits use the catalogue form", glm.get("credits") == "x0.7", glm)
    tiered = next(m for m in payload["data"] if m["id"] == "GLM-4.7")
    check("credits skip the off-peak discount",
          tiered.get("credits") == "x0.18", tiered)
    check("no multiplier stays absent", "credits" not in vision, vision)
    check("unusable ratio is not a price",
          C._credit_label([{"ratio_display": "按量计费"}]) == ""
          and C._credit_label([{"ratio_display": "x"}]) == ""
          and C._credit_label(None) == "")
    check("no multiplier is not free", not wb_proxy.credits_is_free(
        vision.get("credits")))

    # Key 模型限制
    wb_settings.set_filter_models_by_key(ACCOUNTS, True)
    wb_settings.set_api_keys(ACCOUNTS, [{
        "key": "hub-key-1234", "name": "test", "realm": "codearts",
        "models": ["glm-*"],
    }])
    C.invalidate_models()
    status, payload = get(HUB + "/v1/models?realm=codearts", "hub-key-1234")
    check("filtered status", status == 200, (status, payload))
    check("filtered ids", [m["id"] for m in payload["data"]] ==
          ["GLM-5.2", "GLM-4.7"], payload)
    wb_settings.set_filter_models_by_key(ACCOUNTS, False)

    # 未启用 -> 503
    C.save_config(ACCOUNTS, {"enabled": False})
    status, payload = get(HUB + "/v1/models?realm=codearts", "hub-key-1234")
    check("disabled 503", status == 503, (status, payload))

    # Retired benefit seeds must be gone; param/WAF/top_p helpers behave.
    check("retired seeds removed",
          "deepseek-v4-flash-0731" not in C.SEED_BENEFIT_MODELS
          and "deepseek-v4-pro-0813" not in C.SEED_BENEFIT_MODELS
          and "glm-5.3-flash" in C.SEED_KNOWN_MODELS
          and "glm-5.3-flash" not in C.SEED_BENEFIT_MODELS,
          C.SEED_BENEFIT_MODELS)
    check("waf message detected",
          C._is_waf_block_message("InferHub.MaaS.003002002.502 CloudWAF 访问被拦截")
          and not C._is_waf_block_message("InferHub.MaaS.003002002.502 upstream"))
    check("param errors detected",
          all(C._is_param_error_message(m) for m in (
              "InferHub.001001014", "InferHub.001001017",
              "InferHub.001001028 top_p cannot be zero",
              "tool type is invalid")))
    for bad in (0, -0.1, 1.5, True, "0.5"):
        try:
            C._validate_top_p({"top_p": bad})
            check("top_p reject %r" % (bad,), False)
        except C.CodeArtsBadRequest:
            check("top_p reject %r" % (bad,), True)
    C._validate_top_p({"top_p": 0.95})
    check("top_p accept 0.95", True)

    # Live benefit=False must win for Go's routing catalog, even for IDs that
    # used to be benefit models (glm-5.3-flash). Real benefit models stay out.
    import shutil
    import tempfile
    from unittest import mock
    tmp_dir = tempfile.mkdtemp(prefix="wb-codearts-live-cat-")
    try:
        auth_tmp = dict(auth, user_id="u-live-flash")
        pool_tmp = C.CodeArtsPool(tmp_dir, {"enabled": True})
        pool_tmp.add(C.save_auth(tmp_dir, auth_tmp))
        acct_tmp = pool_tmp.accounts[0]
        builtin = [
            {"id": "glm-5.3-flash", "name": "glm-5.3-flash", "benefit": False,
             "context_window": 1048576, "max_tokens": 65536, "supports_images": True},
            {"id": "GLM-5.2", "name": "GLM-5.2", "benefit": False,
             "context_window": 131072, "max_tokens": 8192},
        ]
        benefits = [
            {"id": "real-benefit-model", "name": "real-benefit-model",
             "benefit": True, "context_window": 65536, "max_tokens": 4096},
        ]
        with mock.patch.object(C, "_fetch_agent_models", return_value=[]), \
                mock.patch.object(C, "_fetch_builtin_models", return_value=builtin), \
                mock.patch.object(C, "_fetch_benefit_models", return_value=benefits):
            C.fetch_models(acct_tmp, auto_claim=False)
        with open(os.path.join(tmp_dir, "codearts", "provider-catalog.json"),
                  encoding="utf-8") as fh:
            persisted_live = json.load(fh)
        row_live = persisted_live["accounts"][acct_tmp.uid]
        meta_live = persisted_live["metadata"]["glm-5.3-flash"]
        check("live benefit=False glm-5.3-flash enters Go routing catalog",
              "glm-5.3-flash" in row_live["models"]
              and acct_tmp.is_benefit("glm-5.3-flash") is False, row_live)
        check("glm-5.3-flash catalog metadata marks always thinking",
              meta_live.get("onlyReasoning") is True
              and meta_live.get("reasoning", {}).get("canDisableThinking") is False
              and meta_live.get("reasoning", {}).get("supportedEfforts") == ["low", "high", "max"],
              meta_live)
        check("real benefit=True model stays out of Go routing catalog",
              "real-benefit-model" not in row_live["models"]
              and acct_tmp.is_benefit("real-benefit-model") is True, row_live)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
finally:
    try:
        hub.shutdown()
        hub.server_close()
    except Exception:
        pass
    stop_server(srv)

print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
