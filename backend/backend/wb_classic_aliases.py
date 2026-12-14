"""Model aliases and client effort normalization. See wb_proxy for runtime composition."""

import os
import wb_client_aliases
import wb_settings


def initialize(runtime):
    global app
    app = runtime
    app.DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
    # Routes whose request head is traced on arrival (see do_POST): the ones a
    # conversation actually uses, so the trace stays quiet on panel polling.
    app._CHAT_PATHS = (
        "/v1/chat/completions", "/chat/completions",
        "/v1/completions", "/completions",
        "/v1/responses", "/responses",
        "/v1/messages", "/messages",
    )
    # ---------------------------------------------------------------------------
    # Background-model redirection (desktop clients).
    #
    # A desktop client's model picker only governs the MAIN chat thread. Its
    # built-in "model routing config" (codex-apps/protocol/src/model-routing-config.ts)
    # sends background work - memory generation, ambient suggestions, ephemeral
    # generation, automations - to its own hard-coded models. Those requests hit
    # this gateway on the same key as normal traffic, so they keep burning paid
    # credits even when a free model is selected in the UI.
    #
    # Rewrite them to a free target so the client features keep working without
    # spending credits. Override without editing code:
    #   WB_BACKGROUND_MODEL_NAMES="gpt-5.6-terra,gpt-5.6-luna,gpt-5.3-codex"
    #   WB_BACKGROUND_MODEL_TARGET="deepseek-v4.1-flash"
    # ---------------------------------------------------------------------------
    app.BACKGROUND_MODEL_TARGET = os.environ.get("WB_BACKGROUND_MODEL_TARGET", "deepseek-v4.1-flash")
    app.BACKGROUND_MODEL_NAMES = tuple(
        m.strip().lower()
        for m in os.environ.get(
            "WB_BACKGROUND_MODEL_NAMES",
            "gpt-5.6-terra,gpt-5.6-luna,gpt-5.3-codex",
        ).split(",")
        if m.strip()
    )
    app.INTL_MODEL_ALIASES = {
        "deepseek-v4.1-flash": "deepseek-v4.1-flash-sg",
    }
    #: Lowercase model IDs returned by the latest live intl `/v3/config` fetch.
    #: None before the first live fetch (preserving legacy fallback in offline tests);
    #: once fetched, a model listed live (e.g. `deepseek-v4.1-flash` x0.00) is sent
    #: as-is without forcing the paid `-sg` variant.
    app._intl_live_model_ids = None
    # The WorkBuddy AI desktop app caches its account product config here on every
    # launch. That file carries the real model catalog the app shows in its picker
    # (21 models, incl. deepseek-v4.1-flash / gpt-6-astra) - the CLI-facing
    # /v2/enterprises/personal/models endpoint returns a narrower list, so prefer
    # the cache and fall back to the endpoint.
    app.PRODUCT_CONFIG_CACHE = os.path.join(os.path.expanduser("~"), ".workbuddy-ai", "cache", "acc-product-config-v3.json")
    app.NOISE_KEYS = ("extra_fields", "refusal", "reasoning_content")


