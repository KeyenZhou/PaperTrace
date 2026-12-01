"""Durable handoff between the Feishu listener and its dedicated Codex chat."""
import argparse
import ctypes
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing

from radar import ROOT

GROUP = None
DB = ROOT / "runs" / "feishu-inbox.sqlite3"


def _allowed_groups():
    raw = os.environ.get("PAPERTRACE_INBOX_CHAT_ID", "").strip()
    if raw:
        return {item.strip() for item in raw.split(",") if item.strip()}
    if isinstance(GROUP, str) and GROUP.strip():
        return {GROUP.strip()}
    if GROUP:
        return set(GROUP)
    return None


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS mentions (
        message_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL DEFAULT '',
        chat_type TEXT NOT NULL DEFAULT 'group',
        sender_id TEXT NOT NULL DEFAULT '',
        question TEXT NOT NULL,
        context TEXT NOT NULL,
        questions_json TEXT NOT NULL DEFAULT '[]',
        local_only INTEGER NOT NULL,
        done INTEGER NOT NULL DEFAULT 0,
        response TEXT
    )""")
    existing = {row["name"] for row in db.execute("PRAGMA table_info(mentions)")}
    migrations = (
        ("chat_id", "TEXT NOT NULL DEFAULT ''"),
        ("chat_type", "TEXT NOT NULL DEFAULT 'group'"),
        ("sender_id", "TEXT NOT NULL DEFAULT ''"),
        ("questions_json", "TEXT NOT NULL DEFAULT '[]'"),
    )
    for col, spec in migrations:
        if col not in existing:
            db.execute(f"ALTER TABLE mentions ADD COLUMN {col} {spec}")
    return db


def open_event():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateEventW
    create.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)
    create.restype = ctypes.c_void_p
    event = create(None, False, False, "Local\\PaperTraceFeishuInbox")
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    return event


def signal_session():
    if sys.platform == "win32":
        import _winapi
        event = open_event()
        try:
            _winapi.SetEvent(event)
        finally:
            _winapi.CloseHandle(event)


def _format_row(row):
    item = dict(row)
    raw = item.pop("questions_json", "[]") or "[]"
    try:
        item["tracking_questions"] = json.loads(raw)
    except ValueError:
        item["tracking_questions"] = []
    return item


def pending(wait=False, chat_id=None, sender_id=None):
    with ExitStack() as stack:
        event = None
        if wait and os.name == "nt":
            import _winapi
            try:
                event = open_event()
                stack.callback(_winapi.CloseHandle, event)
            except OSError:
                pass
        db = stack.enter_context(closing(connect()))
        clauses = ["done=0", "local_only=0"]
        params = []
        if chat_id:
            clauses.append("chat_id=?")
            params.append(chat_id)
        if sender_id:
            clauses.append("sender_id=?")
            params.append(sender_id)
        sql = f"SELECT * FROM mentions WHERE {' AND '.join(clauses)} ORDER BY rowid LIMIT 5"
        while True:
            rows = [_format_row(row) for row in db.execute(sql, params)]
            if rows or not wait:
                return rows
            if event is None:
                time.sleep(0.4)
            else:
                _winapi.WaitForSingleObject(event, 500)


def receive(
    chat,
    message_id,
    question,
    local_answer,
    *,
    chat_type="group",
    sender_id="",
    force_local=False,
    scope_questions=None,
):
    allowed = _allowed_groups()
    if allowed and chat not in allowed:
        return local_answer
    normalized = question.strip().rstrip("？?。！!").casefold()
    greeting = normalized in ("你好", "您好", "嗨", "哈喽", "hello", "hi", "在吗", "在么")
    if greeting:
        local_answer = "你好，我在！有什么想问的？"
    local_only = force_local or not normalized or greeting or normalized in (
        "日报", "今日日报", "最新日报", "关注方向", "当前关注方向", "追踪问题",
        "本群关注", "我的关注", "关注列表",
    ) or re.match(r"^本地[\s：:]+\S", question.strip()) is not None
    questions_json = json.dumps(scope_questions or [], ensure_ascii=False)
    with closing(connect()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO mentions("
            "message_id, chat_id, chat_type, sender_id, question, context, questions_json, "
            "local_only, done, response"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                chat or "",
                chat_type or "group",
                sender_id or "",
                question,
                local_answer,
                questions_json,
                int(local_only),
                int(local_only),
                local_answer if local_only else None,
            ),
        )
    if local_only:
        return local_answer
    try:
        signal_session()
    except OSError:
        pass  # A different logon session can still observe the durable queue.
    return None


def finish(message_id, text, send_fn=None):
    from feishu_bot import cli_binary

    with closing(connect()) as db:
        row = db.execute("SELECT * FROM mentions WHERE message_id=?", (message_id,)).fetchone()
    if not row:
        raise ValueError("未知收件记录")
    if row["done"]:
        return
    if not row["local_only"]:
        if not text.strip():
            raise ValueError("分析回复不能为空")
        if send_fn is not None:
            send_fn(message_id, text)
        else:
            key = "pt-" + hashlib.sha256(message_id.encode()).hexdigest()[:40]
            result = subprocess.run(
                [cli_binary(), "im", "+messages-reply", "--as", "bot", "--message-id",
                 message_id, "--idempotency-key", key, "--markdown", "-"],
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                check=False,
                timeout=60,
            )
            if result.returncode != 0:
                err = result.stderr.decode("utf-8", errors="replace").strip()
                raise subprocess.CalledProcessError(result.returncode, result.args, stderr=err)
    with closing(connect()) as db, db:
        db.execute("UPDATE mentions SET done=1,response=? WHERE message_id=?", (text, message_id))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("pending", "wait"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--chat-id", help="仅查看指定群/会话的待回复消息")
        cmd.add_argument("--sender-id", help="仅查看指定提问人的待回复消息")
    commands.add_parser("finish").add_argument("message_id")
    args = parser.parse_args()
    if args.command in ("pending", "wait"):
        print(json.dumps(
            pending(wait=args.command == "wait", chat_id=args.chat_id, sender_id=args.sender_id),
            ensure_ascii=False,
        ))
    else:
        finish(args.message_id, sys.stdin.buffer.read().decode("utf-8-sig").strip())
