# PaperTrace · 研究与开源项目追踪 CLI

Codex、WorkBuddy 或其他 AI 请先阅读 [AGENTS.md](AGENTS.md)，其中包含可执行的审阅流程和报告口径。

需要 Python 3.9 或更高版本，使用标准库。在本目录执行：

    python3 radar.py plan
    python3 radar.py scan
    python3 radar.py audit runs/20261123T071202Z-a05f8067.json --all

plan 离线展示源和命中词。scan 读取配置中的 Atom、RSS、论文目录和 API 当前返回的批次，按原文链接合并跨分类条目，保存来源提供的摘要或说明、命中词、来源状态、更新时间和查询快照。任何源失败返回退出码 1，其余源结果仍保存。audit 可离线回看，默认显示命中项，加 --all 包括未命中项。

编辑 sources.json 调整范围，或用 python3 radar.py --config 自定义配置.json plan 预览替代配置。默认含 12 个 arXiv 分类、ACL Anthology、MLSys 2026 目录、OpenReview ICLR 2026、Hugging Face Daily Papers、技术博客、GitHub 项目版本与主分支提交，以及按 topic 发现其他项目的 GitHub Search API。会议年份与 API 条数上限见配置。MLSys 目录按标题匹配；部分订阅包含历史批次。用 audit 运行记录.json --sources 单独查看源清单、实际返回量或失败原因。机构归属、关键发现与证据强度需读原文核实。当前批次可能包含修订；漏跑的历史日期需另外回补。可将 runs 下的 JSON 交给其他 AI 工具审阅。

## AI 审阅

早报的自动入口是 daily_brief.py。固定源扫描后，discovery.py 对当前群的每个关注问题分别检索当日及前两天的公开进展。国内技术新闻可提供线索，重要结论须追溯项目文档或论文。算子智能体和国产推理重点候选可直接进入复核。检索与初筛结果按原文链接合并，再由编辑按事件复核。每次检索的成功、失败和候选见 runs/daily/日期/discovery.json 及本地底稿。固定扫描未生成新文件或无可用材料时停止。

每小时运行 model_alerts.py。模型发布和技术突破分别联网核查，技术方向包括 Agent、算子及推理。sources.json 中启用 hourly 的入口同时参与两种频率的扫描。新增技术监控首轮只建基线。每轮快讯审计位于 runs/model-alerts/日期/时间，review.json 为模型核查，tech-review.json 为技术核查，失败有对应的 error 文件。技术快讯只允许已核实的项目原文、论文或授权的官方站点，媒体单条报道不能触发发送。

扫描完成后，将本次审计文件交给 Codex、WorkBuddy 或其他 AI，按批读取带原文链接和来源状态的 JSON。例如：

    python3 radar.py review runs/20261123T080819Z-58e38d9d.json --group matched --limit 10

按返回的 next_offset 续读。用 --group unmatched 补查关键词未命中的材料，默认 all 包含两组。日常可以加 --previous 上次运行.json 排除重复材料；首次发现的历史条目也会出现在差集中。请使用同一对扫描文件和同一组参数翻页。CLI 离线整理证据，调用方 AI 完成推理。日报逐条引用原文，注明审阅数量、未读范围与访问失败的来源。

## 团队追踪问题

「前沿技术追踪」的定时早报及飞书群内问答使用同一份群专属问题。部署时通过环境变量 `PAPERTRACE_CHAT_ID` 或本地文件 `runs/daily-chat-id` 指定目标群。群问题直接保存在 `questions/chats/<chat_id>/`。首次部署可从 `questions/groups/frontier-tech/` 复制初始模板。查看或新增该群问题：

    chat_id=${PAPERTRACE_CHAT_ID:-$(cat runs/daily-chat-id)}
    python3 radar.py --questions-dir "questions/chats/$chat_id" questions list

    python3 radar.py --questions-dir "questions/chats/$chat_id" questions add "长上下文推理的显存占用能降多少？" --evidence "相同硬件和任务质量下的峰值显存、吞吐与延迟"

每个问题在 `questions/` 中独立保存为 Markdown，首行为问题，其余为要找的证据。可编辑、移除或随项目共享。同时支持按群和个人分层隔离：

