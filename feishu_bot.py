"""Reply to group mentions and private messages using scoped PaperTrace reports and questions."""
import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import feishu_ai
from feishu_inbox import finish, receive
from radar import ROOT, tracking_questions


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ADD_QUESTION_RE = re.compile(r"^(?:请(?:帮我)?|帮我)?(?:添加关注问题|新增关注问题|添加关注|新增关注|关注问题|订阅关注)\s*[:：]?\s*(.*)$", re.S)
_REMOVE_QUESTION_RE = re.compile(r"^(?:删除关注|取消关注|移除关注)\s*[:：]?\s*(\d+)\s*$")
_LOCAL_PREFIX_RE = re.compile(r"^本地[\s：:]+(.*)$", re.S)

_CN_STOP_WORDS = (
    "有哪些", "有什么", "有没有", "是不是", "能不能", "怎么看", "怎么样", "是什么", "为什么",
    "今天", "今日", "昨天", "最近", "近期", "最新", "现在", "目前", "刚才", "刚刚", "已经",
    "一下", "看看", "帮我", "请问", "关于", "方面", "相关", "可以", "能否", "怎么", "如何",
    "什么", "哪里", "在哪", "哪些", "这里", "那里", "这个", "那个", "还是", "是否", "运行",
    "我们", "你们", "他们", "自己", "你的", "我的",
    "日报", "推荐", "发现", "进展", "摘要", "研究", "论文", "项目",
    "你", "我", "他", "它", "的", "了", "吗", "呢", "啊", "呀", "吧",
    "在", "和", "与", "或", "里", "中", "上", "下", "对", "把", "被", "给", "查", "找", "问",
)
_CN_STOP_RE = re.compile("|".join(re.escape(w) for w in _CN_STOP_WORDS))


def _validate_scope_id(value):
    if not value or not _SAFE_ID_RE.match(value):
        raise ValueError(f"非法会话或用户标识: {value!r}")
    return value


def _scope_kind_and_id(chat_id="", chat_type="group", sender_id=""):
    if chat_type == "p2p":
        target = sender_id or chat_id
        return ("users", _validate_scope_id(target)) if target else (None, None)
    return ("chats", _validate_scope_id(chat_id)) if chat_id else (None, None)


def scope_questions_dir(chat_id="", chat_type="group", sender_id=""):
    kind, target = _scope_kind_and_id(chat_id, chat_type, sender_id)
    if not kind:
        return None
    return ROOT / "questions" / kind / target


def scoped_questions(chat_id="", chat_type="group", sender_id=""):
    scope_dir = scope_questions_dir(chat_id, chat_type, sender_id)
    custom = tracking_questions(scope_dir) if scope_dir and scope_dir.is_dir() else []
    shared = tracking_questions(ROOT / "questions")
    return custom, shared


def _scope_label(chat_type):
    return "个人关注" if chat_type == "p2p" else "本群关注"


def format_questions(chat_id="", chat_type="group", sender_id=""):
    custom, shared = scoped_questions(chat_id, chat_type, sender_id)
    if not chat_id and not sender_id:
        return "PaperTrace 当前关注\n\n" + "\n".join(
            f"{i}. {item['question']}" for i, item in enumerate(shared, 1)
        )
    label = _scope_label(chat_type)
    lines = [f"PaperTrace · {label}"]
    if custom:
        lines.append("")
        for i, item in enumerate(custom, 1):
            suffix = f"（证据：{item['evidence']}）" if item.get("evidence") else ""
            lines.append(f"{i}. {item['question']}{suffix}")
        lines.append("\n可发「添加关注 <问题>」新增，或「删除关注 <编号>」移除。")
    else:
        lines.append("\n（暂未单独添加，发「添加关注 <问题>」或「添加关注 <问题> | <证据条件>」即可定制）")
    if shared:
        lines.append("\n公共默认关注：")
        for item in shared:
            lines.append(f"- {item['question']}")
    return "\n".join(lines)


