from __future__ import annotations

import io
import json
import plistlib
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from PIL import Image, ImageDraw

from app.config import (
    AutomationConfig,
    ConfigurationError,
    ContextConfig,
    DEFAULT_LLM_SYSTEM_PROMPT,
    LLMConfig,
    OCRConfig,
    VoiceTranscriptionConfig,
)
from app.contacts import ContactConfigError, ContactProfiles
from app.llm.client import ChatMessage, LLMError, OpenAICompatibleClient
from app.services.notification_context import initialize_notification_histories
from app.services.reply_format import (
    prepare_reply_messages_for_send,
    split_reply_messages,
)
from app.services.reply_service import build_context
from app.services.send_policy import AutoSendGuard, AutoSendGuardError
from app.sources.notifications import NotificationMessage, parse_notification_record
from app.sources.wechat_direct import WeChatSyncResult
from app.storage.conversation import (
    ConversationStore,
    NativeChatMessage,
    StoredChatMessage,
)
from app.storage.dedup import DedupeStore, event_fingerprint
from app.wechat.capture import WindowInfo, select_main_window
from app.wechat.input import window_point
from app.wechat.ocr import (
    ChatScan,
    OCRItem,
    classify_direction,
    is_text_message,
    titles_match_exact,
    titles_match,
)
from app.wechat.unread import (
    SidebarText,
    detect_red_badge_centers,
    match_badges_to_titles,
)
from app.wechat.sender import (
    WeChatSendError,
    WeChatSendResult,
    WeChatUISender,
    _select_live_message_database,
)
from scripts.watch_notifications import (
    NotificationBatcher,
    WeChatHistoryMessageSource,
    configured_action,
    notification_fingerprint,
    process_message,
)


class OCRLogicTests(unittest.TestCase):
    def test_classifies_bubble_alignment(self) -> None:
        self.assertEqual(classify_direction(0.14, 0.20), "incoming")
        self.assertEqual(classify_direction(0.63, 0.24), "outgoing")
        self.assertEqual(classify_direction(0.35, 0.25), "system")

    def test_selects_lowest_incoming_item(self) -> None:
        earlier = OCRItem("first", 1.0, 0.14, 0.1, 0.2, 0.04, "incoming")
        later = OCRItem("second", 1.0, 0.14, 0.6, 0.2, 0.04, "incoming")
        outgoing = OCRItem("mine", 1.0, 0.7, 0.3, 0.2, 0.04, "outgoing")
        scan = ChatScan("friend", (), (earlier, outgoing, later))
        self.assertEqual(scan.latest_incoming, later)

    def test_does_not_reply_when_latest_text_is_outgoing(self) -> None:
        incoming = OCRItem("question", 1.0, 0.14, 0.1, 0.2, 0.04, "incoming")
        outgoing = OCRItem("answered", 1.0, 0.7, 0.3, 0.2, 0.04, "outgoing")
        scan = ChatScan("friend", (), (incoming, outgoing))
        self.assertIsNone(scan.latest_incoming)

    def test_builds_bounded_role_aware_context(self) -> None:
        first = OCRItem("old", 1.0, 0.14, 0.1, 0.2, 0.04, "incoming")
        reply = OCRItem("my reply", 1.0, 0.7, 0.3, 0.2, 0.04, "outgoing")
        latest = OCRItem("new question", 1.0, 0.14, 0.5, 0.2, 0.04, "incoming")
        scan = ChatScan("friend", (), (first, reply, latest))
        context = build_context(scan, ContextConfig(max_messages=2, max_chars=100))
        self.assertEqual(
            context,
            (
                ChatMessage("assistant", "my reply"),
                ChatMessage("user", "new question"),
            ),
        )

    def test_title_match_ignores_emoji_and_spacing(self) -> None:
        self.assertTrue(titles_match("peace and love", "peace and love😇"))

    def test_exact_title_match_rejects_partial_contact_names(self) -> None:
        self.assertTrue(titles_match_exact("李天芯", "李天芯😇"))
        self.assertFalse(titles_match_exact("李天", "李天芯"))

    def test_ignores_voice_duration_label(self) -> None:
        self.assertFalse(is_text_message('2"'))
        self.assertFalse(is_text_message("12秒"))
        self.assertTrue(is_text_message("2"))


class CaptureLogicTests(unittest.TestCase):
    def test_selects_largest_normal_window(self) -> None:
        small = WindowInfo(1, 10, 700, 500, 0, 0, True)
        main = WindowInfo(2, 10, 880, 634, 0, 0, True)
        self.assertEqual(select_main_window([small, main]), main)

    def test_prefers_accessibility_main_window_over_larger_popup(self) -> None:
        main = WindowInfo(2, 10, 880, 634, 44, 261, True)
        popup = WindowInfo(3, 10, 825, 857, 100, 100, True)
        selected = select_main_window(
            [main, popup], preferred_geometry=(44, 261, 880, 634)
        )
        self.assertEqual(selected, main)

    def test_calculates_global_input_point(self) -> None:
        window = WindowInfo(2, 10, 880, 634, 44, 261, True)
        self.assertEqual(window_point(window, 0.5, 0.5), (484.0, 578.0))


