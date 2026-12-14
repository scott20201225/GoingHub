"""Synthetic admission tests. No listener, account files or upstream calls."""

import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_http_access as access


class ChatSlotTests(unittest.TestCase):
    def setUp(self):
        self.slots = access._ChatSlots(2)
        self.app = SimpleNamespace(_chat_slots=self.slots, MAX_CONCURRENT_CHAT=2,
                                   CHAT_SLOT_WAIT_SECONDS=3.0, CHAT_SLOTS_AUTO=False,
                                   CHAT_SLOTS_FLOOR=2, log=Mock())
        runtime = patch.object(access, "app", self.app, create=True)
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_shrink_drains_existing_leases(self):
        self.assertTrue(self.slots.acquire(False))
        self.assertTrue(self.slots.acquire(False))
        access.apply_chat_slots(1, 0.25)
        self.assertIs(self.app._chat_slots, self.slots)
        self.assertEqual((self.app.MAX_CONCURRENT_CHAT, self.app.CHAT_SLOT_WAIT_SECONDS),
                         (1, 0.25))
        self.assertEqual(access.chat_slot_counts(), (2, 0))
        self.assertFalse(self.slots.acquire(False))
        self.slots.release()
        self.assertFalse(self.slots.acquire(timeout=0))
        self.slots.release()
        with self.slots:
            self.assertEqual(access.chat_slot_counts(), (1, 0))
        self.assertEqual(access.chat_slot_counts(), (0, 0))
        with self.assertRaises(ValueError):
            self.slots.release()

    def _queue_one(self):
        slots = self.slots
        waiting = threading.Event()
        original_wait = slots._cond.wait
        results = []

        def observe(timeout):
            waiting.set()
            return original_wait(timeout)

        with patch.object(slots._cond, "wait", observe):
            thread = threading.Thread(target=lambda: results.append(slots.acquire(timeout=2)))
            thread.start()
            self.addCleanup(thread.join, 3)
            self.assertTrue(waiting.wait(1))
        return thread, results

    def test_expand_wakes_existing_waiter(self):
        access.apply_chat_slots(1, 2)
        self.assertTrue(self.slots.acquire(False))
        thread, results = self._queue_one()
        self.assertEqual(access.chat_slot_counts(), (1, 1))
        access.apply_chat_slots(2, 0)
        self.assertIs(self.app._chat_slots, self.slots)
        thread.join(3)
        self.assertEqual(results, [True])
        self.assertEqual(access.chat_slot_counts(), (2, 0))
        self.assertFalse(self.slots.acquire(False))
        self.slots.release(2)
        self.assertEqual(access.chat_slot_counts(), (0, 0))

    def test_queued_request_waits_for_capacity_after_shrink(self):
        self.assertTrue(self.slots.acquire(False))
        self.assertTrue(self.slots.acquire(False))
        thread, results = self._queue_one()
        self.assertEqual(access.chat_slot_counts(), (2, 1))
        access.apply_chat_slots(1, 0)
        self.slots.release()
        self.assertEqual(access.chat_slot_counts(), (1, 1))
        self.slots.release()
        thread.join(3)
        self.assertEqual(results, [True])
        self.assertEqual(access.chat_slot_counts(), (1, 0))
        self.slots.release()

    def test_timeout_and_nonblocking_contract(self):
        with self.slots, self.slots:
            self.assertFalse(self.slots.acquire(timeout=0.01))
            self.assertFalse(self.slots.acquire(blocking=False))
            with self.assertRaises(ValueError):
                self.slots.acquire(False, timeout=0)
            with self.assertRaises(ValueError):
                self.slots.release(3)
            self.assertEqual(access.chat_slot_counts(), (2, 0))

    def test_auto_only_grows_and_preserves_holder(self):
        self.assertEqual(access.resize_chat_slots(5), 2)
        self.app.CHAT_SLOTS_AUTO = True
        with self.slots:
            self.assertEqual(access.resize_chat_slots(3), 3)
            self.assertEqual(access.resize_chat_slots(1), 3)
            self.assertEqual(access.resize_chat_slots("invalid"), 3)
            self.assertIs(self.app._chat_slots, self.slots)
            with self.slots, self.slots:
                self.assertFalse(self.slots.acquire(False))
        self.assertEqual(self.app.CHAT_SLOT_WAIT_SECONDS, 3.0)
        self.assertEqual(access.chat_slot_counts(), (0, 0))

    def test_invalid_updates_do_not_change_state(self):
        for limit, wait in [(0, 1), (True, 1), (1.5, 1), (3, -1), (3, True),
                            (3, float("inf")), (3, float("nan")), (3, None)]:
            with self.subTest(limit=limit, wait=wait), self.assertRaises(ValueError):
                access.apply_chat_slots(limit, wait)
        self.assertEqual(self.app.MAX_CONCURRENT_CHAT, 2)
        self.assertEqual(self.app.CHAT_SLOT_WAIT_SECONDS, 3.0)
        with self.slots, self.slots:
            self.assertFalse(self.slots.acquire(False))


if __name__ == "__main__":
    unittest.main()
