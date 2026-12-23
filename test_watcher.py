"""Unit tests for the zero-token freelance watcher."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

import watcher


class TestFreelanceWatcher(unittest.TestCase):
    def test_detect_badge_increase_only_triggers_on_growth(self) -> None:
        prev = {"kwork_inbox": 1, "kwork_orders": 0, "fl_messages": 0}
        self.assertEqual(watcher.detect_badge_increase(prev, dict(prev)), [])
        self.assertEqual(
            watcher.detect_badge_increase(prev, {"kwork_inbox": 0, "kwork_orders": 0, "fl_messages": 0}),
            [],
        )
        events = watcher.detect_badge_increase(
            prev, {"kwork_inbox": 2, "kwork_orders": 1, "fl_messages": 0}
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["metric"], "kwork_inbox")
        self.assertEqual(events[1]["metric"], "kwork_orders")

    def test_read_cdp_port_parses_file_and_errors_cleanly_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / "DevToolsActivePort"
            with self.assertRaises(FileNotFoundError):
                watcher.read_cdp_port(missing)

            missing.write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")
            self.assertEqual(watcher.read_cdp_port(missing), 9222)

    def test_is_freelance_sender(self) -> None:
        self.assertTrue(watcher.is_freelance_sender("Kwork <noreply@kwork.ru>"))
        self.assertTrue(watcher.is_freelance_sender("FL.ru <support@fl.ru>"))
        self.assertFalse(watcher.is_freelance_sender("newsletter@example.com"))


if __name__ == "__main__":
    unittest.main()