def split_question(text):
    if "\n" in text:
        title, _, evidence = text.partition("\n")
    elif "|" in text or "｜" in text:
        title, evidence = re.split(r"[|｜]", text, maxsplit=1)
    else:
        title, evidence = text, ""
    return title.strip(), evidence.strip()



def question_stem(text):
    return re.sub(r"[^\w-]+", "-", text, flags=re.UNICODE).strip("-_")[:24].rstrip("-") or "关注问题"


def store_question(directory, stem, content):
    # Publish complete files without replacing another question with the same short title.
    temporary = directory / f".{uuid4().hex}.tmp"
    try:
        temporary.write_text(content, encoding="utf-8")
        number = 1
        while True:
            suffix = "" if number == 1 else f"-{number}"
            path = directory / f"{stem}{suffix}.md"
            try:
                os.link(temporary, path)
                return path
            except FileExistsError:
                if path.read_text(encoding="utf-8") == content:
                    return path
                number += 1
    finally:
        temporary.unlink(missing_ok=True)


def add_scoped_question(raw_body, *, chat_id="", chat_type="group", sender_id=""):
    scope_dir = scope_questions_dir(chat_id, chat_type, sender_id)
    if not scope_dir:
        return "无法识别当前会话或用户，请先在群聊或私聊中使用。"
    text = raw_body.strip()
    if not text:
        return "请提供要关注的问题，例如：「添加关注 长上下文推理如何降低显存？ | 看峰值显存和吞吐」。"
    title, evidence = split_question(text)
    if not title:
        return "问题标题不能为空。"
    existing = tracking_questions(scope_dir) if scope_dir.is_dir() else []
    if any(item["question"].strip().casefold() == title.casefold() for item in existing):
        return f"「{title}」已经在{_scope_label(chat_type)}列表中。"
    scope_dir.mkdir(parents=True, exist_ok=True)
    content = title + ("\n\n" + evidence if evidence else "") + "\n"
    path = store_question(scope_dir, question_stem(title), content)
    index = sorted(scope_dir.glob("*.md")).index(path) + 1
    return f"已添加到{_scope_label(chat_type)}（第 {index} 条）：\n{title}"


def remove_scoped_question(index, *, chat_id="", chat_type="group", sender_id=""):
    scope_dir = scope_questions_dir(chat_id, chat_type, sender_id)
    if not scope_dir or not scope_dir.is_dir():
        return f"{_scope_label(chat_type)}目前为空，没有可删除的问题。"
    existing = tracking_questions(scope_dir)
    if index < 1 or index > len(existing):
        return f"编号 {index} 超出范围，当前{_scope_label(chat_type)}共有 {len(existing)} 条。"
    target = existing[index - 1]
    (scope_dir / target["file"]).unlink(missing_ok=True)
    return f"已从{_scope_label(chat_type)}移除第 {index} 条：\n{target['question']}"


def format_sources():
    sources = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))["sources"]
    groups = {}
    for name, spec in sources.items():
        url = spec if isinstance(spec, str) else spec["url"]
        if name.startswith("arXiv"):
            group = "arXiv 学科订阅"
        elif isinstance(spec, dict) and spec.get("format") == "github_repos":
            group = "GitHub 主题搜索"
        elif url.startswith("https://github.com/"):
            group = "开源项目发布与主分支提交"
        elif "blog" in name.lower():
            group = "技术博客"
        else:
            group = "论文目录与其他来源"
        groups.setdefault(group, []).append(f"- [{name}]({url})")
    sections = [f"**PaperTrace 日报完整来源清单（{len(sources)} 个入口）**"]
    for group, links in groups.items():
        sections.append(f"**{group}（{len(links)}）**\n" + "\n".join(links))
    return "\n\n".join(sections)


