<p align="center">
  <img src="docs/hero.svg" alt="AutoReply — 让微信替你记住语气，也记住分寸" width="100%">
</p>

<p align="center">
  <strong>不是机器人腔。是你的语气，在正确的时候出现。</strong>
</p>

<p align="center">
  <code>Release 0.0.1</code>&nbsp;&nbsp;
  <code>macOS</code>&nbsp;&nbsp;
  <code>Local-first</code>&nbsp;&nbsp;
  <code>Voice ready</code>&nbsp;&nbsp;
  <code>Guarded sending</code>&nbsp;&nbsp;
  <a href="LICENSE"><code>Apache-2.0</code></a>
</p>

<p align="center">
  <a href="docs/index.html">沉浸式产品页</a> ·
  <a href="#三分钟启动">三分钟启动</a> ·
  <a href="#local-web-console">本地控制台</a> ·
  <a href="CHANGELOG.md">0.0.1 发布说明</a>
</p>

---

## 让每一条回复，听起来都像你

AutoReply 是一套运行在你 Mac 上的微信回复工作台。它读取新的文字与语音消息，带着真实的双向聊天上下文，为不同联系人切换不同交流方式，然后把回复交给你确认，或在严密的安全条件下自动发出。

> [!WARNING]
> **当前仅支持 macOS。** 项目依赖 AppleScript、macOS Accessibility、Vision、Speech、Notification Center 以及 PyObjC 等 Apple 平台能力。Windows、Linux 和其他操作系统尚未适配，目前无法运行完整的消息读取、语音识别、窗口控制与发送流程。

| 它懂上下文 | 它认得“谁是谁” | 它知道什么时候不该发 |
| :--- | :--- | :--- |
| 保留聊天时间线、实际回复与完整 LLM 请求，让下一次生成不失忆。 | 每个联系人都有独立别名、角色设定、语气和发送权限。 | 全局开关 + 联系人开关 + 去重 + 时效 + 长度 + 冷却 + 频率限制。 |

### 0.0.1 已经能做什么

- **后台发现新消息**：读取可用的微信原生历史；也可切换到 macOS 通知源。
- **听懂语音**：优先复用微信转写，没有转写时可调用 macOS Speech 在本机识别近期语音。
- **像你一样说话**：为家人、同事、好友分别定义关系、语气和回复边界。
- **三档自动化**：只在终端给建议、写入微信输入框等待确认，或开启受保护的自动发送。
- **本地可视化控制**：Web 控制台统一管理 watcher、联系人、运行参数、日志、历史消息与模型请求。
- **兼容你的模型**：支持实现 `POST /chat/completions` 的 OpenAI 兼容服务。

> [!IMPORTANT]
> AutoReply 0.0.1 面向 macOS 与桌面版微信。自动发送默认关闭；建议先用草稿模式验证联系人匹配、模型风格和发送路径。

## 三分钟启动

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
cp contacts.example.toml contacts.toml
.venv/bin/python scripts/web_console.py
```

然后打开 [`http://127.0.0.1:8765`](http://127.0.0.1:8765)，填入模型配置、添加联系人，先从终端草稿模式开始。

想先感受产品？直接下载并打开 [`docs/index.html`](docs/index.html)。它是一个无依赖、响应式、带交互的 0.0.1 产品落地页。

---

## Engineering guide

以下内容记录从只读 UI 探针到原生历史、语音识别和受保护发送的完整工程路径，也可用于逐层排障。

## Stage 1: inspect the WeChat UI

Requirements:

- macOS with WeChat running and logged in
- Python 3.11 or newer
- Accessibility permission for the app that launches Python

Create the environment:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Request Accessibility permission:

```bash
.venv/bin/python scripts/inspect_wechat_ui.py --request-access
```

macOS may open **System Settings > Privacy & Security > Accessibility**.
Enable the terminal application used to run the command. When running from the
Codex integrated terminal, enable Codex. When running from Terminal or iTerm,
enable that application instead. Restart the enabled application if macOS does
not apply the permission immediately.

Open a one-to-one text conversation in WeChat and run the privacy-preserving
probe first:

```bash
.venv/bin/python scripts/inspect_wechat_ui.py
```

Text is redacted by default. To verify whether WeChat exposes the chat title,
messages, and input field, display text locally:

```bash
.venv/bin/python scripts/inspect_wechat_ui.py --show-text
```

The output can contain private chat content when `--show-text` is used. Do not
post the complete output publicly. For troubleshooting, the role summary and
the `Candidates` section are usually enough.

