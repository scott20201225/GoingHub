"""Offline projection of one WorkBuddy account's media permissions for Go."""
import hashlib
import math
import time

import wb_audio
import wb_media
import wb_media_client
import wb_pool_scope as scope
import wb_settings


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _budget(p, a, name):
    # Match media_budget_ok: unknown balance or daily usage does not imply zero.
    credits = getattr(a, "credits", None)
    remain = _number(credits.get("remain")) if isinstance(credits, dict) else None
    limit = _number(getattr(a, "daily_credit_limit", None))
    used = _number(getattr(a, "daily_credits_today", None))
    caps = []
    if remain is not None:
        caps.append(remain - p.media_reserve(a, name))
    if limit and limit > 0 and used is not None:
        caps.append(limit - used)
    stamp = _number(credits.get("updated_at")) if isinstance(credits, dict) else None
    return {"available": max(0, min(caps)) if caps else None,
            "revision": hashlib.sha256(repr((stamp, remain, used, limit)).encode()).hexdigest()}


def _video_rates(p, name, gen):
    # Order agrees with deepMediaBudget: normal silent/audio, reference silent/audio.
    resolutions = ["", gen.get("defaultResolution") or "", *gen.get("resolutions", [])]
    return {res: [p.media_price_per_second(name, res or None, with_reference=ref,
                                           audio=audio) or wb_media.COST_VIDEO_PER_SECOND_CEILING
                  for ref in (False, True) for audio in (False, True)]
            for res in dict.fromkeys(resolutions)}


def snapshot(p, a, *, routes=None, budgets=None):
    """Return flags, explicit model IDs and private image/video headers.

    No refresh, model discovery or account selection here. The caller must
    still apply the key policy, request-specific limits and route scope.
    """
    if routes is None:
        routes = {}
    flags = dict.fromkeys(("image", "video", "tts", "asr"), False)
    models = []
    headers = {}
    realm = a.realm
    if (realm not in ("cn", "intl") or not a.enabled or
            (a.expires_at and a.expires_at <= time.time()) or
            p.restriction_hold_remaining(realm) > 0):
        return flags, models, headers

    separate = scope.separation_enabled()

    def allowed(pool):
        return scope.entry_allows(pool) and (not separate or scope.in_scope(a, pool))

    prices = {}
    if allowed(scope.SCOPE_MEDIA):
        raw = p._catalog_raw.get(realm)
        if raw is None:
            raw = p.read_catalog_dump(realm)
        for item in wb_media.media_models(raw):
            name = item["id"]
            # dispatch matches patterns. A catalogue entry must never become
            # an account-wide wildcard or a reserved route placeholder.
            if (any(c in name for c in "*?[]\\\x00") or name.lower() in flags
                    or not a.ready(model=name, refresh=False)):
                continue
            tags = set(item["tags"])
            if tags.intersection((wb_media.TAG_TEXT_TO_IMAGE, wb_media.TAG_IMAGE_TO_IMAGE)):
                image_cost = p.media_image_cost_hint(name)
                if p.media_budget_ok(a, image_cost, model=name)[0]:
                    if budgets is not None:
                        prices[name] = dict(_budget(p, a, name), image=image_cost)
                    flags["image"] = True
                    routes.setdefault("image", []).append(name)
                    models.append(name)
            if tags.intersection((wb_media.TAG_TEXT_TO_VIDEO, wb_media.TAG_IMAGE_TO_VIDEO)):
                gen = item.get("videoGeneration") or {}
                seconds = gen.get("defaultSeconds") or wb_media.DEFAULT_VIDEO_SECONDS
                cost = p.media_cost_hint(name, seconds, gen.get("defaultResolution"))
                if budgets is not None:
                    rates = _video_rates(p, name, gen)
                    # Do not discard a model if a shorter or cheaper request fits.
                    low = max(1, gen.get("minSeconds") or 1)
                    cost = round(low * min(v for row in rates.values() for v in row), 2)
                if p.media_budget_ok(a, cost, model=name)[0]:
                    if budgets is not None:
                        entry = prices.setdefault(name, _budget(p, a, name))
                        entry.update(rates=rates, generation=gen)
                    flags["video"] = True
                    routes.setdefault("video", []).append(name)
                    models.append(name)
        if budgets is not None and prices:
            config = wb_settings.media_config(p.ACCOUNTS_DIR)
            for entry in prices.values():
                entry.update(daily=config["daily_credits_per_key"],
                             perMinute=config["image_max_per_minute"],
                             concurrency=config["video_concurrency"],
                             maxDuration=config["video_max_seconds"])
            budgets[a.uid] = prices
        if models:
            identity = wb_media_client.current_identity()
            headers = {str(k): str(v) for k, v in a.headers(
                purpose="media", media_identity=identity).items() if v is not None}

    if allowed(scope.SCOPE_TEXT):
        for kind, actual, alias in (("tts", wb_audio.TTS_DEFAULT_MODEL, "tts-1"),
                                    ("asr", "hunyuan-asr", "whisper-1")):
            if (wb_settings.audio_enabled(p.ACCOUNTS_DIR, kind)
                    and a.ready(model=actual, refresh=False)):
                flags[kind] = True
                models.append(actual)
                routes[kind] = [actual]
                if a.ready(model=alias, refresh=False):
                    models.append(alias)
                    routes[kind].append(alias)
    for kind, enabled in flags.items():
        if enabled and a.ready(model=kind, refresh=False):
            routes[kind].append(kind)
            models.append(kind)
    return flags, list(dict.fromkeys(models)), headers