def handle_question_command(question, *, chat_id="", chat_type="group", sender_id=""):
    stripped = question.strip()
    if stripped.casefold() == "help":
        return True, (
            "**PaperTrace 使用帮助**\n\n"
            "- `最新日报` 查看最近一期早报，也可以发关键词，例如 `算子优化`。\n"
            "- `完整来源清单` 查看日报所有采集入口和链接。\n"
            "- `当前关注方向` 查看关注问题及编号。\n"
            "- `添加关注 <问题> | <证据条件>` 保存问题，核查来源覆盖，并尝试补充可采集的入口。\n"
            "- `删除关注 <编号>` 移除对应问题。\n\n"
            "群聊里请先 @机器人，私聊可直接发送。"
        )
    add_match = _ADD_QUESTION_RE.match(stripped)
    if add_match:
        return True, add_scoped_question(
            add_match.group(1), chat_id=chat_id, chat_type=chat_type, sender_id=sender_id
        )
    remove_match = _REMOVE_QUESTION_RE.match(stripped)
    if remove_match:
        return True, remove_scoped_question(
            int(remove_match.group(1)), chat_id=chat_id, chat_type=chat_type, sender_id=sender_id
        )
    query = stripped.rstrip("？?。！!").casefold()
    if re.fullmatch(
        r"(?:请|麻烦)?(?:帮我|给我)?(?:查看|看看|列出|发一下|发一份|发给我)?"
        r"(?:完整的?)?(?:日报的?)?(?:来源清单|来源列表|数据源列表|信息源列表|来源|数据源|信息源)"
        r"(?:有哪些|是什么)?(?:吧|吗)?|(?:日报)?(?:有哪些|都看哪些)来源", query
    ):
        return True, format_sources()
    if query in ("方向", "当前关注", "群关注") or any(
        term in query for term in ("关注方向", "关注什么", "追踪问题", "关注列表", "我的关注", "本群关注")
    ):
        return True, format_questions(chat_id=chat_id, chat_type=chat_type, sender_id=sender_id)
    return False, ""


def latest_report(chat_id="", chat_type="group", sender_id=""):
    kind, target = _scope_kind_and_id(chat_id, chat_type, sender_id)
    if kind:
        scoped_dir = ROOT / "reports" / kind / target
        if scoped_dir.is_dir():
            scoped_reports = sorted(scoped_dir.glob("????-??-??.md"))
            if scoped_reports:
                return scoped_reports[-1]
    reports = sorted((ROOT / "reports").glob("????-??-??.md"))
    return reports[-1] if reports else None


def _chinese_terms(query):
    cleaned = _CN_STOP_RE.sub(" ", query)
    terms = set()
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", cleaned):
        terms.add(chunk)
        if len(chunk) >= 4:
            for i in range(len(chunk) - 1):
                terms.add(chunk[i:i + 2])
    return terms


def _truncate_markdown(text, limit=10000):
    if len(text) <= limit:
        return text
    suffix = "\n\n…（内容已截断）"
    cut = limit - len(suffix)
    newline = text.rfind("\n", 0, cut)
    if newline > cut // 2:
        cut = newline
    return text[:cut].rstrip() + suffix


