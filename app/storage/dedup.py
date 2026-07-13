from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from app.contacts import normalize_contact_name
from app.wechat.ocr import ChatScan, normalize_text


class DedupeStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_events (
                fingerprint TEXT PRIMARY KEY,
                chat_hash TEXT NOT NULL,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "DedupeStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def contains(self, fingerprint: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM processed_events WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone()
        return row is not None

    def mark(self, fingerprint: str, chat_title: str, action: str) -> None:
        chat_hash = hashlib.sha256(
            normalize_contact_name(chat_title).encode("utf-8")
        ).hexdigest()
        self.connection.execute(
            """
            INSERT OR IGNORE INTO processed_events (fingerprint, chat_hash, action)
            VALUES (?, ?, ?)
            """,
            (fingerprint, chat_hash, action),
        )
        self.connection.commit()


def event_fingerprint(scan: ChatScan, context_items: int = 8) -> str:
    latest = scan.latest_incoming
    if latest is None:
        raise ValueError("Cannot fingerprint a chat without a latest incoming message.")
    context = [
        {
            "direction": item.direction,
            "text": normalize_text(item.text),
        }
        for item in scan.conversation_messages[-context_items:]
    ]
    payload = {
        "chat": normalize_contact_name(scan.title),
        "context": context,
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

