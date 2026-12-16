"""Offline unit tests for feishu_bot and feishu_inbox."""
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import feishu_bot
import feishu_inbox


class FeishuInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "runs" / "feishu-inbox.sqlite3"
        self.patches = [
            mock.patch.object(feishu_inbox, "DB", self.db_path),
            mock.patch.object(feishu_inbox, "GROUP", None),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("PAPERTRACE_INBOX_CHAT_ID", None)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_any_chat_accepted_by_default_and_env_override(self):
        with mock.patch.object(feishu_inbox, "signal_session") as sig:
            reply = feishu_inbox.receive(
                "oc_custom_group",
                "om_1",
                "分析一下这篇论文",
                "local",
                chat_type="group",
                sender_id="ou_alice",
                scope_questions=[{"question": "Q1", "evidence": "E1", "scope": "custom"}],
            )
        self.assertIsNone(reply)
        sig.assert_called_once()
        rows = feishu_inbox.pending()
        self.assertEqual([r["message_id"] for r in rows], ["om_1"])
        self.assertEqual(rows[0]["chat_id"], "oc_custom_group")
        self.assertEqual(rows[0]["chat_type"], "group")
        self.assertEqual(rows[0]["sender_id"], "ou_alice")
        self.assertEqual(rows[0]["tracking_questions"], [{"question": "Q1", "evidence": "E1", "scope": "custom"}])

        os.environ["PAPERTRACE_INBOX_CHAT_ID"] = "oc_only_this,oc_second"
        reply_other = feishu_inbox.receive("oc_other_group", "om_2", "分析一下", "local_fallback")
        self.assertEqual(reply_other, "local_fallback")
        self.assertEqual([r["message_id"] for r in feishu_inbox.pending()], ["om_1"])

    def test_pending_filters_by_chat_and_sender(self):
        with mock.patch.object(feishu_inbox, "signal_session"):
            feishu_inbox.receive("oc_a", "om_a1", "问题A", "ctx", sender_id="ou_alice")
            feishu_inbox.receive("oc_b", "om_b1", "问题B", "ctx", sender_id="ou_bob")
            feishu_inbox.receive("oc_dm", "om_dm1", "私聊问题", "ctx", chat_type="p2p", sender_id="ou_alice")

        self.assertEqual([r["message_id"] for r in feishu_inbox.pending(chat_id="oc_b")], ["om_b1"])
        self.assertEqual(
            [r["message_id"] for r in feishu_inbox.pending(sender_id="ou_alice")],
            ["om_a1", "om_dm1"],
        )

    def test_local_only_and_empty_mentions_do_not_block_pending(self):
        with mock.patch.object(feishu_inbox, "signal_session") as sig:
            for idx, text in enumerate(["你好", "最新日报", "当前关注方向", "本地: 算子", "", "   ", "hello"], 1):
                resp = feishu_inbox.receive("oc_g", f"om_local_{idx}", text, "LOCAL_REPORT")
                if text in ("你好", "hello"):
                    self.assertEqual(resp, "你好，我在！有什么想问的？")
                else:
                    self.assertEqual(resp, "LOCAL_REPORT")
            sig.assert_not_called()

            ack = feishu_inbox.receive("oc_g", "om_real", "帮我对比 vLLM 和 SGLang 的解码优化", "LOCAL")
            self.assertIsNone(ack)
            sig.assert_called_once()

        rows = feishu_inbox.pending()
        self.assertEqual([r["message_id"] for r in rows], ["om_real"])

        with closing(sqlite3.connect(self.db_path)) as db:
            done_flags = db.execute("SELECT done FROM mentions WHERE local_only=1").fetchall()
        self.assertTrue(done_flags and all(flag == (1,) for flag in done_flags))

    def test_schema_migration_and_legacy_undone_local_only_rows(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""CREATE TABLE mentions (
                message_id TEXT PRIMARY KEY, question TEXT NOT NULL, context TEXT NOT NULL,
                local_only INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0, response TEXT
            )""")
            for i in range(6):
                db.execute(
                    "INSERT INTO mentions(message_id, question, context, local_only, done) "
                    "VALUES(?,?,?,?,0)",
                    (f"om_legacy_{i}", "你好", "你好", 1),
                )
            db.execute(
                "INSERT INTO mentions(message_id, question, context, local_only, done) "
                "VALUES(?,?,?,?,0)",
                ("om_real_legacy", "详细分析", "ctx", 0),
            )
        rows = feishu_inbox.pending()
        self.assertEqual([r["message_id"] for r in rows], ["om_real_legacy"])
        self.assertEqual(rows[0]["chat_id"], "")
        self.assertEqual(rows[0]["tracking_questions"], [])

    def test_finish_replies_idempotently_and_surfaces_stderr(self):
        feishu_inbox.receive("oc_g", "om_q1", "深度分析", "ctx")

        failed = subprocess.CompletedProcess(["lark-cli"], 1, b"", b"permission denied")
        with mock.patch.object(feishu_bot, "cli_binary", return_value="/usr/bin/lark-cli"), \
                mock.patch("subprocess.run", return_value=failed):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                feishu_inbox.finish("om_q1", "详细结论")
            self.assertIn("permission denied", ctx.exception.stderr)

        self.assertEqual([r["message_id"] for r in feishu_inbox.pending()], ["om_q1"])

        ok = subprocess.CompletedProcess(["lark-cli"], 0, b"", b"")
        with mock.patch.object(feishu_bot, "cli_binary", return_value="/usr/bin/lark-cli"), \
                mock.patch("subprocess.run", return_value=ok) as run_mock:
            feishu_inbox.finish("om_q1", "详细结论")
            feishu_inbox.finish("om_q1", "重复调用应忽略")

        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        self.assertIn("--idempotency-key", cmd)
        key = cmd[cmd.index("--idempotency-key") + 1]
        self.assertTrue(key.startswith("pt-"))
        self.assertLessEqual(len(key), 50)
        self.assertEqual(feishu_inbox.pending(), [])


class FeishuBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "questions").mkdir(parents=True)
        (self.root / "questions" / "shared.md").write_text(
            "公共算子追踪问题\n\n对比同硬件吞吐。\n", encoding="utf-8"
        )
        (self.root / "reports").mkdir(parents=True)
        (self.root / "reports" / "2026-11-24.md").write_text(
            "# PaperTrace 研究日报 · 2026 年 11 月 24 日\n\n"
            "**vLLM 低并发解码延迟优化**，并发 2 耗时下降。[PR](https://github.com/vllm-project/vllm/pull/1)\n"
            "**跨 GPU/NPU 评测参考**，评估昇腾优化分项数据。[论文](https://arxiv.org/abs/2611.24395)\n",
            encoding="utf-8",
        )
        self.db_path = self.root / "runs" / "feishu-inbox.sqlite3"
        self.patches = [
            mock.patch.object(feishu_bot, "ROOT", self.root),
            mock.patch.object(feishu_inbox, "DB", self.db_path),
            mock.patch.object(feishu_inbox, "GROUP", None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_mentioned_help_replies_locally(self):
        event = {
            "chat_id": "oc_group", "chat_type": "group", "message_id": "om_help",
            "sender_type": "user", "sender_id": "ou_user", "content": "@_user_1 HELP ",
            "mentions": [{"id": "ou_bot", "key": "@_user_1"}],
        }
        msg = feishu_bot.incoming_message(event, None, "ou_bot")
        with mock.patch.object(feishu_bot.feishu_ai, "is_configured", side_effect=AssertionError):
            reply = feishu_bot.dispatch_message(**msg)
        for example in ("最新日报", "当前关注方向", "添加关注", "删除关注"):
            self.assertIn(example, reply)

    def test_group_sources_uses_live_config(self):
        config = self.root / "sources.json"
        config.write_text('{"sources":{"A":"https://a.test","B":{"url":"https://b.test","format":"hf"}}}')
        reply = feishu_bot.dispatch_message("oc_test", "group", "ou_test", "om_sources",
                                            "请发一下完整来源清单？", dedicated_session=True)
        self.assertIn("2 个入口", reply)
        self.assertIn("[A](https://a.test)", reply)
        self.assertIn("[B](https://b.test)", reply)
        config.write_text('{"sources":{"C":"https://c.test"}}')
        self.assertIn("[C](https://c.test)", feishu_bot.answer("日报来源有哪些？"))

    def test_source_discovery_is_queued_for_the_group_session(self):
        question = "请检索示例编译器的发布订阅，并补充到来源清单"
        reply = feishu_bot.dispatch_message("oc_test", "group", "ou_test", "om_discovery",
                                            question, dedicated_session=True, enable_ai=False)
        self.assertIsNone(reply)
        self.assertEqual(feishu_inbox.pending(chat_id="oc_test")[0]["question"], question)

    def test_group_session_search_only_for_questions(self):
        import feishu_session

        tid = "11111111-2222-3333-4444-555555555555"
        output = (f'{{"type":"thread.started","thread_id":"{tid}"}}\n'
                  '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'
                  '{"type":"turn.completed"}\n')
        session = feishu_session.GroupSession("oc_test")
        with mock.patch.object(feishu_session.subprocess, "run", return_value=mock.Mock(stdout=output)) as run, \
             mock.patch.object(session, "history"), mock.patch.object(feishu_bot, "latest_report", return_value=None), \
             mock.patch.object(feishu_session, "finish") as finish:
            session.prepare()
            session.reply(dict(message_id="om_test", question="今天有什么新论文？",
                               sender_id="ou_test", tracking_questions=[]))
        init, reply = [call.args[0] for call in run.call_args_list]
        self.assertIn('web_search="disabled"', init)
        self.assertIn('web_search="live"', reply)
        self.assertEqual(reply[-3:], ["resume", tid, "-"])
        for args in (init, reply):
            self.assertEqual(args[args.index("--model") + 1], "gpt-6.3-astra")
            self.assertIn('model_reasoning_effort="high"', args)
            self.assertIn("model_auto_compact_token_limit=48000", args)
        finish.assert_called_once_with("om_test", "ok")

    def test_group_add_assesses_coverage_and_checks_sources(self):
        import json
        import source_discovery
        import feishu_session

        config = self.root / "sources.json"
        config.write_text('{"sources":{"已配置":"https://example.org/old"}}')
        with mock.patch.dict(os.environ, PAPERTRACE_SOURCE_DISCOVERY_CHAT_ID="oc_test"):
            ack = feishu_bot.dispatch_message("oc_test", "group", "ou_test", "om_sources_add",
                                              "新增关注问题 模型何时发布？ | 比较公告", dedicated_session=True)
            self.assertIn("正在核查", ack)
            row, = feishu_inbox.pending(chat_id="oc_test")
            proposals = [{"name": name, "url": "https://example.org/" + suffix, "format": "feed"}
                         for name, suffix in [("已有", "old"), ("失效", "bad"), ("官方公告", "feed")]]
            decision = dict(short_name="模型发布", evidence="发布时间", coverage="现有入口覆盖不足。", items=proposals)
            with mock.patch.object(feishu_session, "ROOT", self.root), \
                 mock.patch.object(source_discovery, "assess", return_value=decision), \
                 mock.patch.object(source_discovery, "fetch", side_effect=[
                     ValueError("bad"), (None, None, [{"title":"v1","url":"https://example.org/v1"}])]), \
                 mock.patch.object(feishu_session, "finish") as send:
                feishu_session.GroupSession("oc_test").reply(row)
        qs, _ = feishu_bot.scoped_questions("oc_test")
        self.assertEqual([(q["file"], q["evidence"]) for q in qs], [("模型发布.md", "比较公告")])
        self.assertEqual(set(json.loads(config.read_text())["sources"]), {"已配置", "官方公告"})
        mid, reply = send.call_args.args
        self.assertEqual(mid, "om_sources_add")
        self.assertIn("试扫 1 条", reply)
        self.assertIn("未加入「失效」", reply)

    def test_answer_chinese_and_english_queries(self):
        full = feishu_bot.answer("最新日报")
        self.assertIn("PaperTrace 研究日报", full)
        self.assertEqual(feishu_bot.answer(""), full)

        ascend = feishu_bot.answer("昇腾")
        self.assertIn("昇腾", ascend)

        latency = feishu_bot.answer("低并发解码延迟")
        self.assertIn("vLLM", latency)

        fallback = feishu_bot.answer("明天上海天气预报")
        self.assertIn("我可以查询最新研究日报", fallback)

    def test_scoped_questions_isolation_and_crud(self):
        # Group A adds a GPU question; Group B adds an Agent question; Alice adds a private DM question.
        r1 = feishu_bot.dispatch_message(
            "oc_gpu", "group", "ou_alice", "om_1", "添加关注 FP4 GEMM 吞吐上限？ | 看 B200 实测 TFLOPS"
        )
        self.assertIn("已添加到本群关注（第 1 条）", r1)

        r_dup = feishu_bot.dispatch_message(
            "oc_gpu", "group", "ou_bob", "om_2", "添加关注 FP4 GEMM 吞吐上限？"
        )
        self.assertIn("已经在本群关注列表中", r_dup)

        feishu_bot.dispatch_message(
            "oc_agent", "group", "ou_bob", "om_3", "添加关注 长任务 Agent 失败恢复率？"
        )
        feishu_bot.dispatch_message(
            "oc_dm_alice", "p2p", "ou_alice", "om_4", "添加关注 个人关注的端侧量化？"
        )

        # Group A only sees Group A + shared (never Group B or Alice's private DM question)
        gpu_list = feishu_bot.answer("本群关注", chat_id="oc_gpu", chat_type="group", sender_id="ou_alice")
        self.assertIn("FP4 GEMM 吞吐上限？", gpu_list)
        self.assertIn("公共算子追踪问题", gpu_list)
        self.assertNotIn("长任务 Agent 失败恢复率？", gpu_list)
        self.assertNotIn("个人关注的端侧量化？", gpu_list)

        # Alice's DM only sees Alice's personal + shared (never Group A/B)
        alice_dm = feishu_bot.answer("我的关注", chat_id="oc_dm_alice", chat_type="p2p", sender_id="ou_alice")
        self.assertIn("个人关注的端侧量化？", alice_dm)
        self.assertIn("公共算子追踪问题", alice_dm)
        self.assertNotIn("FP4 GEMM 吞吐上限？", alice_dm)

        # Remove Group A's 1st question; shared question remains intact
        rm = feishu_bot.dispatch_message("oc_gpu", "group", "ou_alice", "om_5", "删除关注 1")
        self.assertIn("已从本群关注移除第 1 条", rm)
        self.assertTrue((self.root / "questions" / "shared.md").exists())
        self.assertEqual(feishu_inbox.pending(), [])

    def test_complex_question_with_fangxiang_queues_with_scoped_context(self):
        feishu_bot.dispatch_message("oc_gpu", "group", "ou_alice", "om_add", "添加关注 通信计算重叠优化？")
        with mock.patch.object(feishu_inbox, "signal_session") as sig, \
                mock.patch.object(feishu_bot.feishu_ai, "is_configured", return_value=False):
            resp = feishu_bot.dispatch_message(
                "oc_gpu", "group", "ou_alice", "om_deep", "你现在运行在哪？今年有什么新方向？"
            )
        self.assertIsNone(resp)
        sig.assert_called_once()
        rows = feishu_inbox.pending()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["chat_id"], "oc_gpu")
        self.assertEqual(rows[0]["sender_id"], "ou_alice")
        qs = [q["question"] for q in rows[0]["tracking_questions"]]
        self.assertIn("通信计算重叠优化？", qs)
        self.assertIn("公共算子追踪问题", qs)

    def test_hybrid_local_hit_replies_immediately_and_miss_triggers_ai(self):
        # 1. Keyword hit in report replies directly without invoking AI or leaving pending row.
        with mock.patch.object(feishu_bot.feishu_ai, "reply_if_configured") as ai_mock:
            hit_reply = feishu_bot.dispatch_message("oc_gpu", "group", "ou_alice", "om_hit", "昇腾")
        self.assertIsNotNone(hit_reply)
        self.assertIn("昇腾", hit_reply)
        ai_mock.assert_not_called()
        self.assertEqual(feishu_inbox.pending(), [])

        # 2. Local miss ("你现在运行在哪") must NOT false-hit "运行日志", and calls AI directly when configured.
        sent = []

        def fake_finish(mid, text):
            feishu_inbox.finish(mid, text, send_fn=lambda m, t: sent.append((m, t)))

        fake_http_resp = mock.MagicMock()
        fake_http_resp.__enter__.return_value = fake_http_resp
        fake_http_resp.read.return_value = (
            '{"choices":[{"message":{"content":"我现在运行在 Linux 服务器上。"}}]}'.encode("utf-8")
        )
        env = {"PAPERTRACE_LLM_API_KEY": "sk-test", "PAPERTRACE_LLM_MODEL": "test-model"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(feishu_bot.feishu_ai, "urlopen", return_value=fake_http_resp), \
                mock.patch.object(feishu_inbox, "signal_session"):
            miss_reply = feishu_bot.dispatch_message(
                "oc_gpu", "group", "ou_alice", "om_miss", "你现在运行在哪", finish_fn=fake_finish
            )
        self.assertIsNone(miss_reply)
        self.assertEqual(sent, [("om_miss", "我现在运行在 Linux 服务器上。")])
        self.assertEqual(feishu_inbox.pending(), [])

        # 3. AI error leaves message safely pending in inbox for retry/manual finish.
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(feishu_bot.feishu_ai, "urlopen", side_effect=OSError("timeout")), \
                mock.patch.object(feishu_inbox, "signal_session"):
            feishu_bot.dispatch_message(
                "oc_gpu", "group", "ou_alice", "om_err", "对比 FP4 和 FP8 取舍", finish_fn=fake_finish
            )
        self.assertEqual([r["message_id"] for r in feishu_inbox.pending()], ["om_err"])

    def test_ai_cmd_hook_generates_reply(self):
        fake_proc = subprocess.CompletedProcess(["my-ai"], 0, "自定义 AI 回复".encode("utf-8"), b"")
        with mock.patch.dict(os.environ, {"PAPERTRACE_AI_CMD": "my-ai --stdin"}, clear=False), \
                mock.patch("feishu_ai.subprocess.run", return_value=fake_proc) as run_mock:
            text = feishu_bot.feishu_ai.generate_reply("解释一下原理", chat_type="p2p")
        self.assertEqual(text, "自定义 AI 回复")
        run_mock.assert_called_once()

    def test_scoped_report_override_and_fallback(self):
        scoped_dir = self.root / "reports" / "chats" / "oc_gpu"
        scoped_dir.mkdir(parents=True)
        (scoped_dir / "2026-11-28.md").write_text(
            "# GPU 群专属日报\n\n**TileLang 新内核** [链接](https://github.com/tile-ai/tilelang)\n",
            encoding="utf-8",
        )
        gpu_report = feishu_bot.answer("最新日报", chat_id="oc_gpu", chat_type="group")
        self.assertIn("GPU 群专属日报", gpu_report)

        other_report = feishu_bot.answer("最新日报", chat_id="oc_other", chat_type="group")
        self.assertIn("PaperTrace 研究日报", other_report)

    def test_path_traversal_rejected(self):
        with self.assertRaises(ValueError):
            feishu_bot.scope_questions_dir(chat_id="../evil", chat_type="group")
        with self.assertRaises(ValueError):
            feishu_bot.scope_questions_dir(chat_id="oc_1", chat_type="p2p", sender_id="a/b")

    def test_truncate_markdown_preserves_lines(self):
        lines = [f"- 条目 {i} [链接](https://example.com/{i})" for i in range(100)]
        text = "\n".join(lines)
        truncated = feishu_bot._truncate_markdown(text, limit=300)
        self.assertLessEqual(len(truncated), 300)
        self.assertTrue(truncated.endswith("…（内容已截断）"))
        body_part = truncated.removesuffix("\n\n…（内容已截断）")
        for line in body_part.splitlines():
            self.assertTrue(line.endswith(")"), f"broken markdown link in line: {line}")

    def test_incoming_message_multi_group_and_dm(self):
        group_ev = {
            "chat_id": "oc_1",
            "chat_type": "group",
            "sender_type": "user",
            "sender_id": "ou_alice",
            "message_id": "om_1",
            "content": "@_user_1 今天有哪些昇腾优化",
            "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "助手"}],
        }
        self.assertEqual(feishu_bot.group_question(group_ev, "oc_1", "ou_bot"), "今天有哪些昇腾优化")
        self.assertIsNone(feishu_bot.group_question(group_ev, "oc_2", "ou_bot"))
        parsed = feishu_bot.incoming_message(group_ev, None, "ou_bot")
        self.assertEqual(parsed["chat_id"], "oc_1")
        self.assertEqual(parsed["sender_id"], "ou_alice")
        self.assertIsNotNone(feishu_bot.incoming_message(group_ev, ["oc_2", "oc_1"], "ou_bot"))

        dm_ev = {
            "chat_id": "oc_dm",
            "chat_type": "p2p",
            "sender_type": "user",
            "sender_id": "ou_alice",
            "message_id": "om_dm",
            "content": "我的关注",
        }
        dm_parsed = feishu_bot.incoming_message(dm_ev, ["oc_1"], "ou_bot", allow_dm=True)
        self.assertEqual(dm_parsed["chat_type"], "p2p")
        self.assertEqual(dm_parsed["question"], "我的关注")
        self.assertIsNone(feishu_bot.incoming_message(dm_ev, ["oc_1"], "ou_bot", allow_dm=False))

    def test_listen_cli_skips_reply_when_queued_and_supports_dm(self):
        events = [
            '{"chat_id":"oc_1","chat_type":"group","sender_type":"user","sender_id":"ou_a","message_id":"om_q",'
            '"content":"@_user_1 深度对比一下","mentions":[{"id":"ou_bot","key":"@_user_1","name":"助手"}]}\n',
            '{"chat_id":"oc_dm","chat_type":"p2p","sender_type":"user","sender_id":"ou_a","message_id":"om_dm",'
            '"content":"你好"}\n',
        ]

        class FakeStream:
            returncode = 0

            def __init__(self):
                self.stdout = [line.encode("utf-8") for line in events]
                self.stdin = mock.MagicMock()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(feishu_bot, "cli_binary", return_value="/usr/bin/lark-cli"), \
                mock.patch("subprocess.check_output", return_value=b'{"ok":true,"data":{"open_id":"ou_bot"}}'), \
                mock.patch("subprocess.Popen", return_value=FakeStream()), \
                mock.patch.object(feishu_inbox, "signal_session"), \
                mock.patch.object(feishu_bot.feishu_ai, "is_configured", return_value=False), \
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run_mock, \
                mock.patch("time.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                feishu_bot.listen_cli(None, allow_dm=True)

        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--message-id") + 1], "om_dm")
        self.assertEqual([r["message_id"] for r in feishu_inbox.pending()], ["om_q"])


if __name__ == "__main__":
    unittest.main()
