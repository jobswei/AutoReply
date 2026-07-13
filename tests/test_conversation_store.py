from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.storage.conversation import (
    ConversationStore,
    NativeChatMessage,
    StoredChatMessage,
    utc_now_iso,
)
from app.web_console import load_contact_detail, save_contacts_payload


class ConversationStoreTests(unittest.TestCase):
    def test_migrates_existing_message_table_for_voice_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE contact_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_name TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    chat_title TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    delivered_at TEXT,
                    interaction_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    draft_content TEXT,
                    actual_content TEXT,
                    actual_updated_at TEXT,
                    native_message_id TEXT,
                    native_created_at TEXT,
                    sender_username TEXT
                )
                """
            )
            connection.commit()
            connection.close()

            with ConversationStore(path) as store:
                columns = {
                    str(row["name"])
                    for row in store.connection.execute(
                        "PRAGMA table_info(contact_messages)"
                    )
                }

        self.assertTrue(
            {
                "message_type",
                "transcription_status",
                "transcript_source",
                "voice_duration_ms",
            }.issubset(columns)
        )

    def test_records_messages_and_llm_payload_per_contact(self) -> None:
        payload = {
            "model": "test-model",
            "messages": [
                {"role": "system", "content": "系统提示"},
                {"role": "user", "content": "你好"},
            ],
            "temperature": 0.7,
            "max_tokens": 180,
            "stream": False,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                interaction_id = store.record_llm_interaction(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    action="terminal",
                    model="test-model",
                    notification_record_ids=[1],
                    notification_fingerprints=["fingerprint"],
                    request_payload=payload,
                    response_text="你好呀",
                )
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=interaction_id,
                    messages=(
                        StoredChatMessage("user", "你好", "2026-07-12T10:00:00+00:00"),
                        StoredChatMessage("assistant", "你好呀"),
                    ),
                )

                messages = store.recent_messages("小李")
                interactions = store.recent_interactions("小李")
                counts = store.contact_counts()

        self.assertEqual([message["role"] for message in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["content"], "你好")
        self.assertEqual(interactions[0]["request_messages"][0]["role"], "system")
        self.assertIn('"role": "system"', interactions[0]["request_messages_raw"])
        self.assertIn('"model": "test-model"', interactions[0]["request_payload_raw"])
        self.assertEqual(interactions[0]["response_text"], "你好呀")
        self.assertEqual(counts["小李"], {"messages": 2, "interactions": 1})

    def test_loads_recent_context_messages_in_chat_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage("user", "第一条"),
                        StoredChatMessage(
                            "assistant",
                            "第一条草稿",
                            draft_content="第一条草稿",
                            actual_content="第一条回复",
                        ),
                        StoredChatMessage("user", "第二条"),
                    ),
                )

                context = store.recent_context_messages("小李", 2)

        self.assertEqual(
            [(message.role, message.content) for message in context],
            [("assistant", "第一条回复"), ("user", "第二条")],
        )

    def test_assistant_context_falls_back_to_draft_until_actual_reply_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage(
                            "assistant",
                            "模型草稿",
                            draft_content="模型草稿",
                        ),
                    ),
                )
                message_id = store.recent_messages("小李")[0]["id"]
                draft_context = store.recent_context_messages("小李", 10)

                store.update_actual_reply(message_id, "我实际这么回了")
                context = store.recent_context_messages("小李", 10)
                updated = store.recent_messages("小李")[0]

        self.assertEqual(
            [(message.role, message.content) for message in draft_context],
            [("assistant", "模型草稿")],
        )
        self.assertEqual(
            [(message.role, message.content) for message in context],
            [("assistant", "我实际这么回了")],
        )
        self.assertEqual(updated["draft_content"], "模型草稿")
        self.assertEqual(updated["actual_content"], "我实际这么回了")

    def test_web_contact_detail_loads_matching_contact_history(self) -> None:
        contacts_payload = {
            "default": {"system_prompt": "默认语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "小李",
                    "reply_enabled": True,
                    "auto_send": False,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            contacts_path = Path(directory) / "contacts.toml"
            history_path = Path(directory) / "auto_reply.db"
            save_contacts_payload(contacts_path, contacts_payload)
            with ConversationStore(history_path) as store:
                interaction_id = store.record_llm_interaction(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    action="terminal",
                    model="test-model",
                    notification_record_ids=[1],
                    notification_fingerprints=["fingerprint"],
                    request_payload={
                        "model": "test-model",
                        "messages": [{"role": "user", "content": "在吗"}],
                    },
                    response_text="在",
                )
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=interaction_id,
                    messages=(StoredChatMessage("user", "在吗"),),
                )

            detail = load_contact_detail(contacts_path, history_path, "小李")

        self.assertEqual(detail["contact"]["name"], "小李")
        self.assertEqual(detail["messages"][0]["content"], "在吗")
        self.assertEqual(detail["interactions"][0]["request_messages"][0]["content"], "在吗")

    def test_native_sync_matches_draft_and_is_idempotent(self) -> None:
        now = utc_now_iso()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage("user", "原问题", delivered_at=now),
                        StoredChatMessage(
                            "assistant",
                            "模型草稿",
                            draft_content="模型草稿",
                        ),
                    ),
                )
                native = (
                    NativeChatMessage(
                        "user", "原问题", "message:1", now, "wxid_alice"
                    ),
                    NativeChatMessage(
                        "assistant", "实际发送内容", "message:2", now, "self"
                    ),
                    NativeChatMessage(
                        "assistant",
                        "更早的独立回复",
                        "message:3",
                        "2020-01-01T00:00:00+00:00",
                        "self",
                    ),
                )
                first = store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=native,
                )
                second = store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=native,
                )
                rows = store.recent_messages("小李", 20)
                context = store.recent_context_messages("小李", 20)

        self.assertEqual(first, (2, 1))
        self.assertEqual(second, (0, 0))
        draft_row = next(row for row in rows if row["draft_content"] == "模型草稿")
        native_row = next(row for row in rows if row["content"] == "实际发送内容")
        self.assertIsNone(draft_row["actual_content"])
        self.assertIsNone(draft_row["native_message_id"])
        self.assertEqual(native_row["source"], "wechat-native")
        self.assertEqual(
            sum(row["native_message_id"] is not None for row in rows),
            3,
        )
        self.assertIn(
            ("assistant", "实际发送内容"),
            [(message.role, message.content) for message in context],
        )
        self.assertNotIn(
            ("assistant", "模型草稿"),
            [(message.role, message.content) for message in context],
        )

    def test_lists_native_user_messages_for_history_polling(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=(
                        NativeChatMessage(
                            "assistant",
                            "我自己的回复",
                            "message:self",
                            "2026-07-12T09:59:00+00:00",
                            "self",
                        ),
                        NativeChatMessage(
                            "user",
                            "对方的新问题",
                            "message:user",
                            "2026-07-12T10:00:00+00:00",
                            "wxid_alice",
                        ),
                    ),
                )
                ids = store.native_user_message_ids("小李")
                rows = store.native_user_messages("小李")

        self.assertEqual(ids, {"message:user"})
        self.assertEqual([row["native_message_id"] for row in rows], ["message:user"])
        self.assertEqual(rows[0]["content"], "对方的新问题")

    def test_pending_voice_becomes_actionable_after_transcription(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                pending = NativeChatMessage(
                    "user",
                    "",
                    "message:voice",
                    "2026-07-12T10:00:00+00:00",
                    "wxid_alice",
                    message_type="voice",
                    transcription_status="pending",
                    voice_duration_ms=1800,
                )
                store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=(pending,),
                )
                self.assertEqual(
                    store.native_user_message_ids("小李"),
                    {"message:voice"},
                )
                self.assertEqual(store.native_user_messages("小李"), [])

                completed = NativeChatMessage(
                    "user",
                    "识别后的内容",
                    "message:voice",
                    "2026-07-12T10:00:00+00:00",
                    "wxid_alice",
                    message_type="voice",
                    transcription_status="completed",
                    transcript_source="macos-speech",
                    voice_duration_ms=1800,
                )
                store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=(completed,),
                )
                rows = store.native_user_messages("小李")
                context = store.recent_context_messages("小李", 10)

        self.assertEqual(rows[0]["content"], "识别后的内容")
        self.assertEqual(rows[0]["message_type"], "voice")
        self.assertEqual(rows[0]["transcript_source"], "macos-speech")
        self.assertEqual(context[0].content, "[语音消息转文字] 识别后的内容")

    def test_native_sync_does_not_match_reply_before_draft_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage(
                            "assistant",
                            "模型草稿",
                            draft_content="模型草稿",
                        ),
                    ),
                )
                draft_created_at = store.recent_messages("小李")[0]["created_at"]
                store.connection.execute(
                    """
                    UPDATE contact_messages
                    SET created_at = '2026-07-12 13:00:00'
                    WHERE profile_name = '小李'
                    """
                )
                store.connection.commit()

                result = store.sync_native_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    messages=(
                        NativeChatMessage(
                            "assistant",
                            "几小时前的旧回复",
                            "message:old",
                            "2026-07-12T07:30:00+00:00",
                            "self",
                        ),
                    ),
                )
                rows = store.recent_messages("小李", 20)

        self.assertTrue(draft_created_at)
        self.assertEqual(result, (1, 0))
        draft_row = next(row for row in rows if row["draft_content"] == "模型草稿")
        native_row = next(row for row in rows if row["content"] == "几小时前的旧回复")
        self.assertIsNone(draft_row["actual_content"])
        self.assertIsNone(draft_row["native_message_id"])
        self.assertEqual(native_row["source"], "wechat-native")

    def test_migrates_legacy_native_reply_links_to_wechat_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_reply.db"
            with ConversationStore(path) as store:
                store.record_chat_messages(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    source="notification-terminal-draft",
                    interaction_id=None,
                    messages=(
                        StoredChatMessage(
                            "assistant",
                            "模型草稿",
                            draft_content="模型草稿",
                        ),
                    ),
                )
                store.connection.execute(
                    """
                    UPDATE contact_messages
                    SET created_at = '2026-07-12 13:00:00',
                        actual_content = '错误匹配的旧回复',
                        actual_updated_at = '2026-07-12 16:00:00',
                        native_message_id = 'message:bad',
                        native_created_at = '2026-07-12T07:30:00+00:00',
                        sender_username = 'self'
                    WHERE profile_name = '小李'
                    """
                )
                store.connection.commit()

            with ConversationStore(path) as repaired:
                rows = repaired.recent_messages("小李", 20)

        draft_row = next(row for row in rows if row["draft_content"] == "模型草稿")
        native_row = next(row for row in rows if row["content"] == "错误匹配的旧回复")
        self.assertIsNone(draft_row["actual_content"])
        self.assertIsNone(draft_row["actual_updated_at"])
        self.assertIsNone(draft_row["native_message_id"])
        self.assertIsNone(draft_row["native_created_at"])
        self.assertEqual(native_row["source"], "wechat-native")
        self.assertEqual(native_row["native_message_id"], "message:bad")


if __name__ == "__main__":
    unittest.main()