Useful limits for a larger UI tree:

```bash
.venv/bin/python scripts/inspect_wechat_ui.py \
  --show-text \
  --max-depth 14 \
  --max-nodes 2000
```

## Stage 2: local OCR and terminal-only drafts

WeChat 4.1.11 exposes only its window frame through Accessibility on the test
machine. Stage 2 therefore captures only the visible WeChat window and runs
Apple Vision text recognition locally. Screenshots are temporary and deleted
after each scan unless `--keep-image` is explicitly used.

Allow Screen Recording for Codex, Terminal, or iTerm under **System Settings >
Privacy & Security > Screen & System Audio Recording**. Keep the WeChat main
window visible on the current desktop and select a one-to-one conversation.

Inspect the OCR result without showing message text:

```bash
.venv/bin/python scripts/inspect_wechat_ocr.py --activate
```

Show recognized text locally for calibration:

```bash
.venv/bin/python scripts/inspect_wechat_ocr.py --activate --show-text
```

To generate a draft, create `.env` from `.env.example` and fill in an
OpenAI-compatible base URL, model name, and API key when the provider requires
one. The command prints a draft but never types or sends it:

```bash
.venv/bin/python scripts/draft_reply.py \
  --once \
  --activate \
  --expected-chat "contact name"
```

After one-shot OCR is calibrated, watch the current fixed conversation:

```bash
.venv/bin/python scripts/draft_reply.py \
  --watch \
  --activate \
  --expected-chat "contact name"
```

The watcher captures a baseline first and waits for a new incoming text
message. It ignores voice-duration labels and does not send the generated
draft.

### Per-contact system prompts

Private role and tone settings live in `contacts.toml`, which is ignored by
Git. Each contact can have its own prompt and aliases; emoji and punctuation in
the OCR title are ignored during matching. Unmatched contacts use `[default]`.

```toml
[contacts."联系人名称"]
aliases = ["其他备注名"]
system_prompt = """
对方角色：好友。
你们的关系：彼此熟悉，日常会开轻松的玩笑。
讲话语气：自然、亲近，不使用客服腔。
回复规则：通常一到两句话，不擅自答应具体安排。
"""
```

`draft_reply.py` prints the selected profile name as `prompt profile` but does
not print the private system prompt itself.

### Visible conversation context

The draft request preserves the visible text conversation as alternating model
roles: incoming bubbles become `user` messages and outgoing bubbles become
`assistant` messages. System notices, images, and voice-duration labels are
excluded. By default, the newest 12 text items and at most 1600 characters are
sent to the configured model:

```dotenv
CONTEXT_MAX_MESSAGES=12
CONTEXT_MAX_CHARS=1600
```

If the newest visible text was sent by the local user, no draft is generated
for an older incoming message. Stage 2 context is limited to text visible in
the WeChat window; persistent history gathered while the watcher runs will be
added in a later stage.

## Stage 3: unread watcher, whitelist, and optional sending

Configured contacts are the whitelist. A named contact defaults to
`reply_enabled=true`, while automatic sending always defaults to false:

```toml
[contacts."测试联系人"]
aliases = ["OCR 备注名"]
reply_enabled = true
auto_send = false
system_prompt = """
对方角色：好友。
讲话语气：自然、简短。
回复规则：不擅自答应具体安排。
"""
```

Read-only unread scan (does not click or mark chats read):

```bash
.venv/bin/python scripts/watch_unread.py --activate --show-text
```

Continuous terminal mode clicks a whitelisted unread row, verifies the opened
chat title, generates one deduplicated draft, and prints it without typing:

```bash
.venv/bin/python scripts/watch_unread.py \
  --watch \
  --action terminal \
  --show-text
```

Draft mode additionally types into an empty WeChat input area, then verifies
the typed text. It does not press Enter:

```bash
.venv/bin/python scripts/watch_unread.py \
  --watch \
  --action draft \
  --show-text
```

Sending requires three independent choices: `--action send`,
`AUTO_SEND_ENABLED=true` in `.env`, and `auto_send=true` on that contact. The
send key can be `enter` or `cmd-enter`:

```dotenv
AUTO_SEND_ENABLED=true
SEND_KEY=enter
```

```bash
.venv/bin/python scripts/watch_unread.py \
  --watch \
  --action send \
  --show-text
```

