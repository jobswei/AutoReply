from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

import zstandard

from app.sources.wechat_direct import _read_contact_messages, probe_wechat_history_source


class WeChatDirectHistoryTests(unittest.TestCase):
    def test_probe_accepts_readable_sqlite_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            connection = sqlite3.connect(path)
            try:
                connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
                connection.commit()
            finally:
                connection.close()

            status = probe_wechat_history_source(path)

        self.assertTrue(status.available)
        self.assertIn("可读取 SQLite", status.reason)

    def test_probe_rejects_non_sqlite_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message_0.db"
            path.write_bytes(b"not sqlite")

            status = probe_wechat_history_source(path)

        self.assertFalse(status.available)
        self.assertIn("不是普通 SQLite", status.reason)

    def test_reads_bidirectional_text_and_zstd_content(self) -> None:
        username = "wxid_alice"
        table = f"Msg_{hashlib.md5(username.encode()).hexdigest()}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message_0.db"
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)"
            )
            connection.execute(
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (7, ?, 1)",
                (username,),
            )
            connection.execute(
                f"""
                CREATE TABLE [{table}] (
                    local_id INTEGER PRIMARY KEY,
                    local_type INTEGER,
                    real_sender_id INTEGER,
                    create_time INTEGER,
                    message_content
                )
                """
            )
            connection.executemany(
                f"INSERT INTO [{table}] VALUES (?, 1, ?, ?, ?)",
                (
                    (1, 7, 100, "对方消息"),
                    (
                        2,
                        12,
                        101,
                        zstandard.ZstdCompressor().compress("我的回复".encode()),
                    ),
                ),
            )
            connection.commit()
            connection.close()

            messages = _read_contact_messages(
                path, "message/message_0.db", username
            )

        self.assertEqual(
            [(message.role, message.content) for message in messages],
            [("user", "对方消息"), ("assistant", "我的回复")],
        )


if __name__ == "__main__":
    unittest.main()
