"""Local tests, with no network or group delivery."""
import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import model_alerts as alerts


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 15, 21, tzinfo=alerts.ZONE)
        self.item = dict(vendor="deepseek", version="DeepSeek-V4.1-Flash-1214",
                         date="2026-12-14", title="新版发布", change="并行工具调用",
                         results="官方自测", access="API", significant=True, verified=True,
                         urls=["https://api-docs.deepseek.com/updates/"])
        self.state = dict(known={}, pending={}, chat="oc_test")

    def add(self, initial=False, **updates):
        alerts.process(self.state, dict(items=[dict(self.item, **updates)], uncertain_vendors=[]),
                       self.now, initial)

    def test_baseline_and_aliases_are_silent(self):
        self.add(True)
        self.add(version="v4.1 1214")
        self.add(version="DeepSeek V4.1 Flash 1214")
        self.assertFalse(self.state["pending"])
        self.assertEqual(len(self.state["known"]), 1)

    def test_reject_unverified_unimportant_stale_or_unsafe(self):
        for edit in [dict(verified=False), dict(significant=False), dict(date="2026-12-13"),
                     dict(date="2026-12-16"), dict(title="<at id=all>"), dict(urls=[]),
                     dict(urls=["https://deepseek.com.example.org/"]),
                     dict(urls=["https://github.com/not-deepseek/ai"])]:
            self.add(**edit)
        self.assertFalse(self.state["pending"])
        self.assertTrue(alerts.official("deepseek","https://huggingface.co/deepseek-ai/DS"))

    def test_retry_does_not_duplicate_sent_card(self):
        self.add()
        self.add()
        self.assertEqual(len(self.state["pending"]), 1)
        key, = self.state["pending"]
        with tempfile.TemporaryDirectory() as folder, patch.object(alerts, "BASE", Path(folder)), \
                patch.object(subprocess, "run") as send:
            send.return_value.stdout = '{"ok":false}'
            with self.assertRaises(RuntimeError):
                alerts.flush(self.state, self.now)
            self.assertIn(key, self.state["pending"])
            send.return_value.stdout = '{"ok":true,"data":{"chat_id":"oc_test","message_id":"om_test"}}'
            alerts.flush(self.state, self.now)
            alerts.deliver("oc_test", key, self.item)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0].args, send.call_args_list[1].args)
            self.assertFalse(self.state["pending"])
            self.assertIn("新版发布", json.loads(send.call_args.kwargs["input"])["header"]["title"]["content"])

    def test_source_outage_keeps_baseline(self):
        old = {"site": ["old"]}
        current, delta = alerts.changes([dict(url="site", error="timeout")], old)
        self.assertEqual(current, old)
        self.assertFalse(delta)
        _, delta = alerts.changes([dict(url="site", vendor="a", kind="news",
                                        lines=["new", "old"])], current)
        self.assertEqual(delta, {"a/news": "new"})

    def test_no_search_no_output(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"type":"turn.completed"}'
            with self.assertRaises(RuntimeError):
                alerts.review(self.now, {}, [], [], False)