The watcher also tracks new text in the currently open whitelisted chat, where
WeChat may not display an unread badge. Its first scan is only a baseline, so
old messages are not processed at startup. Before typing, the watcher activates
WeChat and rechecks the title, event fingerprint, newest-message direction, and
empty input area. A change aborts the action.
After detecting new incoming text, watch mode waits 2 seconds by default and
rescans before generating a reply, so split messages can settle into one
context. Use `--debounce SECONDS` to adjust that delay.

Normal polling captures the WeChat window in the background and does not bring
it forward. When a whitelisted unread row must be clicked, or a draft must be
typed, WeChat is foregrounded briefly and the previously focused application is
restored before model/network work continues. Keep WeChat unminimized on the
same macOS desktop Space; background window capture may fail across Spaces.

For a strict no-focus-change mode, leave WeChat on one whitelisted chat and run:

```bash
.venv/bin/python scripts/watch_unread.py \
  --watch \
  --background-only \
  --action terminal \
  --show-text
```

This mode never activates, clicks, types, or sends. It drafts new text only for
the chat already selected in WeChat; other unread chats are reported but not
opened.

## Background message sources

The non-OCR watcher reads from the configured source in `.env`.
`WATCH_MESSAGE_SOURCE=wechat-history` is the default and polls the readable
native WeChat history, so manually sent outgoing messages and incoming messages
share the same timeline. Set `WATCH_MESSAGE_SOURCE=notification` to keep using
macOS Notification Center rows as the trigger source.

The native history source also supports voice messages. It reuses a transcript
already stored by WeChat when available; otherwise it reads SILK audio from
`message/media_*.db`, decodes it locally, and asks macOS Speech to recognize
recent messages. The first recognition may prompt for Speech Recognition
permission for Codex, Terminal, or iTerm—whichever launches Python. Pending or
failed voice transcription never triggers a blind reply.

When using the Notification Center source, run from a terminal application with
Full Disk Access. First export schema metadata only:

```bash
.venv/bin/python scripts/inspect_notification_db.py
```

The probe writes `data/notification_schema.json`. It reads table and column
metadata but no notification rows, contact names, or message bodies. The
runtime notification listener is configured only after this schema probe has
been verified for the current macOS version.

The current macOS schema has been verified. Inspect recent WeChat notifications
without screenshots or OCR:

```bash
.venv/bin/python scripts/inspect_wechat_notifications.py \
  --limit 10 \
  --show-text
```

Each event includes a stable `chat_id`. Add that ID to the matching contact's
aliases so display-name changes do not affect whitelist matching. `send_name`
must be the exact, uniquely searchable name shown in the WeChat chat header:

```toml
[contacts."联系人名称"]
aliases = ["wxid_example"]
send_name = "微信中的准确名称"
reply_enabled = true
auto_send = false
system_prompt = """..."""
```

Start the background watcher:

```bash
.venv/bin/python scripts/watch_notifications.py --watch --show-text
```

Terminal mode reads the selected source, batches new messages from the same
chat until a short idle period passes, calls the model once, and prints drafts.
It never captures the screen, runs OCR, activates WeChat, clicks, types, or
sends. On startup the history source syncs existing native messages as a
baseline and only replies to new incoming native messages after that. The
Notification Center source instead records the newest notification ID and waits
for new rows. Non-whitelisted messages are discarded before they can enter
context or call the model.

Source and batching are controlled in `.env`:

```dotenv
WATCH_MESSAGE_SOURCE=wechat-history
VOICE_TRANSCRIPTION_ENABLED=true
VOICE_TRANSCRIPTION_LOCALE=zh_CN
# Only invoke macOS Speech for voice messages received in the last 5 minutes.
# Use 0 to consume only transcripts already stored by WeChat.
VOICE_TRANSCRIPTION_MAX_AGE_SECONDS=300
# Keep audio on-device; set false only if system/network recognition is allowed.
VOICE_TRANSCRIPTION_REQUIRE_ON_DEVICE=true
AUTO_SEND_ENABLED=false
# Keep at most this many historical incoming previews per whitelisted chat.
# Used only by the Notification Center source.
NOTIFICATION_HISTORY_MESSAGES=10
# Scan this many recent WeChat notification rows to find those previews.
# Used only by the Notification Center source.
NOTIFICATION_HISTORY_SCAN_LIMIT=100
# Wait for split messages from the same chat before drafting one reply.
NOTIFICATION_REPLY_WAIT_SECONDS=2.0
```

Use `--history-messages N` for a one-run override. `--replay-last N` deliberately
processes stored notifications for local testing, while still enforcing the
whitelist. Use `--reply-wait SECONDS` to override the batching delay for one
run. Add `--report-ignored` only when diagnosing whitelist matching; ignored
notifications are silent by default.