def answer_local(question, *, chat_id="", chat_type="group", sender_id=""):
    """Return (hit, reply, report_body) for local commands and scoped report lookup."""
    stripped = question.strip()
    forced_local = False
    prefix_match = _LOCAL_PREFIX_RE.match(stripped)
    if prefix_match:
        forced_local = True
        stripped = prefix_match.group(1).strip()

    handled, reply = handle_question_command(
        stripped, chat_id=chat_id, chat_type=chat_type, sender_id=sender_id
    )
    if handled:
        return True, reply, ""

    query = stripped.casefold()
    report = latest_report(chat_id=chat_id, chat_type=chat_type, sender_id=sender_id)
    if not report:
        msg = "还没有生成日报。你可以问我「当前关注方向」或发「添加关注 <问题>」。"
        explicit_report = not query or any(word in query for word in ("日报", "推荐", "发现", "进展", "摘要", "值得看"))
        return forced_local or explicit_report, msg, ""

    body = re.sub(r"\[([^\]]+)\]\((?!https?://)[^)]+\)", r"\1", report.read_text(encoding="utf-8"))
    groups = [
        (("算子", "gpu", "npu", "加速", "推理"), ("gemm", "乘法", "kv cache", "npu", "算子")),
        (("cann", "ascend", "昇腾"), ("ascend", "昇腾", "cann", "npu")),
        (("agent", "智能体", "评测", "人工"), ("agent", "智能体", "人工")),
    ]
    terms = set(re.findall(r"[a-z][a-z0-9.-]{2,}", query))
    terms.update(_chinese_terms(query))
    for keys, aliases in groups:
        if any(key in query for key in keys):
            terms.update(aliases)
    if terms:
        ranked = []
        for line in body.splitlines():
            if "https://" in line:
                prose = re.sub(r"https?://[^)\s]+", "", line).casefold()
                score = sum(term in prose for term in terms)
                if score:
                    ranked.append((score, line))
        if ranked:
            ranked.sort(key=lambda item: -item[0])
            return True, f"PaperTrace · {report.stem}\n\n" + "\n\n".join(line for _, line in ranked[:3]), body

    if not query or any(word in query for word in ("日报", "推荐", "发现", "进展", "摘要", "值得看")):
        return True, _truncate_markdown(body, 10000), body

    fallback = "我可以查询最新研究日报或定制关注方向。试试「今天有哪些算子优化」「最新日报」「当前关注方向」或「添加关注 <问题>」。"
    return forced_local, fallback, body


def answer(question, *, chat_id="", chat_type="group", sender_id=""):
    return answer_local(question, chat_id=chat_id, chat_type=chat_type, sender_id=sender_id)[1]


def cli_binary():
    exe = shutil.which("lark-cli.exe" if os.name == "nt" else "lark-cli")
    if not exe and os.name == "nt":
        wrapper = shutil.which("lark-cli.cmd")
        if wrapper:
            exe = Path(wrapper).parent / "node_modules/@larksuite/cli/bin/lark-cli.exe"
    if not exe or not Path(exe).is_file():
        raise RuntimeError("找不到 lark-cli 可执行文件")
    return str(exe)


def _normalize_chat_ids(chats):
    if not chats:
        return None
    if isinstance(chats, str):
        chats = [chats]
    normalized = {part.strip() for item in chats for part in item.split(",") if part.strip()}
    return normalized or None


def incoming_message(event, allowed_chats, bot, allow_dm=True):
    chat_id = event.get("chat_id") or ""
    chat_type = event.get("chat_type") or ""
    message_id = event.get("message_id") or ""
    if not chat_id or not message_id or event.get("sender_type") != "user":
        return None
    content = event.get("content", "")
    if chat_type == "p2p":
        if not allow_dm:
            return None
        question = content.strip()
    elif chat_type == "group":
        allowed = _normalize_chat_ids(allowed_chats)
        if allowed and chat_id not in allowed:
            return None
        mentioned = False
        for mention in event.get("mentions") or []:
            if mention.get("id") == bot:
                mentioned = True
                for token in (mention.get("key"), "@" + (mention.get("name") or "")):
                    if token and token != "@":
                        content = content.replace(token, "")
        if not mentioned:
            return None
        question = content.strip()
    else:
        return None
    return {
        "chat_id": chat_id,
        "chat_type": chat_type,
        "sender_id": event.get("sender_id") or "",
        "message_id": message_id,
        "question": question,
    }


def group_question(event, chat, bot):
    parsed = incoming_message(event, [chat] if chat else None, bot, allow_dm=False)
    return parsed["question"] if parsed is not None else None


def _run_ai_reply(message_id, question, chat_type, effective_questions, report_body, finish_fn=None):
    try:
        feishu_ai.reply_if_configured(
            message_id,
            question,
            chat_type=chat_type,
            tracking_questions=effective_questions,
            report_excerpt=report_body,
            finish_fn=finish_fn,
        )
    except Exception:
        logging.exception("AI auto-reply failed for %s (left pending in inbox)", message_id)


