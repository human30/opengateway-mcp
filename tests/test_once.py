"""What is kept of a paid request that failed halfway."""

from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest import mock

from stdio_client import ROOT

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from opengateway_mcp import once
from opengateway_mcp.once import PaidParts


class PaidPartsTest(unittest.TestCase):
    def test_a_part_stays_until_all_who_used_it_are_done(self):
        parts = PaidParts()
        parts.put("query", "first", 1)
        self.assertEqual(parts.get("query", "second"), 1)
        parts.done("second")
        self.assertEqual(parts.get("query", "first"), 1)
        parts.done("first")
        self.assertIsNone(parts.get("query", "first"))

    def test_parts_expire(self):
        parts = PaidParts(keep_s=60)
        with mock.patch.object(once.time, "monotonic", return_value=1000.0) as now:
            parts.put("a", "x", 1)
            now.return_value = 1059.0
            self.assertEqual(parts.get("a", "x"), 1)  # Using it doesn't prolong it.
            now.return_value = 1061.0
            self.assertIsNone(parts.get("a", "x"))

    def test_the_oldest_go_when_there_are_too_many(self):
        parts = PaidParts(most=2)
        for name in "abc":
            parts.put(name, "x", name)
        self.assertEqual([parts.get(name, "x") for name in "abc"], [None, "b", "c"])

    def test_many_threads_at_once(self):
        parts, trouble = PaidParts(most=8), []

        def work(user):
            try:
                for number in range(300):
                    key = str(number % 12)
                    if parts.get(key, user) not in (None, key):
                        raise AssertionError("mixed up")
                    parts.put(key, user, key)
                    if number % 7 == 0:
                        parts.done(user)
                parts.done(user)
            except BaseException as exc:
                trouble.append(exc)

        threads = [threading.Thread(target=work, args=(str(n),)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(trouble, [])
        self.assertEqual(parts._parts, {})


if __name__ == "__main__":
    unittest.main()
