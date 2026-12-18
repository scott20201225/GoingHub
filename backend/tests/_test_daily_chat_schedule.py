"""Web-activity schedule: minute-level slots, independent of the checkin hours.

The intl daily activity used to run at the checkin hours (09:00/21:00). An
operator can now give it its own HH:MM slots; empty draws two random slots for
the day, 12 hours apart, to avoid the upstream's top-of-hour batch window.
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-daily-schedule-")

import wb_scheduler  # noqa: E402
import wb_settings  # noqa: E402
import wb_proxy  # noqa: E402

ACCOUNTS = os.path.join(_TMP.name, "accounts")


def at(hour, minute, day=20):
    return time.struct_time((2026, 10, day, hour, minute, 0, 0, 0, -1))


class TimeParsingTests(unittest.TestCase):
    def test_hh_mm_is_normalized_sorted_and_deduped(self):
        self.assertEqual(
            wb_settings._normalize_times("21:15, 9:05, 09:05, 21：30"),
            ["09:05", "21:15", "21:30"])

    def test_invalid_entries_are_dropped(self):
        self.assertEqual(
            wb_settings._normalize_times(["25:00", "12:60", "noon", "07:30"]),
            ["07:30"])

    def test_empty_is_none(self):
        self.assertIsNone(wb_settings._normalize_times(""))
        self.assertIsNone(wb_settings._normalize_times([]))

    def test_count_is_bounded(self):
        stored = wb_settings._normalize_times(
            ["%02d:%02d" % (h, m) for h in range(24) for m in (0, 30)])
        self.assertEqual(len(stored), wb_settings.DAILY_CHAT_TIMES_MAX)


class ScheduleSettingTests(unittest.TestCase):
    def setUp(self):
        wb_settings.set_daily_chat_times(ACCOUNTS, [])

    def test_default_is_empty(self):
        self.assertEqual(wb_settings.daily_chat_times(ACCOUNTS), [])

    def test_round_trip_and_clear(self):
        stored = wb_settings.set_daily_chat_times(ACCOUNTS, "09:30, 21:15")
        self.assertEqual(stored, ["09:30", "21:15"])
        self.assertEqual(wb_settings.daily_chat_times(ACCOUNTS),
                         ["09:30", "21:15"])
        self.assertEqual(wb_settings.set_daily_chat_times(ACCOUNTS, ""), [])
        self.assertEqual(wb_settings.daily_chat_times(ACCOUNTS), [])

    def test_invalid_non_empty_raises(self):
        with self.assertRaises(ValueError):
            wb_settings.set_daily_chat_times(ACCOUNTS, "not-a-time")

    def test_hourly_patch_keeps_the_daily_chat_slots(self):
        wb_settings.set_daily_chat_times(ACCOUNTS, ["09:30"])
        wb_settings.set_schedule_hours(ACCOUNTS, {"checkin": [8, 20]})
        self.assertEqual(wb_settings.daily_chat_times(ACCOUNTS), ["09:30"])
        self.assertEqual(wb_settings.schedule_hours(ACCOUNTS)["checkin"], [8, 20])


class DueSlotTests(unittest.TestCase):
    def setUp(self):
        self.sched = wb_scheduler.Scheduler(None)
        self.sched.daily_chat_times = ["09:30", "21:15"]

    def test_due_slot_is_retired_and_always_empty(self):
        self.assertEqual(self.sched._due_daily_chat_slot(at(9, 30)), "")
        self.assertEqual(self.sched._due_daily_chat_slot(at(21, 15)), "")
        self.sched.daily_chat_times = []
        self.assertEqual(self.sched._due_daily_chat_slot(at(9, 30)), "")


class CycleScopeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="daily-schedule-cycle-")
        wb_settings.set_daily_chat_times(self.dir, [])
        self.acc = mock.MagicMock()
        self.acc.uid = "u1"
        self.acc.realm = "intl"
        self.acc.account_banned = False
        self.acc.can_daily_chat.return_value = True
        self.acc.daily_chat.return_value = {"ok": True, "msg": "ok"}
        self.pool = mock.MagicMock()
        self.pool.dir = self.dir
        self.pool.accounts = [self.acc]
        self.sched = wb_scheduler.Scheduler(self.pool)
        self.sched.log = lambda *a, **k: None
        self.sched.daily_chat_times = []

    def run_cycle(self, **kwargs):
        with mock.patch.object(wb_proxy, "restriction_hold_remaining",
                               return_value=0.0), \
             mock.patch.object(wb_scheduler.time, "sleep", return_value=None), \
             mock.patch.object(wb_scheduler.time, "localtime",
                               return_value=at(9, 0)):
            self.sched._run_cycle(**kwargs)

    def test_retired_daily_activity_never_runs_in_scheduler_cycle(self):
        self.assertFalse(wb_settings.daily_activity_enabled(self.dir))
        self.assertFalse(self.sched._daily_activity_on())
        self.assertFalse(self.sched._consume_startup_catchup())
        self.run_cycle()
        self.run_cycle(daily_chat_only=True)
        self.run_cycle(force=True)
        self.acc.daily_chat.assert_not_called()

    def test_daily_activity_switch_stays_false_even_if_enabled_in_settings(self):
        data = wb_settings.load(self.dir)
        data["daily_activity"] = True
        wb_settings.save(self.dir, data)
        self.assertFalse(wb_settings.daily_activity_enabled(self.dir))
        self.assertFalse(wb_settings.set_daily_activity_enabled(self.dir, True))
        self.assertFalse(wb_settings.daily_activity_enabled(self.dir))
        self.run_cycle(force=True)
        self.acc.daily_chat.assert_not_called()

class DailyActivitySwitchRouteTests(unittest.TestCase):
    """/settings/save 只收 JSON 布尔：字符串 "false" 不能被读成开或关。"""

    class Request(object):
        _handle_settings_save = wb_proxy.Handler._handle_settings_save

        def __init__(self, payload):
            self.payload = payload
            self.status = None
            self.reply = None

        def _payload_or_error(self, allow_list=False):
            return self.payload

        def _authorized(self):
            return True

        def _panel_ok(self):
            return True

        def _error(self, status, message, kind=""):
            self.status = status
            self.reply = message
            return status, message

        def _json(self, status, payload):
            self.status = status
            self.reply = payload
            return status, payload

    def _save(self, directory, payload):
        request = self.Request(payload)
        with mock.patch.object(wb_proxy, "ACCOUNTS_DIR", directory):
            request._handle_settings_save()
        return request

    def test_settings_save_keeps_retired_daily_activity_off(self):
        directory = tempfile.mkdtemp(prefix="daily-activity-route-")
        request = self._save(directory, {"daily_activity": False})
        self.assertEqual(request.status, 200)
        self.assertIs(request.reply["daily_activity"], False)
        self.assertFalse(wb_settings.daily_activity_enabled(directory))
        request2 = self._save(directory, {"daily_activity": True})
        self.assertEqual(request2.status, 200)
        self.assertIs(request2.reply["daily_activity"], False)
        self.assertFalse(wb_settings.daily_activity_enabled(directory))

    def test_settings_save_refuses_a_non_boolean(self):
        directory = tempfile.mkdtemp(prefix="daily-activity-route-")
        for value in ("false", 0, 1, None, "yes"):
            request = self._save(directory, {"daily_activity": value})
            self.assertEqual(request.status, 400, value)
        self.assertNotIn("daily_activity", wb_settings.load(directory))
        self.assertFalse(wb_settings.daily_activity_enabled(directory))

    def test_intl_checkin_switch_defaults_on_and_is_strict_json_boolean(self):
        directory = tempfile.mkdtemp(prefix="intl-checkin-route-")
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))
        request = self._save(directory, {"intl_checkin": True})
        self.assertEqual(request.status, 200)
        self.assertIs(request.reply["intl_checkin"], True)
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))
        for value in ("true", 1, None):
            request = self._save(directory, {"intl_checkin": value})
            self.assertEqual(request.status, 400, value)
        self.assertTrue(wb_settings.intl_checkin_enabled(directory))
        self._save(directory, {"intl_checkin": False})
        self.assertFalse(wb_settings.intl_checkin_enabled(directory))


class RandomSlotTests(unittest.TestCase):
    """面板留空时段时：每天随机抽两个、间隔 12 小时、当日不重抽。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="daily-schedule-random-")

    def test_two_slots_twelve_hours_apart(self):
        times = wb_settings.daily_chat_random_times(self.dir)
        self.assertEqual(len(times), 2)
        first = int(times[0][:2]) * 60 + int(times[0][3:])
        second = int(times[1][:2]) * 60 + int(times[1][3:])
        self.assertEqual((second - first) % (24 * 60), 12 * 60)

    def test_minutes_stay_off_the_top_of_the_hour(self):
        """14220 全落在整点批处理窗口，分钟避开 00–04 就绕开了那一段。"""
        for _ in range(20):
            times = wb_settings.daily_chat_random_times(self.dir)
            for slot in times:
                self.assertGreaterEqual(int(slot[3:]), 5)
                self.assertLessEqual(int(slot[3:]), 55)
            os.remove(wb_settings.settings_path(self.dir))

    def test_the_draw_is_stable_within_the_day(self):
        first = wb_settings.daily_chat_random_times(self.dir)
        self.assertEqual(wb_settings.daily_chat_random_times(self.dir), first)
        # 换一天才重抽
        tomorrow = time.time() + 86400
        again = wb_settings.daily_chat_random_times(self.dir, now=tomorrow)
        self.assertEqual(len(again), 2)

    def test_explicit_slots_win_over_the_random_ones(self):
        wb_settings.set_daily_chat_times(self.dir, ["07:15", "19:15"])
        self.assertEqual(wb_settings.daily_chat_effective_times(self.dir),
                         ["07:15", "19:15"])
        wb_settings.set_daily_chat_times(self.dir, [])
        self.assertEqual(len(wb_settings.daily_chat_effective_times(self.dir)), 2)