def dispatch_message(
    chat_id,
    chat_type,
    sender_id,
    message_id,
    question,
    *,
    ai_executor=None,
    enable_ai=True,
    finish_fn=None,
    dedicated_session=False,
):
    if dedicated_session and question.strip().casefold() not in ("", "日报", "最新日报", "今日日报", "help") and not _LOCAL_PREFIX_RE.match(question.strip()):
        local_hit, local_reply = handle_question_command(question, chat_id=chat_id, chat_type=chat_type, sender_id=sender_id)
        report_body = ""
    else:
        local_hit, local_reply, report_body = answer_local(
            question, chat_id=chat_id, chat_type=chat_type, sender_id=sender_id
        )
    custom, shared = scoped_questions(chat_id=chat_id, chat_type=chat_type, sender_id=sender_id)
    effective_questions = [
        {"question": item["question"], "evidence": item.get("evidence", ""), "scope": "custom"}
        for item in custom
    ] + [
        {"question": item["question"], "evidence": item.get("evidence", ""), "scope": "shared"}
        for item in shared
    ]
    source_review = (dedicated_session and chat_type == "group" and local_hit
                     and chat_id == os.environ.get("PAPERTRACE_SOURCE_DISCOVERY_CHAT_ID")
                     and _ADD_QUESTION_RE.match(question.strip())
                     and (local_reply.startswith("已添加到") or "已经在本群关注列表中" in local_reply))
    response = receive(
        chat_id,
        message_id,
        question,
        local_reply,
        chat_type=chat_type,
        sender_id=sender_id,
        force_local=local_hit and not source_review,
        scope_questions=effective_questions,
    )
    if source_review:
        return local_reply + "\n正在核查现有来源，稍后回复覆盖情况和补源结果。"
    if response is not None:
        return response
    if enable_ai and feishu_ai.is_configured():
        if ai_executor is not None:
            ai_executor.submit(
                _run_ai_reply,
                message_id,
                question,
                chat_type,
                effective_questions,
                report_body,
                finish_fn,
            )
        else:
            _run_ai_reply(
                message_id,
                question,
                chat_type,
                effective_questions,
                report_body,
                finish_fn,
            )
    elif enable_ai:
        logging.info(
            "Queued %s for inbox; set PAPERTRACE_LLM_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY "
            "or PAPERTRACE_AI_CMD for automatic AI replies",
            message_id,
        )
    return None