- 公共默认问题：`questions/*.md`
- 群专属问题：`questions/chats/<chat_id>/*.md`
- 个人专属问题：`questions/users/<open_id>/*.md`

`plan` 展示当前问题；`review` 每次读取 `--questions-dir` 对应目录的问题，因此同一份 `runs/*.json` 扫描记录可直接用 `python3 radar.py --questions-dir questions/chats/<chat_id> review ...` 按不同群或个人的问题重读。问题用于 AI 审阅，全部采集来源与候选仍可检查。

## 飞书群内与私聊查询

在已发布的飞书应用中启用长连接、接收消息事件 `im.message.receive_v1`、接收群聊 `@` 消息 / 单聊消息及机器人发送消息权限。在已配置 `lark-cli`（`@larksuite/cli`）的机器上运行：

    python3 feishu_bot.py                                       # 响应机器人所在的所有群及私聊
    python3 feishu_bot.py --chat-id oc_a --chat-id oc_b         # 仅限定指定群（支持重复或逗号分隔；可加 --no-dm 关闭私聊）

保持进程运行。在群内 `@机器人` 或直接私聊机器人（私聊无需 `@`），支持以下本地即时指令：

- 查看指令：`help`
- 查询关注：`当前关注方向`、`本群关注`、`我的关注`、`追踪问题`
- 自助管理：`添加关注 <问题>`、`添加关注 <问题> | <证据条件>`、`删除关注 <编号>`（群内维护本群问题，私聊维护个人问题，不会误删公共默认问题）
- 检索日报：`最新日报`、空 `@机器人`、或中英文关键词（如 `算子优化`、`昇腾`、`Agent 评测`）；命中日报条目时**立即本地回复**。优先读取 `reports/chats/<chat_id>/YYYY-MM-DD.md`（私聊为 `reports/users/<open_id>/YYYY-MM-DD.md`），不存在时回退到公共日报 `reports/YYYY-MM-DD.md`

对于未命中本地指令与日报关键词的自由提问，`feishu_inbox.py` 会先静默写入 `runs/feishu-inbox.sqlite3`（不发中间回执，并记录 `chat_id`、`chat_type`、`sender_id` 与该群/个人的 `tracking_questions`），然后按配置自动分流：

- **已配置 AI 后端（默认开启，可加 `--no-ai` 关闭）**：[feishu_ai.py](feishu_ai.py) 在后台线程结合该群/个人的 `tracking_questions` 和最新日报摘要调用大模型生成中文回复，并通过 `feishu_inbox.py finish` 自动发回原消息（纯标准库，支持任意 OpenAI 兼容接口或自定义 CLI）：
  - HTTP 接口：`PAPERTRACE_LLM_API_KEY`（或 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY`），可选 `PAPERTRACE_LLM_BASE_URL`（或 `OPENAI_BASE_URL`）与 `PAPERTRACE_LLM_MODEL`（或 `OPENAI_MODEL`）
  - 自定义 CLI 钩子：`PAPERTRACE_AI_CMD`（从 stdin 读取 JSON 上下文，stdout 输出 Markdown 回复）
- **未配置 AI 后端或调用失败时**：消息保留在 `runs/feishu-inbox.sqlite3`（`done=0`），可由 AI 会话手动拉取并补发：

    python3 feishu_inbox.py pending [--chat-id <id>] [--sender-id <id>]
    python3 feishu_inbox.py wait [--chat-id <id>] [--sender-id <id>]
    python3 feishu_inbox.py finish <message_id> < reply.md

如需限定仅对特定群开启深度队列，可设置环境变量 `PAPERTRACE_INBOX_CHAT_ID`（多个群用逗号分隔）。

也可以使用官方 Python SDK 直连监听。在独立 Python 环境安装 `lark-channel-sdk==1.4.0`，为进程设置 `LARK_APP_ID` 和 `LARK_APP_SECRET`，使用同一命令并追加 `--transport sdk`。每个机器人同时运行一个监听实例。

## 测试

离线单元测试（仅使用 Python 标准库）：

    python3 -m unittest discover -s tests -v