class UnreadDetectionTests(unittest.TestCase):
    def test_detects_red_badge_shape_in_avatar_strip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "window.png"
            image = Image.new("RGB", (1000, 700), "white")
            draw = ImageDraw.Draw(image)
            draw.ellipse((115, 342, 129, 356), fill=(250, 60, 60))
            image.save(path)
            centers = detect_red_badge_centers(path)
        self.assertEqual(len(centers), 1)
        self.assertAlmostEqual(centers[0], 0.5, places=2)

    def test_matches_badge_to_nearest_title_not_preview(self) -> None:
        title = SidebarText("小李", 1.0, 0.14, 0.503, 0.1, 0.025)
        preview = SidebarText("最新消息", 1.0, 0.14, 0.54, 0.1, 0.02)
        matches = match_badges_to_titles((0.5,), (title, preview))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].title, "小李")


class LLMClientTests(unittest.TestCase):
    def test_parses_openai_compatible_response(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer secret")
            payload = json.loads(request.content)
            self.assertIn("像熟悉的朋友一样轻松", payload["messages"][0]["content"])
            self.assertEqual(
                [message["role"] for message in payload["messages"]],
                ["system", "user", "assistant", "user"],
            )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "当然可以"}}]},
            )

        transport = httpx.MockTransport(handler)
        http_client = httpx.Client(transport=transport)
        config = LLMConfig(
            base_url="https://example.test/v1",
            api_key="secret",
            model="test-model",
        )
        client = OpenAICompatibleClient(config, http_client=http_client)
        try:
            self.assertEqual(
                client.draft_reply(
                    "朋友",
                    [
                        ChatMessage("user", "中午吃什么"),
                        ChatMessage("assistant", "还没想好"),
                        ChatMessage("user", "一起吃饭吗"),
                    ],
                    "像熟悉的朋友一样轻松回复。",
                ),
                "当然可以",
            )
        finally:
            http_client.close()

    def test_retries_read_timeouts_before_returning_reply(self) -> None:
        request_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            if request_count < 3:
                raise httpx.ReadTimeout("slow model", request=request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "重试成功"}}]},
            )

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        config = LLMConfig(
            base_url="https://example.test/v1",
            api_key="",
            model="test-model",
            max_retries=2,
            retry_delay_seconds=0.1,
        )
        client = OpenAICompatibleClient(config, http_client=http_client)
        try:
            with patch("app.llm.client.time.sleep") as sleep:
                reply = client.draft_reply(
                    "朋友",
                    [ChatMessage("user", "在吗")],
                    "自然回复",
                )
        finally:
            http_client.close()

        self.assertEqual(reply, "重试成功")
        self.assertEqual(request_count, 3)
        self.assertEqual(
            [item.args[0] for item in sleep.call_args_list],
            [0.1, 0.2],
        )

    def test_uses_configured_system_prompt_template(self) -> None:
        config = LLMConfig(
            base_url="https://example.test/v1",
            api_key="",
            model="test-model",
            system_prompt=(
                "自定义规则\n聊天对象={chat_title}\n联系人设定={contact_system_prompt}"
            ),
        )
        client = OpenAICompatibleClient(config, http_client=Mock())

        payload = client.build_payload(
            "小李",
            [ChatMessage("user", "在吗")],
            "像朋友一样回复",
        )

        self.assertEqual(
            payload["messages"][0]["content"],
            "自定义规则\n聊天对象=小李\n联系人设定=像朋友一样回复",
        )


class ContactProfileTests(unittest.TestCase):
    def test_resolves_different_prompts_by_title_and_alias(self) -> None:
        content = """
[default]
system_prompt = "普通语气"

[contacts."小李"]
aliases = ["李同学"]
send_name = "李同学"
reply_enabled = true
auto_send = true
system_prompt = "像老朋友一样轻松回复"

[contacts."项目经理"]
system_prompt = "专业、简洁"
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            path.write_text(content, encoding="utf-8")
            profiles = ContactProfiles.from_file(path)

        self.assertEqual(profiles.resolve("李同学😇").name, "小李")
        self.assertEqual(profiles.resolve("项目经理").system_prompt, "专业、简洁")
        self.assertTrue(profiles.resolve("陌生备注").is_default)
        self.assertEqual(profiles.resolve_whitelisted("李同学").name, "小李")
        self.assertTrue(profiles.resolve_whitelisted("李同学").auto_send)
        self.assertEqual(profiles.resolve_whitelisted("李同学").send_name, "李同学")
        self.assertIsNone(profiles.resolve_whitelisted("陌生备注"))

    def test_auto_send_requires_an_explicit_send_name(self) -> None:
        content = """
[contacts."小李"]
aliases = ["wxid_alice"]
reply_enabled = true
auto_send = true
system_prompt = "朋友语气"
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            path.write_text(content, encoding="utf-8")
            with self.assertRaises(ContactConfigError):
                ContactProfiles.from_file(path)


class DedupeTests(unittest.TestCase):
    def test_stores_only_event_and_chat_hashes(self) -> None:
        incoming = OCRItem("same message", 1.0, 0.14, 0.5, 0.2, 0.04, "incoming")
        scan = ChatScan("private contact", (), (incoming,))
        fingerprint = event_fingerprint(scan)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dedupe.db"
            with DedupeStore(path) as store:
                self.assertFalse(store.contains(fingerprint))
                store.mark(fingerprint, scan.title, "terminal")
                self.assertTrue(store.contains(fingerprint))
                row = store.connection.execute(
                    "SELECT fingerprint, chat_hash, action FROM processed_events"
                ).fetchone()
        self.assertEqual(row[0], fingerprint)
        self.assertNotIn(scan.title, row)
        self.assertEqual(row[2], "terminal")


