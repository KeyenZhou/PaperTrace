"""Regression tests for the 2026-12-16 KernelMan omission. No live sends."""
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daily_brief as brief
import discovery
import model_alerts as alerts
import radar


DAY = dt.date(2026, 12, 16)
ARTICLE = "https://www.aitntnews.com/newDetail.html?newId=32212"
SOURCE = "https://github.com/thu-pacman/chitu/blob/public-main/docs/zh/LOW_LATENCY_INFER_ON_950.md"
HEADLINE = "单请求输出 1300 Token/s，清程极智首发华为昇腾 950 + DeepSeek 超高速推理方案"


class DiscoveryTests(unittest.TestCase):
    def test_body_captures_official_doc_but_not_footer(self):
        page = ('{"datePublished":"2026-12-15 16:40"}<p>推理' + 'a' * 2100 +
                f'</p><p>KernelMan 优化</p><p>{SOURCE}</p>AITNT资源拓展'
                '<p>https://github.com/example/demo/blob/main/a.md</p>')
        rows = [dict(title=HEADLINE, url=ARTICLE)]
        with patch.object(radar, "urlopen", return_value=io.BytesIO(page.encode())):
            radar.enrich_news(rows)
        self.assertIn("KernelMan", rows[0]["abstract"][:280])
        self.assertEqual(rows[0]["links"], [SOURCE])
        self.assertEqual(rows[0]["updated"], "2026-12-15 16:40")

    def test_recover_without_kernelman_in_title_and_dedup(self):
        html = f'<a href="/newDetail.html?newId=32212"><span>{HEADLINE}</span></a>'
        _, _, rows = radar.parse_source(io.BytesIO(html.encode()), "https://www.aitntnews.com/", "aitnt")
        rows[0]["sources"] = ["AITNT"]
        selected, priority = discovery.merge(rows, [], [])
        self.assertEqual(selected, [0])
        self.assertEqual(rows[0]["url"], ARTICLE)
        news = dict(title="KernelMan", abstract="算子智能体", url=SOURCE,
                    related=ARTICLE.replace("www.", ""), sources=["主动检索"])
        selected, priority = discovery.merge(rows, [], [news, news])
        self.assertEqual((selected, priority, len(rows)), ([0], [0], 1))
        self.assertIn(SOURCE, rows[0]["links"])
        self.assertIn("算子智能体", rows[0]["abstract"])

    def test_commit_metadata_and_bad_aitnt(self):
        example = [dict(html_url=SOURCE, commit=dict(author=dict(name="author"),
                   committer=dict(date="2026-12-15"), message="new support\nhardware"))]
        _, _, rows = radar.parse_source(io.BytesIO(json.dumps(example).encode()), SOURCE, "github_commits")
        self.assertEqual(rows[0]["abstract"], "hardware")
        with self.assertRaises(ValueError):
            radar.parse_source(io.BytesIO(b"<html></html>"), ARTICLE, "aitnt")

    def test_each_question_and_partial_failure(self):
        calls = []
        def fake(prompt, spec, work, **opts):
            calls.append((work.name, opts))
            if work.name == "1":
                raise RuntimeError("offline")
            return dict(items=[dict(title="test", url=SOURCE, related="", date=date, evidence="test")
                               for date in ("2026-12-16", "2026-12-17", "2026-12-10")])
        questions = [dict(question=q, file=q, evidence="test") for q in ("算子", "评测")]
        rows, coverage = discovery.discover(DAY, questions, Path("test"), fake, brief.schema)
        self.assertEqual(len(rows), 1)
        self.assertIn("失败", coverage[1])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(o["search"] and o["require_search"] and o["research_only"] for _, o in calls))

    def test_daily_editor_receives_new_material_even_without_fixed_delta(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = root / "scan.json"
            current.write_text('{"papers":[{}]}')
            qs = json.dumps([dict(question="算子", file="kernel.md", evidence="硬件")])
            def fake(prompt, spec, work, **opts):
                if work.name != "editor":
                    return dict(items=[dict(title="KernelMan", url=SOURCE, related=ARTICLE,
                                            date="2026-12-15", evidence="实测条件")])
                self.assertIn(SOURCE, prompt)
                self.assertIn(ARTICLE, prompt)
                return dict(items=[dict(id=0, paragraph=f"正文[原文]({SOURCE})")], notes="验证")
            with patch.object(brief, "ROOT", root), patch.object(brief, "today", return_value=DAY), \
                 patch.object(brief, "scan", return_value=(current, None)), \
                 patch.object(brief, "review", return_value=[]), patch.object(brief, "radar", return_value=qs), \
                 patch.object(brief, "model", side_effect=fake):
                (root / "AGENTS.md").write_text("test")
                brief.generate(DAY, root)
                self.assertIn(SOURCE, (root / "ready.md").read_text())
                self.assertIn("kernel.md", (root / "reports/2026-12-16-notes.md").read_text())
                current.write_text('{"papers":[]}')
                with self.assertRaises(RuntimeError):
                    brief.generate(DAY, root)

    def test_baseline_and_verified_technology(self):
        now = dt.datetime(2026, 12, 16, 10, tzinfo=alerts.ZONE)
        state = dict(known={}, pending={}, started="2026-12-15")
        event = dict(vendor="inference", version="Chitu-950", date="2026-12-15", title="新推理方案",
                     change="算子优化", results="实测条件", access="复现", urls=[SOURCE],
                     significant=True, verified=True)
        def fake(*args, tech=False, **kwargs):
            if not tech:
                raise RuntimeError("offline")
            return dict(items=[event], uncertain_vendors=[], searches=1)
        with tempfile.TemporaryDirectory() as folder, patch.object(alerts, "review", side_effect=fake):
            alerts.review_channels(state, now, {}, [], Path(folder), False)
            self.assertFalse(state["pending"])
            event.update(date="2026-12-16", version="另一标题")
            alerts.review_channels(state, now, {}, [], Path(folder), False)
            self.assertFalse(state["pending"])
            event.update(urls=["https://github.com/thu-pacman/chitu/releases/tag/new"])
            alerts.review_channels(state, now, {}, [], Path(folder), False)
            self.assertEqual(len(state["pending"]), 1)
            self.assertIn("前沿技术快讯", alerts.card(event)["header"]["title"]["content"])
            for url in (ARTICLE, "https://github.com/thu-pacman/chitu-fake/xx", "https://example.org/fake"):
                self.assertFalse(alerts.eligible(dict(event, urls=[url]), now))
