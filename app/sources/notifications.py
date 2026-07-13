from __future__ import annotations

import plistlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


WECHAT_BUNDLE_ID = "com.tencent.xinwechat"
MESSAGE_CATEGORY = "reply_message"
APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


class NotificationSourceError(RuntimeError):
    """Raised when Notification Center cannot provide WeChat events."""


@dataclass(frozen=True)
class NotificationMessage:
    record_id: int
    unique_id: str
    chat_id: str
    title: str
    body: str
    delivered_at: datetime
    category: str


class MacOSNotificationSource:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def check_access(self) -> None:
        with closing(self._connect()) as connection:
            self._wechat_app_id(connection)

    def latest_record_id(self) -> int:
        with closing(self._connect()) as connection:
            app_id = self._wechat_app_id(connection)
            row = connection.execute(
                "SELECT COALESCE(MAX(rec_id), 0) FROM record WHERE app_id = ?",
                (app_id,),
            ).fetchone()
        return int(row[0])

    def messages_after(self, record_id: int) -> tuple[NotificationMessage, ...]:
        with closing(self._connect()) as connection:
            app_id = self._wechat_app_id(connection)
            rows = connection.execute(
                """
                SELECT rec_id, data, delivered_date
                FROM record
                WHERE app_id = ? AND rec_id > ?
                ORDER BY rec_id
                """,
                (app_id, record_id),
            ).fetchall()
        messages: list[NotificationMessage] = []
        for row in rows:
            message = parse_notification_record(*row)
            if message.category == MESSAGE_CATEGORY and message.body:
                messages.append(message)
        return tuple(messages)

    def recent_messages(self, limit: int = 20) -> tuple[NotificationMessage, ...]:
        if limit < 1:
            return ()
        with closing(self._connect()) as connection:
            app_id = self._wechat_app_id(connection)
            rows = connection.execute(
                """
                SELECT rec_id, data, delivered_date
                FROM record
                WHERE app_id = ?
                ORDER BY rec_id DESC
                LIMIT ?
                """,
                (app_id, limit),
            ).fetchall()
        messages = [parse_notification_record(*row) for row in reversed(rows)]
        return tuple(
            message
            for message in messages
            if message.category == MESSAGE_CATEGORY and message.body
        )

    def _connect(self) -> sqlite3.Connection:
        if not self.database_path.is_file():
            raise NotificationSourceError(
                f"Notification database does not exist: {self.database_path}"
            )
        try:
            connection = sqlite3.connect(
                f"file:{self.database_path}?mode=ro",
                uri=True,
                timeout=2.0,
            )
            connection.execute("PRAGMA query_only = ON")
            return connection
        except (OSError, sqlite3.Error) as exc:
            raise NotificationSourceError(
                "Could not open Notification Center. Run this process from an "
                "application with Full Disk Access."
            ) from exc

    @staticmethod
    def _wechat_app_id(connection: sqlite3.Connection) -> int:
        try:
            row = connection.execute(
                "SELECT app_id FROM app WHERE lower(identifier) = ? LIMIT 1",
                (WECHAT_BUNDLE_ID,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise NotificationSourceError(
                "Notification database schema is not supported."
            ) from exc
        if row is None:
            raise NotificationSourceError(
                "No WeChat notification registration was found."
            )
        return int(row[0])


def parse_notification_record(
    record_id: int,
    data: bytes,
    delivered_date: float | None,
) -> NotificationMessage:
    try:
        payload = plistlib.loads(data)
        request = payload["req"]
        user_data = decode_keyed_archive_dictionary(request["usda"])
    except (KeyError, TypeError, ValueError, plistlib.InvalidFileException) as exc:
        raise NotificationSourceError(
            f"Could not decode notification record {record_id}."
        ) from exc

    raw_date = delivered_date if delivered_date is not None else payload.get("date", 0)
    return NotificationMessage(
        record_id=int(record_id),
        unique_id=str(user_data.get("unique_id", "")),
        chat_id=str(user_data.get("chatname", "")),
        title=str(request.get("titl", "")).strip(),
        body=str(request.get("body", "")).strip(),
        delivered_at=APPLE_EPOCH + timedelta(seconds=float(raw_date or 0)),
        category=str(request.get("cate", "")),
    )


def decode_keyed_archive_dictionary(data: bytes) -> dict[str, Any]:
    archive = plistlib.loads(data)
    objects = archive["$objects"]
    root_reference = archive["$top"]["root"]
    root = objects[_uid_index(root_reference)]
    keys = root.get("NS.keys", [])
    values = root.get("NS.objects", [])
    if len(keys) != len(values):
        raise ValueError("NSKeyedArchive dictionary has mismatched keys and values")
    return {
        str(objects[_uid_index(key_reference)]): objects[_uid_index(value_reference)]
        for key_reference, value_reference in zip(keys, values)
    }


def _uid_index(value: Any) -> int:
    if not isinstance(value, plistlib.UID):
        raise ValueError("Expected an NSKeyedArchive UID reference")
    return int(value.data)