### Guarded sending from the watcher

First verify the configured route. This briefly brings WeChat forward and opens
the contact found by `send_name`, then restores the previous app. It never types
or sends anything:

```bash
.venv/bin/python scripts/inspect_wechat_send_route.py \
  --profile "联系人名称" \
  --show-text
```

After the route is verified, enable both configuration switches:

```toml
# contacts.toml
[contacts."联系人名称"]
aliases = ["wxid_example"]
send_name = "微信中的准确名称"
reply_enabled = true
auto_send = true
system_prompt = """..."""
```

```dotenv
# .env
AUTO_SEND_ENABLED=true
SEND_KEY=enter
AUTO_SEND_SPLIT_MESSAGES=true
AUTO_SEND_SPLIT_SEPARATORS=。
AUTO_SEND_MAX_MESSAGE_AGE_SECONDS=180
AUTO_SEND_MIN_INTERVAL_SECONDS=10
AUTO_SEND_MAX_PER_HOUR=20
AUTO_SEND_MAX_REPLY_CHARS=300
```

Start guarded automatic sending:

```bash
.venv/bin/python scripts/watch_notifications.py --watch --show-text
```

Before starting, set `AUTO_SEND_ENABLED=true` in `.env`. Sending requires both
global `AUTO_SEND_ENABLED=true` and contact-level
`auto_send=true`. The optional `--action` flag remains available only as a
one-run command-line override. Send mode cannot be combined with
`--replay-last`, and old messages, long replies, cooldown violations, and
hourly-limit violations are rejected before UI input.

The read and send paths are non-OCR. Only when a reply is ready does WeChat come
forward briefly. The sender resolves `send_name` to exactly one contact in the
native contact database and refuses to overwrite an existing native draft. It
opens WeChat with `Command+Control+W`, pastes `send_name` into search, presses
Enter, pastes the reply, presses the configured send key, and switches back with
`Command+Tab`. The original clipboard contents are restored. A send is marked
verified only after the exact outgoing text appears for that contact in the
native WeChat message database. An uncertain post-input result is never retried
automatically, which avoids a possible duplicate send.

Notification previews are not a complete chat database. Messages can be absent
when WeChat/macOS suppresses notifications or hides previews, and manually sent
outgoing messages are not available from Notification Center. Complete
bidirectional history must come from a readable WeChat history source containing
both incoming and outgoing messages. The current macOS WeChat 4.x local
`db_storage` files are encrypted/packaged databases and are not ordinary SQLite.
Native history therefore requires locally provisioned access or a readable
exported/already-decrypted history database. Never commit database credentials
or decrypted chat data. Set `WECHAT_HISTORY_DB_PATH` only when using the latter.

The earlier full-chat OCR scripts remain diagnostic/legacy tools and are not
used to read messages or build context in `watch_notifications.py`. Guarded send
mode uses only the separate title/input safety scan described above.

Processed event fingerprints are stored in `data/notification_dedupe.db`;
message text and contact names are not stored in the deduplication table. The
current unread detector handles red badges. Muted gray-dot conversations are
outside Stage 3.

## Local web console

Run the browser UI from the project root:

```bash
.venv/bin/python scripts/web_console.py
```

Open `http://127.0.0.1:8765`. The console can start or stop the notification
watcher, stream its output into `data/auto_reply.log`, show recent processed
event hashes from `data/notification_dedupe.db`, edit safe runtime settings in
`.env`, and edit contact profiles in `contacts.toml`.

Each contact card has a history page. New watcher runs store the local
per-contact timeline and the exact chat-completion `messages` sent to the LLM
in `data/auto_reply.db`, then the page shows them as chat history and LLM
request records. The page shows raw stored JSON for both the `messages` field
and the complete request payload. Existing terminal logs are not backfilled;
history appears for new notifications processed after this feature is enabled.
Assistant entries keep both the model draft and the user's actual reply. The
actual reply can be edited on the contact history page. LLM context uses the
actual reply, not the draft; draft-only assistant entries are not treated as
messages the user sent. When the watcher has no in-memory context for a
contact, it reloads recent messages from `data/auto_reply.db` before building
the next LLM request.

The API key field is write-only in the UI: leaving it blank keeps the existing
value. Saving contacts rewrites `contacts.toml` in a normalized format and
first copies the previous file to `contacts.toml.bak`.

## License

Copyright 2026 AutoReply contributors.

Licensed under the [Apache License, Version 2.0](LICENSE). You may use, modify,
and distribute this project under the terms of that license.