def listen_cli(chats=None, allow_dm=True, enable_ai=True, session=None):
    allowed = _normalize_chat_ids(chats)
    cli = cli_binary()
    info = subprocess.check_output([cli, "api", "GET", "/open-apis/bot/v3/info", "--as", "bot"])
    bot = json.loads(info)["data"]["open_id"]
    with ThreadPoolExecutor(max_workers=2) as ai_executor:
        while True:
            with subprocess.Popen([cli, "event", "consume", "im.message.receive_v1", "--as", "bot"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as stream:
                try:
                    for raw in stream.stdout:
                        try:
                            event = json.loads(raw)
                            if session is not None:
                                session.observe(event)
                            msg = incoming_message(event, allowed, bot, allow_dm=allow_dm)
                            if msg is None:
                                continue
                            message_id = msg["message_id"]
                            response = dispatch_message(
                                msg["chat_id"],
                                msg["chat_type"],
                                msg["sender_id"],
                                message_id,
                                msg["question"],
                                dedicated_session=session is not None,
                                ai_executor=ai_executor,
                                enable_ai=enable_ai,
                            )
                            if not response:
                                logging.info(
                                    "Queued %s (%s chat=%s sender=%s) for AI/inbox processing",
                                    message_id, msg["chat_type"], msg["chat_id"], msg["sender_id"],
                                )
                                continue
                            command = [cli, "im", "+messages-reply", "--as", "bot", "--message-id",
                                       message_id, "--idempotency-key", message_id, "--markdown", "-"]
                            replied = False
                            last_err = ""
                            for attempt in range(3):
                                result = subprocess.run(
                                    command,
                                    input=response.encode("utf-8"),
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE,
                                    check=False,
                                    timeout=45,
                                )
                                if result.returncode == 0:
                                    logging.info("Replied to %s", message_id)
                                    replied = True
                                    break
                                last_err = result.stderr.decode("utf-8", errors="replace").strip()
                                logging.warning(
                                    "Reply attempt %d/3 failed for %s (code=%s): %s",
                                    attempt + 1, message_id, result.returncode, last_err,
                                )
                                if attempt < 2:
                                    time.sleep(2 ** attempt)
                            if not replied:
                                logging.error("Failed to reply to %s after 3 attempts: %s", message_id, last_err)
                        except (ValueError, OSError, subprocess.SubprocessError):
                            logging.exception("Could not process message")
                finally:
                    stream.stdin.close()
            logging.warning("Event stream exited (%s), reconnecting", stream.returncode)
            time.sleep(5)


async def listen_sdk(chats=None, allow_dm=True, enable_ai=True):
    from lark_channel import FeishuChannel

    allowed = _normalize_chat_ids(chats)
    channel = FeishuChannel(app_id=os.environ["LARK_APP_ID"], app_secret=os.environ["LARK_APP_SECRET"])
    if allowed:
        channel.update_policy(group_policy="allowlist", group_allowlist=sorted(allowed), require_mention=True)
    else:
        channel.update_policy(group_policy="open", require_mention=True)

    async def on_message(msg):
        if msg.sender.sender_type != "user":
            return
        chat_type = getattr(msg, "chat_type", "group")
        if chat_type == "p2p" and not allow_dm:
            return
        if chat_type == "group" and allowed and msg.chat_id not in allowed:
            return
        sender_id = getattr(msg.sender, "open_id", "") or getattr(msg.sender, "id", "")
        response = dispatch_message(
            msg.chat_id,
            chat_type,
            sender_id,
            msg.message_id,
            msg.content_text,
            enable_ai=False,
        )
        if response:
            await channel.send(msg.chat_id, {"markdown": response}, {"reply_to": msg.message_id})
            return
        if enable_ai and feishu_ai.is_configured():
            custom, shared = scoped_questions(chat_id=msg.chat_id, chat_type=chat_type, sender_id=sender_id)
            effective_questions = [
                {"question": item["question"], "evidence": item.get("evidence", ""), "scope": "custom"}
                for item in custom
            ] + [
                {"question": item["question"], "evidence": item.get("evidence", ""), "scope": "shared"}
                for item in shared
            ]
            _, _, report_body = answer_local(
                msg.content_text, chat_id=msg.chat_id, chat_type=chat_type, sender_id=sender_id
            )
            try:
                ai_text = await asyncio.to_thread(
                    feishu_ai.generate_reply,
                    msg.content_text,
                    chat_type=chat_type,
                    tracking_questions=effective_questions,
                    report_excerpt=report_body,
                )
                if ai_text:
                    await channel.send(msg.chat_id, {"markdown": ai_text}, {"reply_to": msg.message_id})
                    finish(msg.message_id, ai_text, send_fn=lambda _mid, _txt: None)
            except Exception:
                logging.exception("AI auto-reply failed for %s (left pending in inbox)", msg.message_id)

    channel.on("message", on_message)
    await channel.connect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chat-id",
        action="append",
        help="限定监听的群 open_chat_id（可重复或逗号分隔；省略则响应机器人所在的全部群）",
    )
    parser.add_argument("--no-dm", action="store_true", help="关闭与机器人的私聊（p2p）响应")
    parser.add_argument("--no-ai", action="store_true", help="关闭未命中时的自动 AI 回复，仅入队等待人工/会话处理")
    parser.add_argument("--transport", choices=("cli", "sdk"), default="cli")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.transport == "sdk":
        asyncio.run(listen_sdk(args.chat_id, allow_dm=not args.no_dm, enable_ai=not args.no_ai))
    else:
        listen_cli(args.chat_id, allow_dm=not args.no_dm, enable_ai=not args.no_ai)
