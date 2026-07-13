from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence

from app.llm.client import ChatMessage


MessageRole = Literal["user", "assistant"]
MessageType = Literal["text", "voice"]
TranscriptionStatus = Literal["not-applicable", "pending", "failed", "completed"]


@dataclass(frozen=True)
class StoredChatMessage:
    role: MessageRole
    content: str
    delivered_at: str | None = None
    draft_content: str | None = None
    actual_content: str | None = None


@dataclass(frozen=True)
class NativeChatMessage:
    role: MessageRole
    content: str
    native_message_id: str
    created_at: str
    sender_username: str
    message_type: MessageType = "text"
    transcription_status: TranscriptionStatus = "not-applicable"
    transcript_source: str | None = None
    voice_duration_ms: int | None = None


class ConversationStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self._ensure_schema()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "ConversationStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def record_llm_interaction(
        self,
        *,
        profile_name: str,
        chat_id: str,
        chat_title: str,
        action: str,
        model: str,
        notification_record_ids: Sequence[int],
        notification_fingerprints: Sequence[str],
        request_payload: dict[str, Any],
        response_text: str | None = None,
        error: str | None = None,
    ) -> int:
        messages = request_payload.get("messages", [])
        cursor = self.connection.execute(
            """
            INSERT INTO llm_interactions (
                profile_name,
                chat_id,
                chat_title,
                action,
                model,
                notification_record_ids,
                notification_fingerprints,
                request_messages,
                request_payload,
                response_text,
                error
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_name,
                chat_id,
                chat_title,
                action,
                model,
                json.dumps(list(notification_record_ids), ensure_ascii=False),
                json.dumps(list(notification_fingerprints), ensure_ascii=False),
                json.dumps(messages, ensure_ascii=False),
                json.dumps(request_payload, ensure_ascii=False),
                response_text,
                error,
            ),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def record_chat_messages(
        self,
        *,
        profile_name: str,
        chat_id: str,
        chat_title: str,
        source: str,
        interaction_id: int | None,
        messages: Iterable[StoredChatMessage],
    ) -> None:
        rows = [
            (
                profile_name,
                chat_id,
                chat_title,
                message.role,
                message.content,
                message.draft_content,
                message.actual_content,
                source,
                message.delivered_at,
                interaction_id,
            )
            for message in messages
        ]
        if not rows:
            return
        self.connection.executemany(
            """
            INSERT INTO contact_messages (
                profile_name,
                chat_id,
                chat_title,
                role,
                content,
                draft_content,
                actual_content,
                source,
                delivered_at,
                interaction_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.connection.commit()

    def update_actual_reply(self, message_id: int, actual_reply: str) -> None:
        row = self.connection.execute(
            "SELECT role FROM contact_messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown message id: {message_id}")
        if row["role"] != "assistant":
            raise ValueError("Only assistant draft messages can store actual replies.")
        normalized = actual_reply.strip()
        self.connection.execute(
            """
            UPDATE contact_messages
            SET actual_content = ?,
                actual_updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (normalized or None, message_id),
        )
        self.connection.commit()

    def recent_messages(self, profile_name: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT *
            FROM (
                SELECT id, profile_name, chat_id, chat_title, role, content,
                       draft_content, actual_content, actual_updated_at, source,
                       delivered_at, interaction_id, created_at,
                       native_message_id, native_created_at, sender_username,
                       message_type, transcription_status, transcript_source,
                       voice_duration_ms,
                       COALESCE(
                           julianday(native_created_at),
                           julianday(delivered_at),
                           julianday(created_at)
                       ) AS sort_time
                FROM contact_messages
                WHERE profile_name = ?
                ORDER BY sort_time DESC, id DESC
                LIMIT ?
            )
            ORDER BY sort_time ASC, id ASC
            """,
            (profile_name, limit),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def native_user_message_ids(self, profile_name: str) -> set[str]:
        rows = self.connection.execute(
            """
            SELECT native_message_id
            FROM contact_messages
            WHERE profile_name = ?
              AND role = 'user'
              AND native_message_id IS NOT NULL
            """,
            (profile_name,),
        ).fetchall()
        return {str(row["native_message_id"]) for row in rows}

    def native_user_messages(self, profile_name: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT id, profile_name, chat_id, chat_title, role, content,
                   source, delivered_at, interaction_id, created_at,
                   native_message_id, native_created_at, sender_username,
                   message_type, transcription_status, transcript_source,
                   voice_duration_ms,
                   COALESCE(
                       julianday(native_created_at),
                       julianday(delivered_at),
                       julianday(created_at)
                   ) AS sort_time
            FROM contact_messages
            WHERE profile_name = ?
              AND role = 'user'
              AND native_message_id IS NOT NULL
              AND (message_type != 'voice' OR transcription_status = 'completed')
            ORDER BY sort_time ASC, id ASC
            """,
            (profile_name,),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def sync_native_messages(
        self,
        *,
        profile_name: str,
        chat_id: str,
        chat_title: str,
        messages: Iterable[NativeChatMessage],
    ) -> tuple[int, int]:
        inserted = 0
        matched = 0
        for message in messages:
            existing = self.connection.execute(
                """
                SELECT id, transcription_status FROM contact_messages
                WHERE profile_name = ? AND native_message_id = ?
                """,
                (profile_name, message.native_message_id),
            ).fetchone()
            if existing is not None:
                if (
                    message.message_type == "voice"
                    and message.transcription_status == "completed"
                    and existing["transcription_status"] != "completed"
                ):
                    self.connection.execute(
                        """
                        UPDATE contact_messages
                        SET content = ?,
                            transcription_status = 'completed',
                            transcript_source = ?,
                            voice_duration_ms = ?,
                            native_created_at = ?,
                            sender_username = ?,
                            chat_id = ?
                        WHERE id = ?
                        """,
                        (
                            message.content,
                            message.transcript_source,
                            message.voice_duration_ms,
                            message.created_at,
                            message.sender_username,
                            chat_id,
                            existing["id"],
                        ),
                    )
                elif (
                    message.message_type == "voice"
                    and existing["transcription_status"] != "completed"
                ):
                    self.connection.execute(
                        """
                        UPDATE contact_messages
                        SET transcription_status = ?,
                            voice_duration_ms = COALESCE(?, voice_duration_ms),
                            native_created_at = ?,
                            sender_username = ?,
                            chat_id = ?
                        WHERE id = ?
                        """,
                        (
                            message.transcription_status,
                            message.voice_duration_ms,
                            message.created_at,
                            message.sender_username,
                            chat_id,
                            existing["id"],
                        ),
                    )
                continue
            candidate_id = (
                self._native_match_candidate(profile_name, message)
                if message.message_type == "text"
                else None
            )
            if candidate_id is not None:
                if message.role == "assistant":
                    self.connection.execute(
                        """
                        UPDATE contact_messages
                        SET actual_content = ?,
                            actual_updated_at = CURRENT_TIMESTAMP,
                            native_message_id = ?,
                            native_created_at = ?,
                            sender_username = ?,
                            chat_id = ?
                        WHERE id = ?
                        """,
                        (
                            message.content,
                            message.native_message_id,
                            message.created_at,
                            message.sender_username,
                            chat_id,
                            candidate_id,
                        ),
                    )
                else:
                    self.connection.execute(
                        """
                        UPDATE contact_messages
                        SET native_message_id = ?,
                            native_created_at = ?,
                            sender_username = ?,
                            chat_id = ?
                        WHERE id = ?
                        """,
                        (
                            message.native_message_id,
                            message.created_at,
                            message.sender_username,
                            chat_id,
                            candidate_id,
                        ),
                    )
                matched += 1
                continue
            self.connection.execute(
                """
                INSERT INTO contact_messages (
                    profile_name, chat_id, chat_title, role, content,
                    draft_content, actual_content, source, delivered_at,
                    native_message_id, native_created_at, sender_username,
                    message_type, transcription_status, transcript_source,
                    voice_duration_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'wechat-native', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile_name,
                    chat_id,
                    chat_title,
                    message.role,
                    message.content,
                    None,
                    message.content if message.role == "assistant" else None,
                    message.created_at,
                    message.native_message_id,
                    message.created_at,
                    message.sender_username,
                    message.message_type,
                    message.transcription_status,
                    message.transcript_source,
                    message.voice_duration_ms,
                ),
            )
            inserted += 1
        self.connection.commit()
        return inserted, matched

    def _native_match_candidate(
        self,
        profile_name: str,
        message: NativeChatMessage,
    ) -> int | None:
        if message.role != "user":
            return None
        rows = self.connection.execute(
            """
            SELECT id, delivered_at, created_at
            FROM contact_messages
            WHERE profile_name = ?
              AND role = 'user'
              AND content = ?
              AND native_message_id IS NULL
              AND source != 'wechat-native'
            ORDER BY id DESC
            LIMIT 40
            """,
            (profile_name, message.content),
        ).fetchall()
        maximum_seconds = 10 * 60
        native_time = _parse_stored_time(message.created_at)
        if native_time is None:
            return None
        best: tuple[float, int] | None = None
        for row in rows:
            stored_time = _parse_stored_time(
                row["delivered_at"]
            ) or _parse_stored_time(row["created_at"])
            if stored_time is None:
                continue
            distance = abs((native_time - stored_time).total_seconds())
            if distance > maximum_seconds:
                continue
            candidate = (distance, int(row["id"]))
            if best is None or candidate < best:
                best = candidate
        return best[1] if best is not None else None

    def recent_interactions(
        self,
        profile_name: str,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT id, profile_name, chat_id, chat_title, action, model,
                   notification_record_ids, notification_fingerprints,
                   request_messages, request_payload, response_text, error,
                   created_at
            FROM llm_interactions
            WHERE profile_name = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (profile_name, limit),
        ).fetchall()
        interactions: list[dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            item["request_messages_raw"] = item.get("request_messages")
            item["request_payload_raw"] = item.get("request_payload")
            for key in (
                "notification_record_ids",
                "notification_fingerprints",
                "request_messages",
                "request_payload",
            ):
                item[key] = _json_value(item.get(key))
            interactions.append(item)
        return interactions

    def recent_context_messages(
        self,
        profile_name: str,
        limit: int,
    ) -> tuple[ChatMessage, ...]:
        if limit < 1:
            return ()
        rows = self.connection.execute(
            """
            SELECT *
            FROM (
                SELECT id, role, content, draft_content, actual_content, source,
                       message_type, transcription_status,
                       COALESCE(
                           julianday(native_created_at),
                           julianday(delivered_at),
                           julianday(created_at)
                       ) AS sort_time
                FROM contact_messages
                WHERE profile_name = ?
                  AND (
                      message_type != 'voice'
                      OR transcription_status = 'completed'
                  )
                ORDER BY sort_time DESC, id DESC
                LIMIT ?
            )
            ORDER BY sort_time ASC, id ASC
            """,
            (profile_name, limit),
        ).fetchall()
        messages: list[ChatMessage] = []
        has_native_history = self._has_native_history(profile_name)
        for row in rows:
            if row["role"] == "user":
                if (
                    row["message_type"] == "voice"
                    and row["transcription_status"] != "completed"
                ):
                    continue
                content = str(row["content"] or "")
                if not content:
                    continue
                if row["message_type"] == "voice":
                    content = f"[语音消息转文字] {content}"
                messages.append(ChatMessage("user", content))
            elif row["role"] == "assistant":
                if has_native_history and row["source"] != "wechat-native":
                    continue
                assistant_content = (
                    row["actual_content"]
                    or row["draft_content"]
                    or row["content"]
                )
                if assistant_content:
                    if row["message_type"] == "voice":
                        assistant_content = (
                            f"[我发送的语音消息转文字] {assistant_content}"
                        )
                    messages.append(ChatMessage("assistant", assistant_content))
        return tuple(messages)

    def contact_counts(self) -> dict[str, dict[str, int]]:
        rows = self.connection.execute(
            """
            SELECT profile_name,
                   COUNT(*) AS messages,
                   COUNT(DISTINCT interaction_id) AS interactions
            FROM contact_messages
            GROUP BY profile_name
            """
        ).fetchall()
        return {
            str(row["profile_name"]): {
                "messages": int(row["messages"]),
                "interactions": int(row["interactions"]),
            }
            for row in rows
        }

    def _ensure_schema(self) -> None:
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_interactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_name TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                chat_title TEXT NOT NULL,
                action TEXT NOT NULL,
                model TEXT NOT NULL,
                notification_record_ids TEXT NOT NULL,
                notification_fingerprints TEXT NOT NULL,
                request_messages TEXT NOT NULL,
                request_payload TEXT NOT NULL,
                response_text TEXT,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS contact_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_name TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                chat_title TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                draft_content TEXT,
                actual_content TEXT,
                actual_updated_at TEXT,
                source TEXT NOT NULL,
                delivered_at TEXT,
                interaction_id INTEGER REFERENCES llm_interactions(id),
                native_message_id TEXT,
                native_created_at TEXT,
                sender_username TEXT,
                message_type TEXT NOT NULL DEFAULT 'text',
                transcription_status TEXT NOT NULL DEFAULT 'not-applicable',
                transcript_source TEXT,
                voice_duration_ms INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self._ensure_contact_message_columns()
        self.connection.execute(
            """
            UPDATE contact_messages
            SET draft_content = NULL
            WHERE role = 'assistant'
              AND source = 'wechat-native'
            """
        )
        self.connection.execute(
            """
            UPDATE contact_messages
            SET draft_content = content
            WHERE role = 'assistant'
              AND source != 'wechat-native'
              AND (draft_content IS NULL OR draft_content = '')
            """
        )
        self._repair_impossible_native_assistant_matches()
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_contact_messages_profile_created
            ON contact_messages(profile_name, created_at)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_llm_interactions_profile_created
            ON llm_interactions(profile_name, created_at)
            """
        )
        self.connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_contact_messages_native
            ON contact_messages(profile_name, native_message_id)
            WHERE native_message_id IS NOT NULL
            """
        )
        self.connection.commit()

    def _ensure_contact_message_columns(self) -> None:
        rows = self.connection.execute("PRAGMA table_info(contact_messages)").fetchall()
        columns = {str(row["name"]) for row in rows}
        migrations = {
            "draft_content": "ALTER TABLE contact_messages ADD COLUMN draft_content TEXT",
            "actual_content": "ALTER TABLE contact_messages ADD COLUMN actual_content TEXT",
            "actual_updated_at": "ALTER TABLE contact_messages ADD COLUMN actual_updated_at TEXT",
            "native_message_id": "ALTER TABLE contact_messages ADD COLUMN native_message_id TEXT",
            "native_created_at": "ALTER TABLE contact_messages ADD COLUMN native_created_at TEXT",
            "sender_username": "ALTER TABLE contact_messages ADD COLUMN sender_username TEXT",
            "message_type": "ALTER TABLE contact_messages ADD COLUMN message_type TEXT NOT NULL DEFAULT 'text'",
            "transcription_status": "ALTER TABLE contact_messages ADD COLUMN transcription_status TEXT NOT NULL DEFAULT 'not-applicable'",
            "transcript_source": "ALTER TABLE contact_messages ADD COLUMN transcript_source TEXT",
            "voice_duration_ms": "ALTER TABLE contact_messages ADD COLUMN voice_duration_ms INTEGER",
        }
        for column, statement in migrations.items():
            if column not in columns:
                self.connection.execute(statement)

    def _has_native_history(self, profile_name: str) -> bool:
        row = self.connection.execute(
            """
            SELECT 1
            FROM contact_messages
            WHERE profile_name = ?
              AND source = 'wechat-native'
            LIMIT 1
            """,
            (profile_name,),
        ).fetchone()
        return row is not None

    def _repair_impossible_native_assistant_matches(self) -> None:
        rows = self.connection.execute(
            """
            SELECT id,
                   profile_name,
                   chat_id,
                   chat_title,
                   actual_content,
                   native_message_id,
                   native_created_at,
                   sender_username
            FROM contact_messages
            WHERE role = 'assistant'
              AND source LIKE 'notification-%'
              AND native_message_id IS NOT NULL
              AND native_created_at IS NOT NULL
            """
        ).fetchall()
        for row in rows:
            self.connection.execute(
                """
                UPDATE contact_messages
                SET actual_content = NULL,
                    actual_updated_at = NULL,
                    native_message_id = NULL,
                    native_created_at = NULL,
                    sender_username = NULL
                WHERE id = ?
                """,
                (row["id"],),
            )
            actual_content = row["actual_content"]
            if not actual_content:
                continue
            self.connection.execute(
                """
                INSERT OR IGNORE INTO contact_messages (
                    profile_name,
                    chat_id,
                    chat_title,
                    role,
                    content,
                    draft_content,
                    actual_content,
                    source,
                    delivered_at,
                    interaction_id,
                    native_message_id,
                    native_created_at,
                    sender_username
                )
                VALUES (?, ?, ?, 'assistant', ?, NULL, ?, 'wechat-native',
                        ?, NULL, ?, ?, ?)
                """,
                (
                    row["profile_name"],
                    row["chat_id"],
                    row["chat_title"],
                    actual_content,
                    actual_content,
                    row["native_created_at"],
                    row["native_message_id"],
                    row["native_created_at"],
                    row["sender_username"],
                ),
            )


def chat_messages_from_payload(payload: dict[str, Any]) -> tuple[ChatMessage, ...]:
    messages = payload.get("messages", [])
    if not isinstance(messages, list):
        return ()
    result: list[ChatMessage] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            result.append(ChatMessage(role, content))
    return tuple(result)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _json_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _parse_stored_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    candidate = value.rsplit("..", 1)[-1]
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
