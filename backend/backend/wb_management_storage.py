"""Ledger initialization and management settings. See wb_proxy for runtime composition."""

import os
import sys
import threading
import wb_accounts
import wb_device_token_feeder
import wb_ledger
import wb_settings
import wb_usage_io


def initialize(runtime):
    global app
    app = runtime
    app.USAGE_DB = None
    app._USAGE_DB_LOCK = threading.Lock()
    app._USAGE_UPGRADE_BYTES = 0


def _panel_upstream_config(accounts_dir):
    """Upstream settings safe for the panel; the token value never leaves here."""
    config = wb_settings.upstream_config(accounts_dir)
    config.pop("device_token", None)
    return config


def _panel_device_token_status(accounts_dir):
    """Redacted device-token status; a broken file must not break settings."""
    try:
        return wb_accounts.device_token_status(accounts_dir)
    except Exception as exc:
        app.log("could not read device token status: %s" % type(exc).__name__,
            level="WARN", tag="settings")
        return {
            "source": "none",
            "mode": "none",
            "configured_file": "",
            "loaded": False,
            "ready": False,
            "stale": False,
            "length": 0,
            "token_prefix": "",
            "updated_at": 0,
            "expires_at": 0,
            "pushed_accounts": 0,
            "intl_enabled": False,
            "cached_at": 0,
        }


def _panel_device_token_feeder_status(accounts_dir, redetect=False):
    """Redacted local Turing SDK auto-feeder status; never exposes tokens."""
    try:
        feeder = getattr(app, "DEVICE_TOKEN_FEEDER", None)
        if feeder is not None and getattr(feeder, "accounts_dir", None) == accounts_dir:
            return feeder.status(redetect=redetect)
        return wb_device_token_feeder.LocalDeviceTokenFeeder(accounts_dir).status(redetect=redetect)
    except Exception as exc:
        app.log("could not read device token feeder status: %s" % type(exc).__name__,
                level="WARN", tag="settings")
        cfg = wb_settings.device_token_feeder_config(accounts_dir)
        return {
            "enabled": bool(cfg["enabled"]),
            "interval_seconds": int(cfg["interval_seconds"]),
            "ttl_seconds": int(cfg["ttl_seconds"]),
            "sdk_dir": str(cfg["sdk_dir"]),
            "client": str(cfg["client"]),
            "supported": False,
            "found": False,
            "detected_sdk_dir": "",
            "detected_runtime_kind": "none",
            "detected_app_version": "",
            "detected_variant": "",
            "reason": type(exc).__name__,
            "state": "error",
            "running": False,
            "last_ok_at": 0,
            "last_error": type(exc).__name__,
            "last_length": 0,
            "last_prefix": "",
            "consecutive_failures": 0,
            "next_run_at": 0,
        }


def _init_usage_index():
    """Run before any jobs can append. A native database always takes priority."""
    with app._USAGE_DB_LOCK:
        app._USAGE_UPGRADE_BYTES = 0
        settings = wb_settings.load(app.ACCOUNTS_DIR)
        directory = os.path.dirname(os.path.abspath(app.USAGE_LOG))
        existing = os.path.isfile(os.path.join(directory, wb_ledger.NAME))
        if not existing and os.environ.get("WB_GO_PARENT") == "1":
            raise RuntimeError("managed panel requires an existing Go ledger")
        # The unified launcher owns backup and conversion while the wizard
        # is pending. Leave the old prompt counter at zero, even for JSONL
        # installations that previously opted in to automatic migration.
        if not existing and os.environ.get("WB_WIZARD_PENDING") == "1":
            return
        enabled = settings.get("usage_db_enabled")
        if not existing and enabled is None:
            app._USAGE_UPGRADE_BYTES = wb_usage_io.log_key(app.USAGE_LOG)[0]
            pruned = wb_usage_io.pruned_stamp(app.USAGE_LOG)
            if pruned:
                app._USAGE_UPGRADE_BYTES += pruned[2]
            if app._USAGE_UPGRADE_BYTES:
                return
        if not existing and enabled is False:
            return
        if not existing:
            try:
                wb_ledger.convert(directory, progress=app.log, accounts=app.ACCOUNTS_DIR)
            except Exception as exc:
                if os.path.exists(os.path.join(directory, wb_ledger.NAME)):
                    raise
                app.log("SQLite migration failed (%s), retaining legacy storage" % type(exc).__name__,
                    level="WARN", tag="usage")
                return
        ledger = wb_ledger.Ledger(directory, app.row_realm, app.ACCOUNTS_DIR)
        if not existing:
            wb_ledger.retire_legacy(directory, app.ACCOUNTS_DIR)
        wb_ledger.CURRENT = app.USAGE_DB = ledger


def _decide_usage_upgrade(enable):
    """Only the first explicit decision wins, even across multiple open tabs."""
    with app._USAGE_DB_LOCK:
        if (os.environ.get("WB_WIZARD_PENDING") != "1" and app._USAGE_UPGRADE_BYTES
                and "usage_db_enabled" not in wb_settings.load(app.ACCOUNTS_DIR)):
            wb_settings.set_usage_db_enabled(app.ACCOUNTS_DIR, enable)
            app._USAGE_UPGRADE_BYTES = 0
        return {"usage_db_enabled": wb_settings.usage_db_enabled(app.ACCOUNTS_DIR),
                "usage_db": app.USAGE_DB.status() if app.USAGE_DB is not None else {"state": "off"}}