class NotificationSourceTests(unittest.TestCase):
    def test_decodes_notification_and_keyed_user_data(self) -> None:
        user_data = plistlib.dumps(
            {
                "$archiver": "NSKeyedArchiver",
                "$objects": [
                    "$null",
                    {
                        "NS.keys": [plistlib.UID(2), plistlib.UID(3)],
                        "NS.objects": [plistlib.UID(4), plistlib.UID(5)],
                    },
                    "unique_id",
                    "chatname",
                    "notification-1",
                    "wxid_test",
                ],
                "$top": {"root": plistlib.UID(1)},
                "$version": 100000,
            },
            fmt=plistlib.FMT_BINARY,
        )
        payload = plistlib.dumps(
            {
                "date": 100.0,
                "req": {
                    "body": "hello",
                    "cate": "reply_message",
                    "titl": "friend",
                    "usda": user_data,
                },
            },
            fmt=plistlib.FMT_BINARY,
        )
        message = parse_notification_record(42, payload, 200.0)
        self.assertEqual(message.record_id, 42)
        self.assertEqual(message.unique_id, "notification-1")
        self.assertEqual(message.chat_id, "wxid_test")
        self.assertEqual(message.title, "friend")
        self.assertEqual(message.body, "hello")
        self.assertEqual(message.category, "reply_message")


