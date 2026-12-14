"""Resolve the canonical gateway without importing it for settings reads."""
import os
import sys


def gateway_module(*, required=False):
    """Return the fully defined gateway; only runtime callers may import it."""
    try:
        module = sys.modules["wb_proxy"]
    except KeyError:
        if not required:
            return None
        import wb_proxy as module
    if (isinstance(module, type(sys))
            and vars(module).get("_GATEWAY_MODULE_READY") is True):
        return module
    if required:
        raise RuntimeError("wb_proxy is present but not fully initialized")
    return None


def resolve_accounts_dir(accounts_dir=None):
    """An explicit path wins; the gateway's CLI path can differ from env."""
    if accounts_dir:
        return accounts_dir
    module = gateway_module()
    return getattr(module, "ACCOUNTS_DIR", None) or os.environ.get("ACCOUNTS_DIR")