class DueWindowTests(unittest.TestCase):
    """国际版每日活跃下线后，_due_daily_chat_slot 始终不触发。"""

    def setUp(self):
        pool = mock.MagicMock()
        pool.dir = ""
        pool.accounts = []
        self.sched = wb_scheduler.Scheduler(pool)
        self.sched.log = lambda *a, **k: None
        self.sched.daily_chat_times = ["09:37"]

    def at(self, hour, minute, day=21):
        return time.struct_time((2026, 10, day, hour, minute, 0, 2, 294, -1))

    def test_retired_due_slot_never_fires(self):
        for t in (self.at(9, 36), self.at(9, 37), self.at(10, 5), self.at(22, 0)):
            self.assertEqual(self.sched._due_daily_chat_slot(t), "")


class HangWatchdogTests(unittest.TestCase):
    """一个账号卡在网络上，不能把整轮巡检拖住，也不能把活跃名额带走。"""

    def setUp(self):
        pool = mock.MagicMock()
        pool.dir = ""
        pool.accounts = []
        self.sched = wb_scheduler.Scheduler(pool)
        self.logs = []
        self.sched.log = lambda msg, *a, **k: self.logs.append(msg)

    def account(self, hang=True):
        import threading
        acc = mock.MagicMock()
        acc.uid = "58eb0b70-0000-0000-0000-000000000001"
        acc.can_daily_chat.return_value = True
        release = threading.Event()
        self.release = release

        def daily_chat(trigger="unknown"):
            if hang:
                release.wait(30)          # 模拟卡在 socket 上：不返回
            return {"ok": True, "msg": "done"}

        acc.daily_chat.side_effect = daily_chat
        acc.web_conversation_reclaim.return_value = 2
        return acc

    def test_a_hung_account_is_abandoned_and_its_conversations_reclaimed(self):
        acc = self.account()
        started = time.time()
        try:
            ok = self.sched._run_one_daily_chat(acc, wait=0.2)
        finally:
            self.release.set()
        self.assertFalse(ok, "卡住的账号不能算成功")
        self.assertLess(time.time() - started, 5, "不能等它自己返回")
        acc.web_conversation_reclaim.assert_called_once_with(0)
        self.assertIn("仍未返回", " ".join(self.logs))
        self.assertEqual(self.sched._daily_chat_live, {}, "运行中状态要清掉")

    def test_the_abandoned_account_still_gets_an_activity_record(self):
        acc = self.account()
        try:
            with mock.patch("wb_activity.record_attempt") as record:
                self.sched._run_one_daily_chat(acc, wait=0.2)
        finally:
            self.release.set()
        self.assertTrue(record.called, "放弃也要落一条结论，面板上不能一片空白")
        res = record.call_args[0][3]
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("phase"), "hang")

    def test_a_normal_account_still_reports_success(self):
        acc = self.account(hang=False)
        self.assertTrue(self.sched._run_one_daily_chat(acc, wait=5))
        acc.web_conversation_reclaim.assert_not_called()

    def test_wait_zero_means_no_deadline(self):
        """预算 0（不限制）时不能自己造一个截止时间出来。"""
        acc = self.account(hang=False)
        with mock.patch.object(self.sched, "_daily_chat_budget", return_value=0):
            self.assertTrue(self.sched._run_one_daily_chat(acc))

    def test_abandoned_workers_are_bounded(self):
        """卡住的线程通常几十秒就结束；病态情况下也不能无限堆。"""
        import threading
        alive = [mock.MagicMock() for _ in range(wb_scheduler.DAILY_CHAT_ABANDONED_MAX)]
        for item in alive:
            item.is_alive.return_value = True
        self.sched._daily_chat_abandoned = list(alive)
        acc = self.account(hang=False)
        self.assertFalse(self.sched._run_one_daily_chat(acc, wait=5),
                         "线程堆到上限时这一轮跳过，而不是继续开新的")
        acc.daily_chat.assert_not_called()
        self.assertIn("跳过", " ".join(self.logs))

    def test_finished_abandoned_workers_are_forgotten(self):
        dead = mock.MagicMock()
        dead.is_alive.return_value = False
        self.sched._daily_chat_abandoned = [dead]
        acc = self.account(hang=False)
        self.assertTrue(self.sched._run_one_daily_chat(acc, wait=5))
        self.assertEqual(self.sched._daily_chat_abandoned, [],
                         "已经结束的线程要从计数里去掉，否则会一直占着上限")

    def test_a_hung_account_counts_against_the_cap(self):
        acc = self.account()
        try:
            self.sched._run_one_daily_chat(acc, wait=0.2)
        finally:
            self.release.set()
        self.assertEqual(len(self.sched._daily_chat_abandoned), 1)
        status = self.sched._daily_chat_status()
        self.assertIs(status["retired"], True)
        self.assertEqual(status["abandoned"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