class NotificationContextTests(unittest.TestCase):
    @staticmethod
    def _profiles() -> ContactProfiles:
        content = """
[default]
system_prompt = "普通语气"

[contacts."小李"]
aliases = ["wxid_alice"]
send_name = "小李"
reply_enabled = true
auto_send = true
system_prompt = "朋友语气"

[contacts."小周"]
aliases = ["wxid_carol"]
reply_enabled = true
system_prompt = "简短回复"

[contacts."已禁用"]
aliases = ["wxid_disabled"]
reply_enabled = false
system_prompt = "不要回复"
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            path.write_text(content, encoding="utf-8")
            return ContactProfiles.from_file(path)

    @staticmethod
    def _message(
        record_id: int,
        chat_id: str,
        title: str,
        body: str,
    ) -> NotificationMessage:
        return NotificationMessage(
            record_id=record_id,
            unique_id=f"notification-{record_id}",
            chat_id=chat_id,
            title=title,
            body=body,
            delivered_at=datetime.now(timezone.utc),
            category="reply_message",
        )

    def test_default_watcher_action_follows_auto_send_config(self) -> None:
        with patch.dict("os.environ", {"AUTO_SEND_ENABLED": "false"}):
            self.assertEqual(configured_action(), "terminal")
        with patch.dict("os.environ", {"AUTO_SEND_ENABLED": "true"}):
            self.assertEqual(configured_action(), "send")

    def test_initializes_only_whitelisted_chats_and_counts_profiles(self) -> None:
        messages = (
            self._message(1, "wxid_alice", "旧备注", "第一条"),
            self._message(2, "wxid_unknown", "陌生人", "不应进入"),
            self._message(3, "wxid_disabled", "已禁用", "也不应进入"),
            self._message(4, "wxid_alice", "小李", "第二条"),
            self._message(5, "wxid_carol", "小周", "周的消息"),
        )

        histories, counts = initialize_notification_histories(
            messages,
            self._profiles(),
            ContextConfig(max_messages=12, max_chars=1600),
            messages_per_chat=10,
        )

        self.assertEqual(set(histories), {"wxid_alice", "wxid_carol"})
        self.assertEqual(
            [message.content for message in histories["wxid_alice"]],
            ["第一条", "第二条"],
        )
        self.assertEqual(counts, {"小李": 2, "小周": 1})

    def test_keeps_latest_messages_per_chat_in_record_order(self) -> None:
        messages = (
            self._message(3, "wxid_alice", "小李", "第三条"),
            self._message(1, "wxid_alice", "小李", "第一条"),
            self._message(2, "wxid_alice", "小李", "第二条"),
        )

        histories, counts = initialize_notification_histories(
            messages,
            self._profiles(),
            ContextConfig(max_messages=12, max_chars=1600),
            messages_per_chat=2,
        )

        self.assertEqual(
            [message.content for message in histories["wxid_alice"]],
            ["第二条", "第三条"],
        )
        self.assertEqual(counts, {"小李": 2})

    def test_excludes_notifications_selected_for_replay(self) -> None:
        messages = tuple(
            self._message(index, "wxid_alice", "小李", f"消息 {index}")
            for index in range(1, 4)
        )

        histories, _ = initialize_notification_histories(
            messages,
            self._profiles(),
            ContextConfig(max_messages=12, max_chars=1600),
            messages_per_chat=2,
            excluded_record_ids={3},
        )

        self.assertEqual(
            [message.content for message in histories["wxid_alice"]],
            ["消息 1", "消息 2"],
        )

    def test_live_non_whitelisted_message_is_silent_and_calls_no_model(self) -> None:
        client = Mock()
        histories: dict[str, object] = {}
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe:
                with redirect_stdout(output):
                    process_message(
                        self._message(10, "wxid_unknown", "陌生人", "你好"),
                        profiles=self._profiles(),
                        histories=histories,
                        context_config=ContextConfig(
                            max_messages=12,
                            max_chars=1600,
                        ),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                    )

        self.assertEqual(output.getvalue(), "")
        self.assertEqual(histories, {})
        client.draft_reply.assert_not_called()

    def test_batches_split_notifications_until_chat_is_idle(self) -> None:
        client = Mock()
        client.draft_reply.return_value = "一起回复"
        histories: dict[str, object] = {}
        profiles = self._profiles()
        first = self._message(20, "wxid_alice", "小李", "第一段")
        second = self._message(21, "wxid_alice", "小李", "第二段")
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe:
                batcher = NotificationBatcher(
                    reply_wait_seconds=2.0,
                    profiles=profiles,
                    histories=histories,
                    context_config=ContextConfig(max_messages=12, max_chars=1600),
                    client=client,
                    dedupe=dedupe,
                    show_text=True,
                    report_ignored=False,
                    action="terminal",
                    send_guard=None,
                    sender=None,
                )
                with redirect_stdout(output):
                    batcher.enqueue(first, now=10.0)
                    batcher.flush_ready(now=11.9)
                    batcher.enqueue(second, now=12.0)
                    batcher.flush_ready(now=13.9)
                    client.draft_reply.assert_not_called()
                    batcher.flush_ready(now=14.1)

                self.assertTrue(dedupe.contains(notification_fingerprint(first)))
                self.assertTrue(dedupe.contains(notification_fingerprint(second)))

        client.draft_reply.assert_called_once()
        _, context, _ = client.draft_reply.call_args.args
        self.assertEqual(context[-1].content, "第一段\n第二段")
        self.assertIn("batched incoming: 2", output.getvalue())

    def test_llm_failure_does_not_stop_notification_batcher(self) -> None:
        client = Mock()
        client.draft_reply.side_effect = LLMError("request timed out")
        profiles = self._profiles()
        message = self._message(22, "wxid_alice", "小李", "在吗")
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe:
                batcher = NotificationBatcher(
                    reply_wait_seconds=0,
                    profiles=profiles,
                    histories={},
                    context_config=ContextConfig(max_messages=12, max_chars=1600),
                    client=client,
                    dedupe=dedupe,
                    show_text=False,
                    report_ignored=False,
                    action="terminal",
                    send_guard=None,
                    sender=None,
                )
                with redirect_stdout(output):
                    batcher.enqueue(message, now=10.0)
                    batcher.flush_ready(now=10.0)

        client.draft_reply.assert_called_once()
        self.assertIn("watcher continuing", output.getvalue())

    def test_loads_persisted_history_when_live_context_is_empty(self) -> None:
        class RecordingClient:
            captured_payload: dict[str, object] | None = None

            def build_payload(self, chat_title, conversation, contact_system_prompt):
                payload = {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }
                self.captured_payload = payload
                return payload

            def draft_reply_from_payload(self, payload):
                return "新的回复"

        client = RecordingClient()
        histories = {}
        message = self._message(30, "wxid_alice", "小李", "新问题")

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                conversation_store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage("user", "旧问题"),
                        StoredChatMessage(
                            "assistant",
                            "旧草稿",
                            draft_content="旧草稿",
                            actual_content="旧回复",
                        ),
                    ),
                )
                with redirect_stdout(io.StringIO()):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories=histories,
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        conversation_store=conversation_store,
                    )

        assert client.captured_payload is not None
        sent_messages = client.captured_payload["messages"]
        self.assertEqual(
            [item["content"] for item in sent_messages],
            ["朋友语气", "旧问题", "旧回复", "新问题"],
        )

    def test_uses_persisted_assistant_draft_when_actual_reply_is_missing(self) -> None:
        class RecordingClient:
            captured_payload: dict[str, object] | None = None

            def build_payload(self, chat_title, conversation, contact_system_prompt):
                payload = {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }
                self.captured_payload = payload
                return payload

            def draft_reply_from_payload(self, payload):
                return "新的回复"

        client = RecordingClient()
        message = self._message(32, "wxid_alice", "小李", "新问题")

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                conversation_store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage("user", "旧问题"),
                        StoredChatMessage(
                            "assistant",
                            "旧草稿",
                            draft_content="旧草稿",
                        ),
                    ),
                )
                with redirect_stdout(io.StringIO()):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories={},
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        conversation_store=conversation_store,
                    )

        assert client.captured_payload is not None
        self.assertEqual(
            [item["content"] for item in client.captured_payload["messages"]],
            ["朋友语气", "旧问题", "旧草稿", "新问题"],
        )

    def test_history_source_uses_native_message_without_duplicate_user_row(self) -> None:
        class RecordingClient:
            captured_payload: dict[str, object] | None = None

            def build_payload(self, chat_title, conversation, contact_system_prompt):
                payload = {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }
                self.captured_payload = payload
                return payload

            def draft_reply_from_payload(self, payload):
                return "历史源回复"

        client = RecordingClient()
        delivered_at = datetime(2026, 7, 12, 10, 0, tzinfo=timezone.utc)
        message = NotificationMessage(
            record_id=1,
            unique_id="wechat-history:message:user",
            chat_id="wxid_alice",
            title="小李",
            body="新问题",
            delivered_at=delivered_at,
            category="wechat_history",
        )

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                conversation_store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=(
                        NativeChatMessage(
                            "user",
                            "新问题",
                            "message:user",
                            delivered_at.isoformat(),
                            "wxid_alice",
                        ),
                    ),
                )
                with redirect_stdout(io.StringIO()):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories={},
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        conversation_store=conversation_store,
                        event_source="wechat-history",
                        record_user_message=False,
                        append_incoming_to_context=False,
                    )
                rows = conversation_store.recent_messages("小李", 20)

        assert client.captured_payload is not None
        self.assertEqual(
            [item["content"] for item in client.captured_payload["messages"]],
            ["朋友语气", "新问题"],
        )
        self.assertEqual(
            [(row["role"], row["content"]) for row in rows],
            [("user", "新问题"), ("assistant", "历史源回复")],
        )
        self.assertEqual(rows[0]["source"], "wechat-native")
        self.assertEqual(rows[1]["source"], "wechat-history-terminal-draft")

    def test_syncs_actual_reply_before_building_llm_payload(self) -> None:
        class RecordingClient:
            captured_payload: dict[str, object] | None = None

            def build_payload(self, chat_title, conversation, contact_system_prompt):
                self.captured_payload = {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }
                return self.captured_payload

            def draft_reply_from_payload(self, payload):
                return "新的回复"

        client = RecordingClient()
        message = self._message(33, "wxid_alice", "小李", "新问题")

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                conversation_store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage(
                            "assistant", "旧草稿", draft_content="旧草稿"
                        ),
                    ),
                )

                def sync_history(profile, store):
                    message_id = store.recent_messages(profile.name, 1)[0]["id"]
                    store.update_actual_reply(message_id, "微信里的实际回复")

                with redirect_stdout(io.StringIO()):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories={},
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        conversation_store=conversation_store,
                        history_sync=sync_history,
                    )

        assert client.captured_payload is not None
        self.assertEqual(
            [item["content"] for item in client.captured_payload["messages"]],
            ["朋友语气", "微信里的实际回复", "新问题"],
        )

    def test_prefers_persisted_history_over_notification_only_context(self) -> None:
        class RecordingClient:
            captured_payload: dict[str, object] | None = None

            def build_payload(self, chat_title, conversation, contact_system_prompt):
                payload = {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }
                self.captured_payload = payload
                return payload

            def draft_reply_from_payload(self, payload):
                return "新的回复"

        client = RecordingClient()
        histories = {
            "wxid_alice": deque(
                [ChatMessage("user", "只有通知中心里的旧预览")],
                maxlen=24,
            )
        }
        message = self._message(31, "wxid_alice", "小李", "新问题")

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                conversation_store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage("user", "持久化旧问题"),
                        StoredChatMessage(
                            "assistant",
                            "持久化旧草稿",
                            draft_content="持久化旧草稿",
                            actual_content="持久化旧回复",
                        ),
                    ),
                )
                with redirect_stdout(io.StringIO()):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories=histories,
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        conversation_store=conversation_store,
                    )

        assert client.captured_payload is not None
        sent_messages = client.captured_payload["messages"]
        self.assertEqual(
            [item["content"] for item in sent_messages],
            ["朋友语气", "持久化旧问题", "持久化旧回复", "新问题"],
        )

    def test_live_send_uses_guarded_sender_and_records_success(self) -> None:
        client = Mock()
        client.draft_reply.return_value = "好的"
        sender = Mock()
        sender.send_replies.return_value = (WeChatSendResult(True, "小李"),)
        guard = AutoSendGuard(
            AutomationConfig(
                auto_send_enabled=True,
                min_send_interval_seconds=0,
            )
        )
        histories = {}
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe:
                with redirect_stdout(output):
                    process_message(
                        self._message(11, "wxid_alice", "小李", "在吗"),
                        profiles=self._profiles(),
                        histories=histories,
                        context_config=ContextConfig(
                            max_messages=12,
                            max_chars=1600,
                        ),
                        client=client,
                        dedupe=dedupe,
                        show_text=True,
                        action="send",
                        send_guard=guard,
                        sender=sender,
                    )
                action = dedupe.connection.execute(
                    "SELECT action FROM processed_events"
                ).fetchone()[0]

        sender.send_replies.assert_called_once_with("小李", ("好的",))
        self.assertEqual(
            [message.role for message in histories["wxid_alice"]],
            ["user", "assistant"],
        )
        self.assertEqual(action, "notification-send")
        self.assertIn("verification=true", output.getvalue())

    def test_reply_messages_are_split_before_stripping_sentence_periods(self) -> None:
        reply = "第一句。第二句。真的吗？OK."

        self.assertEqual(
            split_reply_messages(reply),
            ("第一句。", "第二句。", "真的吗？OK."),
        )
        self.assertEqual(
            prepare_reply_messages_for_send(reply),
            ("第一句", "第二句", "真的吗？OK"),
        )

    def test_reply_split_separators_are_configurable(self) -> None:
        reply = "第一句。第二句！第三句？"

        self.assertEqual(
            prepare_reply_messages_for_send(reply, separators="。！？"),
            ("第一句", "第二句！", "第三句？"),
        )

    def test_reply_newlines_remain_in_one_message(self) -> None:
        reply = "第一行\n第二行"

        self.assertEqual(
            prepare_reply_messages_for_send(reply),
            ("第一行\n第二行",),
        )

    def test_reply_splitting_can_be_disabled(self) -> None:
        reply = "第一句。\n第二句。"

        self.assertEqual(
            prepare_reply_messages_for_send(reply, split_messages=False),
            ("第一句。\n第二句",),
        )

    def test_live_send_splits_multi_sentence_reply_into_messages(self) -> None:
        class RecordingClient:
            def build_payload(self, chat_title, conversation, contact_system_prompt):
                return {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }

            def draft_reply_from_payload(self, payload):
                return "第一句。第二句。真的吗？"

        sender = Mock()
        sender.send_replies.return_value = (
            WeChatSendResult(True, "小李"),
            WeChatSendResult(True, "小李"),
            WeChatSendResult(True, "小李"),
        )
        guard = AutoSendGuard(
            AutomationConfig(
                auto_send_enabled=True,
                min_send_interval_seconds=0,
            )
        )

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                with redirect_stdout(io.StringIO()):
                    process_message(
                        self._message(13, "wxid_alice", "小李", "在吗"),
                        profiles=self._profiles(),
                        histories={},
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=RecordingClient(),
                        dedupe=dedupe,
                        show_text=True,
                        action="send",
                        send_guard=guard,
                        sender=sender,
                        conversation_store=conversation_store,
                    )
                rows = conversation_store.recent_messages("小李", 10)

        sender.send_replies.assert_called_once_with(
            "小李",
            ("第一句", "第二句", "真的吗？"),
        )
        draft_row = next(row for row in rows if row["role"] == "assistant")
        self.assertEqual(draft_row["draft_content"], "第一句。第二句。真的吗？")
        self.assertEqual(draft_row["actual_content"], "第一句\n第二句\n真的吗？")

    def test_send_mode_still_drafts_when_contact_auto_send_is_disabled(self) -> None:
        class RecordingClient:
            def build_payload(self, chat_title, conversation, contact_system_prompt):
                return {
                    "model": "test-model",
                    "messages": [
                        {"role": "system", "content": contact_system_prompt},
                        *[
                            {"role": message.role, "content": message.content}
                            for message in conversation
                        ],
                    ],
                }

            def draft_reply_from_payload(self, payload):
                return "只生成草稿"

        sender = Mock()
        guard = AutoSendGuard(
            AutomationConfig(
                auto_send_enabled=True,
                min_send_interval_seconds=0,
            )
        )
        message = self._message(12, "wxid_carol", "小周", "在吗")
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as directory:
            with DedupeStore(Path(directory) / "dedupe.db") as dedupe, ConversationStore(
                Path(directory) / "history.db"
            ) as conversation_store:
                with redirect_stdout(output):
                    process_message(
                        message,
                        profiles=self._profiles(),
                        histories={},
                        context_config=ContextConfig(max_messages=12, max_chars=1600),
                        client=RecordingClient(),
                        dedupe=dedupe,
                        show_text=True,
                        action="send",
                        send_guard=guard,
                        sender=sender,
                        conversation_store=conversation_store,
                    )
                rows = conversation_store.recent_messages("小周", 10)
                action = dedupe.connection.execute(
                    "SELECT action FROM processed_events"
                ).fetchone()[0]

        sender.send_replies.assert_not_called()
        self.assertEqual(action, "notification-send-aborted")
        draft_row = next(row for row in rows if row["role"] == "assistant")
        self.assertEqual(draft_row["draft_content"], "只生成草稿")
        self.assertEqual(draft_row["source"], "notification-send-aborted")
        self.assertIn("contact auto_send is false", output.getvalue())


class AutomationConfigTests(unittest.TestCase):
    def test_period_removal_is_not_part_of_the_system_prompt(self) -> None:
        self.assertNotIn("回复末尾不要加句号", DEFAULT_LLM_SYSTEM_PROMPT)

    def test_reads_reply_split_settings_from_environment(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "AUTO_SEND_SPLIT_MESSAGES": "false",
                "AUTO_SEND_SPLIT_SEPARATORS": "！？",
            },
        ):
            config = AutomationConfig.from_env()

        self.assertFalse(config.split_messages)
        self.assertEqual(config.split_separators, "！？")

    def test_enabled_reply_splitting_requires_a_separator(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "AUTO_SEND_SPLIT_MESSAGES": "true",
                "AUTO_SEND_SPLIT_SEPARATORS": "",
            },
        ):
            with self.assertRaisesRegex(ConfigurationError, "must not be empty"):
                AutomationConfig.from_env()


class VoiceTranscriptionConfigTests(unittest.TestCase):
    def test_loads_voice_settings_from_environment(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "VOICE_TRANSCRIPTION_ENABLED": "true",
                "VOICE_TRANSCRIPTION_LOCALE": "zh_CN",
                "VOICE_TRANSCRIPTION_TIMEOUT_SECONDS": "12",
                "VOICE_TRANSCRIPTION_MAX_AGE_SECONDS": "90",
                "VOICE_TRANSCRIPTION_RETRY_DELAY_SECONDS": "15",
                "VOICE_TRANSCRIPTION_REQUIRE_ON_DEVICE": "false",
            },
        ):
            config = VoiceTranscriptionConfig.from_env()

        self.assertTrue(config.enabled)
        self.assertEqual(config.timeout_seconds, 12)
        self.assertEqual(config.max_age_seconds, 90)
        self.assertEqual(config.retry_delay_seconds, 15)
        self.assertFalse(config.require_on_device)

    def test_rejects_negative_voice_age(self) -> None:
        with patch.dict(
            "os.environ",
            {"VOICE_TRANSCRIPTION_MAX_AGE_SECONDS": "-1"},
        ):
            with self.assertRaisesRegex(ConfigurationError, "must not be negative"):
                VoiceTranscriptionConfig.from_env()


class WeChatHistoryMessageSourceTests(unittest.TestCase):
    def test_initialization_registers_resolved_native_chat_ids(self) -> None:
        profiles = NotificationContextTests._profiles()
        store = Mock()
        store.native_user_message_ids.return_value = {"existing-message"}
        store.native_user_messages.return_value = []
        registered: list[tuple[str, str]] = []

        def sync_result(profile, _store):
            return WeChatSyncResult(
                profile_name=profile.name,
                username=f"wxid_{profile.name}",
                scanned=1,
                inserted=0,
                matched=0,
            )

        source = WeChatHistoryMessageSource(
            profiles=profiles,
            store=store,
            show_text=False,
            on_native_chat_id=lambda profile_name, chat_id: registered.append(
                (profile_name, chat_id)
            ),
        )
        with patch(
            "scripts.watch_notifications.sync_profile_history",
            side_effect=sync_result,
        ):
            counts = source.initialize()
            source.messages_after_sync()

        self.assertEqual(counts, {"小李": 1, "小周": 1})
        self.assertEqual(
            registered,
            [("小李", "wxid_小李"), ("小周", "wxid_小周")],
        )
        self.assertEqual(source.native_chat_id("小李"), "wxid_小李")


class AutoSendGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profiles = NotificationContextTests._profiles()
        self.profile = self.profiles.resolve_whitelisted("wxid_alice")
        assert self.profile is not None
        self.clock = [100.0]
        self.config = AutomationConfig(
            auto_send_enabled=True,
            min_send_interval_seconds=10,
            max_sends_per_hour=2,
            max_message_age_seconds=180,
            max_reply_chars=20,
        )
        self.guard = AutoSendGuard(
            self.config,
            monotonic=lambda: self.clock[0],
        )

    def _message(
        self,
        *,
        chat_id: str = "wxid_alice",
        age_seconds: float = 0,
    ) -> NotificationMessage:
        return NotificationMessage(
            record_id=20,
            unique_id="notification-20",
            chat_id=chat_id,
            title="小李",
            body="你好",
            delivered_at=datetime.now(timezone.utc)
            - timedelta(seconds=age_seconds),
            category="reply_message",
        )

    def test_requires_stable_chat_id_alias(self) -> None:
        with self.assertRaisesRegex(AutoSendGuardError, "explicit alias"):
            self.guard.validate_event(
                self._message(chat_id="wxid_not_configured"),
                self.profile,
            )

    def test_accepts_native_chat_id_registered_during_initialization(self) -> None:
        message = self._message(chat_id="wxid_discovered_at_startup")

        self.guard.register_native_chat_id(
            self.profile.name,
            "wxid_discovered_at_startup",
        )
        self.guard.validate_event(message, self.profile)

    def test_rejects_native_chat_id_shared_by_two_profiles(self) -> None:
        self.guard.register_native_chat_id("小李", "wxid_shared")

        with self.assertRaisesRegex(AutoSendGuardError, "shared"):
            self.guard.register_native_chat_id("小周", "wxid_shared")

    def test_rejects_old_notification_and_long_reply(self) -> None:
        with self.assertRaisesRegex(AutoSendGuardError, "too old"):
            self.guard.validate_event(
                self._message(age_seconds=181),
                self.profile,
            )
        with self.assertRaisesRegex(AutoSendGuardError, "character limit"):
            self.guard.validate_reply("很" * 21)

    def test_enforces_contact_cooldown_and_hourly_limit(self) -> None:
        message = self._message()
        self.guard.validate_event(message, self.profile)
        self.guard.record_attempt(message.chat_id)

        with self.assertRaisesRegex(AutoSendGuardError, "cooldown"):
            self.guard.validate_event(message, self.profile)

        self.clock[0] += 11
        self.guard.validate_event(message, self.profile)
        self.guard.record_attempt(message.chat_id)
        self.clock[0] += 11
        with self.assertRaisesRegex(AutoSendGuardError, "hourly"):
            self.guard.validate_event(message, self.profile)


class WeChatUISenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sender = WeChatUISender(
            process_name="WeChat",
            ocr_config=OCRConfig(),
            send_key="enter",
        )
        self.window = WindowInfo(2, 10, 880, 634, 44, 261, True)
        self.route = Mock()
        self.before = Mock(
            native_message_id="old-message",
            role="user",
            content="你好",
        )
        self.addition = Mock(
            native_message_id="new-message",
            role="assistant",
            content="好的",
        )

    def test_selects_existing_message_shard_when_old_shard_was_rotated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = Path(directory)
            current = storage / "message" / "message_1.db"
            current.parent.mkdir()
            current.touch()

            selected = _select_live_message_database(
                storage,
                {
                    "message/message_0.db": "0" * 64,
                    "message/message_1.db": "1" * 64,
                },
            )

        self.assertEqual(selected, "message/message_1.db")

    def test_selects_highest_numbered_existing_message_shard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = Path(directory)
            message_dir = storage / "message"
            message_dir.mkdir()
            (message_dir / "message_1.db").touch()
            (message_dir / "message_2.db").touch()

            selected = _select_live_message_database(
                storage,
                {
                    "message/message_1.db": "1" * 64,
                    "message/message_2.db": "2" * 64,
                },
            )

        self.assertEqual(selected, "message/message_2.db")

    def test_sends_and_verifies_from_native_message_database(self) -> None:
        with (
            patch.object(self.sender, "_locate_window", return_value=self.window),
            patch.object(
                self.sender,
                "_prepare_native_route",
                return_value=self.route,
            ),
            patch.object(self.sender, "_draft_blob", return_value=b""),
            patch.object(
                self.sender,
                "_native_messages",
                side_effect=[(self.before,), (self.before, self.addition)],
            ),
            patch.object(self.sender, "_run_send_sequence") as run_sequence,
            patch("app.wechat.sender.time.sleep"),
        ):
            result = self.sender.send_reply("李天芯", "好的")

        self.assertTrue(result.verified)
        self.assertEqual(result.detected_title, "李天芯")
        run_sequence.assert_called_once_with("李天芯", ("好的",), self.window)

    def test_sends_multiple_replies_in_one_ui_sequence(self) -> None:
        second_addition = Mock(
            native_message_id="new-message-2",
            role="assistant",
            content="没问题",
        )
        with (
            patch.object(self.sender, "_locate_window", return_value=self.window),
            patch.object(
                self.sender,
                "_prepare_native_route",
                return_value=self.route,
            ),
            patch.object(self.sender, "_draft_blob", return_value=b""),
            patch.object(
                self.sender,
                "_native_messages",
                side_effect=[
                    (self.before,),
                    (self.before, self.addition, second_addition),
                ],
            ),
            patch.object(self.sender, "_run_send_sequence") as run_sequence,
            patch("app.wechat.sender.time.sleep"),
        ):
            results = self.sender.send_replies("李天芯", ("好的", "没问题"))

        self.assertTrue(all(result.verified for result in results))
        run_sequence.assert_called_once_with(
            "李天芯",
            ("好的", "没问题"),
            self.window,
        )

    def test_batch_ui_sequence_switches_to_wechat_and_back_once(self) -> None:
        with patch("app.wechat.sender.subprocess.run") as run:
            self.sender._run_send_sequence(
                "李天芯",
                ("第一句", "第二句"),
                self.window,
            )

        command = run.call_args.args[0]
        script = command[2]
        self.assertEqual(
            command[-4:],
            [str(self.window.owner_pid), "李天芯", "第一句", "第二句"],
        )
        self.assertIn("repeat with replyText in replyTexts", script)
        self.assertIn(
            "set targetWasFrontmost to frontmost of first application process whose unix id is targetPID",
            script,
        )
        self.assertEqual(script.count("if not targetWasFrontmost then"), 1)
        self.assertEqual(script.count("if switchedToTarget then"), 2)
        self.assertEqual(
            script.count("key code 13 using {command down, control down}"),
            1,
        )
        self.assertEqual(script.count("key code 48 using command down"), 2)

    def test_route_check_only_toggles_wechat_when_not_frontmost(self) -> None:
        with patch("app.wechat.sender.subprocess.run") as run:
            self.sender._run_route_sequence("李天芯", self.window)

        command = run.call_args.args[0]
        script = command[2]
        self.assertEqual(command[-2:], [str(self.window.owner_pid), "李天芯"])
        self.assertIn("if not targetWasFrontmost then", script)
        self.assertEqual(script.count("if switchedToTarget then"), 2)
        self.assertEqual(
            script.count("key code 13 using {command down, control down}"),
            1,
        )

    def test_existing_native_draft_aborts_before_ui_input(self) -> None:
        with (
            patch.object(
                self.sender,
                "_prepare_native_route",
                return_value=self.route,
            ),
            patch.object(self.sender, "_draft_blob", return_value=b"draft"),
            patch.object(self.sender, "_run_send_sequence") as run_sequence,
        ):
            with self.assertRaisesRegex(WeChatSendError, "unsent draft"):
                self.sender.send_reply("李天芯", "好的")

        run_sequence.assert_not_called()

    def test_ui_sequence_failure_is_marked_uncertain(self) -> None:
        with (
            patch.object(self.sender, "_locate_window", return_value=self.window),
            patch.object(
                self.sender,
                "_prepare_native_route",
                return_value=self.route,
            ),
            patch.object(self.sender, "_draft_blob", return_value=b""),
            patch.object(
                self.sender,
                "_native_messages",
                return_value=(self.before,),
            ),
            patch.object(
                self.sender,
                "_run_send_sequence",
                side_effect=OSError("automation failed"),
            ),
        ):
            with self.assertRaisesRegex(WeChatSendError, "automation failed") as caught:
                self.sender.send_reply("李天芯", "好的")

        self.assertTrue(caught.exception.uncertain)

    def test_missing_native_addition_returns_unverified(self) -> None:
        with (
            patch.object(self.sender, "_locate_window", return_value=self.window),
            patch.object(
                self.sender,
                "_prepare_native_route",
                return_value=self.route,
            ),
            patch.object(self.sender, "_draft_blob", return_value=b""),
            patch.object(
                self.sender,
                "_native_messages",
                return_value=(self.before,),
            ),
            patch.object(self.sender, "_run_send_sequence"),
            patch("app.wechat.sender.time.sleep"),
        ):
            result = self.sender.send_reply("李天芯", "好的")

        self.assertFalse(result.verified)


if __name__ == "__main__":
    unittest.main()