def intl_model_alias_enabled():
    """The intl id remap is on unless WB_INTL_MODEL_ALIAS disables it."""
    raw = os.environ.get("WB_INTL_MODEL_ALIAS", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def intl_model_alias(name, realm=None):
    """The intl upstream id for `name`, adaptive to live `/v3/config`.

    When WB_INTL_MODEL_ALIAS=0/false/no/off, never rewrites.
    When WB_INTL_MODEL_ALIAS=1/true/yes/on/force, always applies INTL_MODEL_ALIASES.
    Otherwise (default auto): if live intl `/v3/config` directly advertises `name`
    (e.g. 2026-12 free `deepseek-v4.1-flash`), keep `name` verbatim; if absent from
    live `/v3/config` (e.g. only `-sg` exists), fall back to INTL_MODEL_ALIASES.
    """
    text = str(name or "")
    if (realm or app.CURRENT_REALM) != "intl":
        return text
    raw = os.environ.get("WB_INTL_MODEL_ALIAS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return text
    low = text.strip().lower()
    if raw in ("1", "true", "yes", "on", "force"):
        return app.INTL_MODEL_ALIASES.get(low, text)
    live = app._intl_live_model_ids
    if live is not None and low in live:
        return text
    return app.INTL_MODEL_ALIASES.get(low, text)


def apply_intl_model_alias(payload, realm=None):
    """Rewrite one request body to the intl upstream id; returns the new id.

    Kept for callers that are constructing an outbound body themselves (the
    panel probe and the window probe). The request handlers must not call it:
    rewriting the client payload at ingress would make /v1/models and API-key
    permissions see the upstream id instead of the logical one.
    """
    if not isinstance(payload, dict):
        return ""
    name = str(payload.get("model") or "")
    target = app.intl_model_alias(name, realm)
    if target == name:
        return name
    payload["model"] = target
    app.log("alias: intl model %s -> %s" % (name, target))
    return target


def _apply_deepseek_flash_target(payload, realm=None):
    # Historical hook kept as a no-op: the intl alias is applied when the
    # upstream body is built, after all client-facing model checks.
    return


def _apply_background_model_alias(payload):
    """Rewrite known client background-task models to a free target model.

    A model name alone cannot tell a background job from a model the user
    picked: the desktop client requests `gpt-5.6-terra` for both. Only rewrite
    a body that also carries the client's background metadata; an explicit
    picker request must reach the model it names (issue #619).
    """
    if not isinstance(payload, dict):
        return
    name = payload.get("model")
    if not isinstance(name, str):
        return
    if name.strip().lower() not in app.BACKGROUND_MODEL_NAMES:
        return
    if not app.background_request_reason(payload):
        return
    payload["model"] = app.BACKGROUND_MODEL_TARGET
    app.log("alias: background model %s -> %s" % (name, app.BACKGROUND_MODEL_TARGET))


def _apply_model_aliases(payload, aliases):
    """Rewrite a client's model name from the operator's alias table.

    Claude Desktop's custom endpoint only offers ``claude-*`` names, while the
    WorkBuddy upstream only knows its real ids.  The mapping belongs before any
    protocol translation so chat, Responses and Anthropic requests all see the
    resolved id.  Unknown names pass through unchanged.
    """
    if not isinstance(payload, dict) or not isinstance(aliases, dict):
        return
    name = payload.get("model")
    if not isinstance(name, str):
        return
    target = aliases.get(name.strip().lower())
    if not target or target == name:
        return
    payload["model"] = target
    app.log("alias: model %s -> %s" % (name, target))


def client_facing_model(handler, model):
    """The model name to echo back: the operator alias when one was used.

    The alias table only rewrites the *request*; the reply otherwise names the
    upstream id, and a client that verifies the echoed model against the one it
    sent sees a mismatch. Falling back to `model` keeps every un-aliased request
    byte-identical. Module-level so the streaming helpers and the tests that
    drive them with a stub handler can call it too.

    The ``claude-*`` prefix table is the exception: it is not an operator alias
    the client knows about, it is the only name a Claude client *can* send.
    Echoing it back would make the user believe Claude answered; ``model`` (the
    real id) is what the request actually ran on, so that is echoed instead.
    """
    if str(getattr(handler, "_claude_alias", "") or "").strip():
        return model
    original = str(getattr(handler, "_client_model", "") or "").strip()
    return original or model


def claude_alias_table():
    """The ``claude-*`` prefix table in force, or ``{}`` when switched off."""
    try:
        return wb_settings.effective_claude_aliases(app.ACCOUNTS_DIR)
    except Exception:
        return {}


def effort_alias_table():
    """The effort alias table in force, or ``{}`` when switched off."""
    try:
        return wb_settings.effective_effort_aliases(app.ACCOUNTS_DIR)
    except Exception:
        return {}


def _supported_efforts(model):
    """The levels the catalog declares for `model` (empty when unknown)."""
    try:
        return app.model_reasoning_meta(model).get("supportedEfforts") or []
    except Exception:
        return []


def _apply_claude_model_alias(handler, payload):
    """Resolve a Claude Desktop ``claude-*`` model name to a real upstream id.

    Claude's "third-party inference" panel only accepts ids shaped like
    ``claude-*`` and the upstream serves none of them (``claude-sonnet-5`` ->
    ``400 / 11102``), so the client could not be pointed here at all. The
    prefix table (settings -> env -> built-in; see ``wb_client_aliases``)
    resolves the request. Nothing is mapped when the table is empty, so an
    operator can switch this off and keep the old behaviour byte-for-byte.
    """
    table = app.claude_alias_table()
    if not table or not isinstance(payload, dict):
        return ""
    before, after = wb_client_aliases.apply_claude_alias(payload, table)
    if not before:
        return ""
    try:
        handler._claude_alias = after
    except Exception:
        pass
    app.log("alias: claude model %s -> %s" % (before, after))
    return after


def _normalize_effort_in_body(payload, model, handler=None):
    """Rewrite effort aliases (``xhigh`` / ``ultra``) to a level the model runs.

    Runs before ``map_reasoning_effort`` reads the value: that function rewrites
    anything the catalog does not declare to the *model default*, which for
    ``deepseek-v4.1-flash`` is ``high`` - i.e. a client asking for its top level
    would silently get less thinking than the middle of the range. A model that
    does publish the level keeps it (``deepseek-v4-pro`` publishes ``xhigh``).

    Logged as ``effort_from`` / ``effort_to`` so "what did the upstream actually
    receive" is answerable from the log alone (the handoff for this change asked
    for exactly that).
    """
    if not isinstance(payload, dict):
        return ""
    table = app.effort_alias_table()
    if not table:
        return ""
    before, after = wb_client_aliases.normalize_effort(
        payload, model, table, app._supported_efforts(model))
    if not before:
        return ""
    key = "-"
    if handler is not None:
        try:
            key = app.key_label(handler._key_id()) or "-"
        except Exception:
            key = "-"
    app.log("effort: model=%s effort_from=%s effort_to=%s key=%s"
        % (model, before, after, key))
    return after


def _normalize_client_effort(handler, payload):
    """Request-handler wrapper: normalise the client's effort alias in place."""
    model = str(payload.get("model") or "") if isinstance(payload, dict) else ""
    return app._normalize_effort_in_body(payload, model, handler)
