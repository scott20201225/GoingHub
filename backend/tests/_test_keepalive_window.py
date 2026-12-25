"""Keepalive lead time must exceed the sweep interval, else renewals arrive late.

The 22:00 sweep runs once a day. With the old fixed 7200-second lead a token was
only renewed early when it expired between 22:00 and midnight; every other
expiry time was noticed one sweep *after* it had already lapsed, leaving the
account between 0 and 24 hours in an expired state.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import wb_scheduler


DAY = 86400
# A day boundary at a non-zero epoch: 0 means "expiry unknown" to the predicate,
# so a sample at 00:00 must not be built out of zeros.
DAY_START = 1699920000
SWEEP_OFFSET = 22 * 3600         # keepalive_hours defaults to [22]
# One expiry time per hour of the day, 00:00 .. 23:00.
ALL_HOURS = [DAY_START + h * 3600 for h in range(24)]


def renewed_before_expiry(expiry, lead):
    """True when the last sweep before `expiry` renews it while still valid."""
    sweep = (expiry // DAY) * DAY + SWEEP_OFFSET
    if sweep >= expiry:
        sweep -= DAY
    if expiry - sweep <= 0:
        return False
    return wb_scheduler.keepalive_due(expiry, now=sweep, lead=lead)


class KeepaliveWindowTests(unittest.TestCase):
    def test_old_two_hour_lead_misses_most_expiry_times(self):
        """Regression anchor: 7200s only covers expiries right after the sweep."""
        early = [h % DAY for h in ALL_HOURS if renewed_before_expiry(h, 7200)]
        # Only an expiry at 23:00 is left with less than two hours at 22:00.
        # An expiry at 21:00 still had 23 hours at the previous sweep, so it is
        # discovered one sweep later -- already lapsed.
        self.assertEqual(early, [23 * 3600])
        self.assertEqual(len(early), 1)          # 1 of 24 expiry hours

    def test_default_lead_renews_every_expiry_before_it_lapses(self):
        """48h > the 24h sweep interval, so every expiry is caught early."""
        lead = wb_scheduler.keepalive_lead_seconds()
        missed = [h for h in ALL_HOURS if not renewed_before_expiry(h, lead)]
        self.assertEqual(missed, [])

    def test_lead_just_above_the_sweep_interval_is_enough(self):
        """24h + 1s is the mathematical minimum; 48h leaves a retry window."""
        lead = DAY + 1
        missed = [h for h in ALL_HOURS if not renewed_before_expiry(h, lead)]
        self.assertEqual(missed, [])

    def test_lead_shorter_than_the_interval_can_miss(self):
        """Guard the property itself: 23h is below the interval and does miss."""
        missed = [h for h in ALL_HOURS if not renewed_before_expiry(h, 23 * 3600)]
        self.assertTrue(missed, "a lead below the sweep interval must be able to miss")

    def test_unknown_expiry_is_renewed(self):
        """`if exp and ...` skipped these forever; opaqueness is not an excuse."""
        for value in (0, 0.0, None, "", "not-a-number", -5):
            self.assertTrue(
                wb_scheduler.keepalive_due(value, now=1700000000, lead=7200),
                "expiry %r must be treated as due" % (value,),
            )

    def test_fresh_token_is_left_alone(self):
        now = 1700000000
        self.assertFalse(wb_scheduler.keepalive_due(now + 6 * DAY, now=now, lead=48 * 3600))
        self.assertTrue(wb_scheduler.keepalive_due(now + 3600, now=now, lead=48 * 3600))

    def test_lead_defaults_to_48_hours(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_KEEPALIVE_LEAD_HOURS", None)
            self.assertEqual(wb_scheduler.keepalive_lead_seconds(), 48 * 3600)

    def test_lead_reads_the_environment_variable(self):
        with mock.patch.dict(os.environ, {"WB_KEEPALIVE_LEAD_HOURS": "6"}):
            self.assertEqual(wb_scheduler.keepalive_lead_seconds(), 6 * 3600)
        with mock.patch.dict(os.environ, {"WB_KEEPALIVE_LEAD_HOURS": " 2.5 "}):
            self.assertEqual(wb_scheduler.keepalive_lead_seconds(), 9000)

    def test_invalid_lead_falls_back_to_the_default(self):
        for raw in ("", "   ", "abc", "0", "-3", "10000", "nan"):
            with mock.patch.dict(os.environ, {"WB_KEEPALIVE_LEAD_HOURS": raw}):
                self.assertEqual(
                    wb_scheduler.keepalive_lead_seconds(), 48 * 3600,
                    "WB_KEEPALIVE_LEAD_HOURS=%r must fall back" % (raw,),
                )


import json
import shutil
import subprocess
import tempfile
import types

import wb_gateway_control
import wb_management_settings
import wb_management_tasks
import wb_settings


class ManagedKeepaliveSettingsTests(unittest.TestCase):
    def test_defaults_and_partial_update_preserve_other_keys(self):
        with tempfile.TemporaryDirectory(prefix="tk-settings-") as directory:
            cfg = wb_settings.token_keepalive(directory)
            self.assertEqual(cfg, {"enabled": False, "lead_hours": 72, "idle_hours": 24, "spacing_seconds": 15})
            wb_settings.save(directory, {"theme": "keep-me", "token_keepalive": {"lead_hours": 12}})
            cfg = wb_settings.token_keepalive(directory)
            self.assertEqual(cfg["lead_hours"], 12)
            self.assertEqual(cfg["idle_hours"], 24)
            updated = wb_settings.set_token_keepalive(directory, {"idle_hours": 36.5, "enabled": True})
            self.assertEqual(updated["idle_hours"], 36.5)
            self.assertTrue(updated["enabled"])
            self.assertEqual(updated["lead_hours"], 12)
            saved = wb_settings.load(directory)
            self.assertEqual(saved.get("theme"), "keep-me")
            self.assertEqual(saved["token_keepalive"]["idle_hours"], 36.5)

    def test_invalid_updates_raise_and_leave_settings_bytes_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="tk-bad-") as directory:
            wb_settings.save(directory, {"api_key": "plain-key", "token_keepalive": {"lead_hours": 48}})
            path = wb_settings.settings_path(directory)
            with open(path, "rb") as fh:
                before = fh.read()
            bad_patches = [
                None, [], "on",
                {"enabled": "false"}, {"enabled": 1},
                {"lead_hours": True}, {"lead_hours": 0}, {"lead_hours": 337}, {"lead_hours": "12"},
                {"idle_hours": 0}, {"idle_hours": 200}, {"spacing_seconds": 2}, {"spacing_seconds": 3.5},
                {"unknown_field": 1},
            ]
            for patch in bad_patches:
                with self.subTest(patch=patch):
                    with self.assertRaises(ValueError):
                        wb_settings.set_token_keepalive(directory, patch)
                    with open(path, "rb") as fh:
                        self.assertEqual(fh.read(), before)

    def test_limits_and_schedule_handler_accepts_valid_and_400_on_invalid(self):
        with tempfile.TemporaryDirectory(prefix="tk-api-") as directory:
            app = types.SimpleNamespace(ACCOUNTS_DIR=directory)

            class H(object):
                def __init__(self):
                    self.errors = []

                def _error(self, code, msg, kind):
                    self.errors.append((code, msg, kind))
                    return (code, msg)

            h = H()
            reply = {}
            out = wb_management_settings._limits_and_schedule(
                app, h, {"token_keepalive": {"lead_hours": 24, "idle_hours": 8}}, reply)
            self.assertIs(out, wb_management_settings._CONTINUE)
            self.assertEqual(reply["token_keepalive"]["lead_hours"], 24)
            self.assertEqual(reply["token_keepalive"]["idle_hours"], 8)

            out_bad = wb_management_settings._limits_and_schedule(
                app, h, {"token_keepalive": {"lead_hours": -1}}, reply)
            self.assertEqual(h.errors[-1][0], 400)
            self.assertEqual(out_bad, (400, h.errors[-1][1]))

            # Lenient reader falls back per field if someone hand-edits settings.json.
            wb_settings.save(directory, {"token_keepalive": {"enabled": "bad", "lead_hours": 10}})
            self.assertEqual(wb_settings.token_keepalive(directory)["enabled"], False)
            self.assertEqual(wb_settings.token_keepalive(directory)["lead_hours"], 10)


class _StubCtl(object):
    def __init__(self):
        self.managed_panel = True
        self.status_calls = 0
        self.run_calls = 0
        self.raise_on_status = False
        self.raise_on_run = False

    def token_keepalive_status(self):
        self.status_calls += 1
        if self.raise_on_status:
            raise RuntimeError("simulated admin timeout")
        return {
            "ok": True, "managed": True, "running": True, "enabled": True,
            "lead_hours": 72, "idle_hours": 24, "spacing_seconds": 15,
            "total_refreshed": 7, "total_revoked_detected": 1,
            "last_success_at": 1700000000, "next_due_in_sec": 300,
            "inflight": False, "last_error": "", "last_error_uid8": "",
            "internal_extra_field_must_not_leak": "x" * 100,
        }

    def token_keepalive_run(self):
        self.run_calls += 1
        if self.raise_on_run:
            raise RuntimeError("simulated trigger failure")
        return {"ok": True}


class ManagedKeepaliveViewAndTriggerTests(unittest.TestCase):
    def _app(self, directory, managed):
        sched = types.SimpleNamespace(_managed=managed)
        ctl = _StubCtl()
        return types.SimpleNamespace(
            ACCOUNTS_DIR=directory, POOL=types.SimpleNamespace(dir=directory),
            SCHEDULER=sched, _HYBRID_CONTROL=ctl), ctl

    def test_view_managed_sanitizes_and_degrades(self):
        with tempfile.TemporaryDirectory(prefix="tk-view-") as directory:
            app, ctl = self._app(directory, True)
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                view = wb_management_tasks.scheduler_keepalive_view(app)
            self.assertTrue(view["managed"])
            self.assertTrue(view["runtime"]["ok"])
            self.assertEqual(view["runtime"]["total_refreshed"], 7)
            self.assertNotIn("internal_extra_field_must_not_leak", view["runtime"])

            ctl.raise_on_status = True
            view2 = wb_management_tasks.scheduler_keepalive_view(app)
            self.assertFalse(view2["runtime"]["ok"])
            self.assertTrue(view2["runtime"]["error"])

    def test_view_unmanaged_hides_runtime_and_never_calls_go(self):
        with tempfile.TemporaryDirectory(prefix="tk-view-py-") as directory:
            app, ctl = self._app(directory, False)
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": ""}):
                view = wb_management_tasks.scheduler_keepalive_view(app)
            self.assertFalse(view["managed"])
            self.assertIsNone(view["runtime"])
            self.assertEqual(ctl.status_calls, 0)

    def test_scheduler_trigger_managed_kicks_token_keepalive(self):
        class H(object):
            def _json_panel(self, code, obj):
                return (code, obj)

            def _json(self, code, obj):
                return (code, obj)

        with tempfile.TemporaryDirectory(prefix="tk-trig-") as directory:
            orig = {"ok": True, "msg": "已触发后台调度执行"}
            app = types.SimpleNamespace(
                SCHEDULER=types.SimpleNamespace(_managed=True, trigger_now=lambda: orig),
                _HYBRID_CONTROL=_StubCtl())
            code, res = wb_management_tasks.scheduler_trigger(app, H(), {})
            self.assertEqual(code, 200)
            self.assertTrue(res["token_keepalive_triggered"])
            self.assertEqual(app._HYBRID_CONTROL.run_calls, 1)
            self.assertNotIn("token_keepalive_triggered", orig, "must not mutate scheduler result in place")

            app._HYBRID_CONTROL.raise_on_run = True
            code2, res2 = wb_management_tasks.scheduler_trigger(app, H(), {})
            self.assertEqual(code2, 200)
            self.assertFalse(res2["token_keepalive_triggered"])

    def test_scheduler_trigger_unmanaged_does_not_call_go(self):
        class H(object):
            def _json_panel(self, code, obj):
                return (code, obj)

        with tempfile.TemporaryDirectory(prefix="tk-trig-py-") as directory:
            app = types.SimpleNamespace(
                SCHEDULER=types.SimpleNamespace(_managed=False, trigger_now=lambda: {"ok": True, "msg": "ok"}),
                _HYBRID_CONTROL=_StubCtl())
            code, res = wb_management_tasks.scheduler_trigger(app, H(), {})
            self.assertEqual(code, 200)
            self.assertEqual(app._HYBRID_CONTROL.run_calls, 0)
            self.assertNotIn("token_keepalive_triggered", res)

    def test_control_methods_require_managed_and_check_epoch(self):
        ctl = wb_gateway_control.GatewayControl.__new__(wb_gateway_control.GatewayControl)
        ctl.managed_panel = False
        ctl.epoch = "ep1"
        with self.assertRaises(ValueError):
            ctl.token_keepalive_status()
        with self.assertRaises(ValueError):
            ctl.token_keepalive_run()

        ctl.managed_panel = True
        calls = []

        def fake_admin(path, timeout, payload=None):
            calls.append((path, timeout, payload))
            return {"ok": True, "epoch": "ep1", "running": True}

        ctl._admin = fake_admin
        ctl.token_keepalive_status()
        ctl.token_keepalive_run()
        self.assertEqual(calls[0][0], "/keepalive-status")
        self.assertIsNone(calls[0][2])
        self.assertEqual(calls[1][0], "/keepalive-run")
        self.assertEqual(calls[1][2], {"epoch": "ep1"})

        ctl.epoch = "ep2"
        with self.assertRaises(ValueError):
            ctl.token_keepalive_status()

    def test_managed_status_text_does_not_claim_legacy_2200_keepalive(self):
        with tempfile.TemporaryDirectory(prefix="tk-status-") as directory:
            pool = types.SimpleNamespace(dir=directory, accounts=[])
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                sched = wb_scheduler.Scheduler(pool)
            st = sched.status()
            self.assertIn("Go 主动保活接管", st["mode_cn"])
            self.assertNotIn("Token保活", st["mode_cn"])


class ManagedKeepaliveDashboardTests(unittest.TestCase):
    def test_static_markup_and_i18n_entries_present(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "frontend", "dashboard.html"), encoding="utf-8") as fh:
            html = fh.read()
        for token in (
            'id="tokenKeepaliveBar"', 'id="tkEnabled"', 'id="tkLeadHours"', 'id="tkIdleHours"',
            'onclick="saveTokenKeepalive(this)"', "function renderTokenKeepalive(s)",
            "renderTokenKeepalive(s);", "token_keepalive: {",
        ):
            self.assertIn(token, html)
        self.assertIn("'Token 主动保活:': 'Active token keep-alive:'", html)

    @unittest.skipUnless(shutil.which("node"), "node required for dashboard DOM behavior test")
    def test_dashboard_render_dirty_guard_and_save_via_node(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "frontend", "dashboard.html"), encoding="utf-8") as fh:
            html = fh.read()
        start = html.index("window.__tkDirty = false;")
        end = html.index("async function loadSchedulerStatus(){", start)
        js_source = html[start:end]
        harness = """
const assert = require('assert');
globalThis.window = globalThis;
const elements = {};
function el(id, tag) {
  elements[id] = {
    id, tagName: tag || 'input', value: '', checked: false, textContent: '', title: '',
    style: {}, parentNode: null, nextSibling: null,
  };
  return elements[id];
}
const schedBar = el('schedulerBar', 'div');
const parent = {
  inserted: null,
  insertBefore(node, ref) { this.inserted = node; node.parentNode = this; },
};
schedBar.parentNode = parent;
schedBar.nextSibling = null;
schedBar.style.display = '';
el('tokenKeepaliveBar', 'div').style.display = 'none';
el('tkEnabled'); el('tkLeadHours'); el('tkIdleHours');
el('tkStatusText'); el('tkRuntimeText');
globalThis.document = { getElementById: (id) => elements[id] || null };
let posted = null;
const toasts = [];
const postJSON = async (url, body) => { posted = {url, body}; return {ok: true}; };
const toast = (msg, kind) => { toasts.push([msg, kind]); };
let reloaded = 0;
const loadSchedulerStatus = async () => { reloaded++; };

""" + js_source + """
(async () => {
  const bar = elements['tokenKeepaliveBar'];
  renderTokenKeepalive({token_keepalive: {managed: false}});
  assert.strictEqual(bar.style.display, 'none');

  const sample = {
    token_keepalive: {
      managed: true, enabled: true, lead_hours: 72, idle_hours: 24, spacing_seconds: 15,
      runtime: {ok: true, running: true, lead_hours: 72, idle_hours: 24, spacing_seconds: 15,
                total_refreshed: 3, last_success_at: 1700000000, next_due_in_sec: 1200},
    },
  };
  renderTokenKeepalive(sample);
  assert.strictEqual(bar.style.display, 'block');
  assert.strictEqual(elements['tkEnabled'].checked, true);
  assert.strictEqual(elements['tkLeadHours'].value, '72');
  assert(elements['tkRuntimeText'].textContent.includes('累计自动续期 3 次'));

  // Unsaved draft must survive background polls while dirty.
  elements['tkLeadHours'].value = '48';
  markTokenKeepaliveDirty();
  renderTokenKeepalive(sample);
  assert.strictEqual(elements['tkLeadHours'].value, '48');

  await saveTokenKeepalive(null);
  assert.deepStrictEqual(posted, {url: '/settings', body: {token_keepalive: {enabled: true, lead_hours: 48, idle_hours: 24}}});
  assert.strictEqual(window.__tkDirty, false);
  assert.strictEqual(reloaded, 1);

  // Invalid client range blocks network call.
  posted = null;
  elements['tkIdleHours'].value = '999';
  await saveTokenKeepalive(null);
  assert.strictEqual(posted, null);
  console.log('keepalive dashboard behavior ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        with tempfile.TemporaryDirectory(prefix="tk-node-") as tmp:
            script = os.path.join(tmp, "check_keepalive_ui.js")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(harness)
            proc = subprocess.run([shutil.which("node"), script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
