from __future__ import annotations

import hashlib
import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import zstandard

from app.sources.wechat_direct import (
    _copy_database_snapshot,
    _decrypt_database,
    _read_contact_messages,
    probe_wechat_history_source,
)


class WeChatDirectHistoryTests(unittest.TestCase):
    def test_decrypt_failure_uses_isolated_snapshot_and_verified_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = root / "db_storage"
            output = root / "decrypted"
            source = storage / "message" / "message_0.db"
            cached = output / "message" / "message_0.db"
            source.parent.mkdir(parents=True)
            cached.parent.mkdir(parents=True)
            source.write_bytes(b"encrypted source")
            connection = sqlite3.connect(cached)
            connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
            connection.commit()
            connection.close()
            failed_export = Mock(
                returncode=1,
                stderr="database disk image is malformed",
                stdout="",
            )

            with (
                patch(
                    "app.sources.wechat_direct._sqlcipher_path",
                    return_value="/fake/sqlcipher",
                ),
                patch(
                    "app.sources.wechat_direct.subprocess.run",
                    return_value=failed_export,
                ) as run,
            ):
                with redirect_stdout(io.StringIO()):
                    first = _decrypt_database(
                        storage,
                        output,
                        "message/message_0.db",
                        {"message/message_0.db": "0" * 64},
                    )
                    second = _decrypt_database(
                        storage,
                        output,
                        "message/message_0.db",
                        {"message/message_0.db": "0" * 64},
                    )

        self.assertEqual(first, cached)
        self.assertEqual(second, cached)
        run.assert_called_once()
        command = run.call_args.args[0]
        sqlcipher_source = Path(command[-1])
        self.assertEqual(sqlcipher_source.name, source.name)
        self.assertNotEqual(sqlcipher_source, source)
        self.assertFalse(sqlcipher_source.exists())

    def test_copies_native_database_and_wal_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "native" / "message_1.db"
            source.parent.mkdir()
            source.write_bytes(b"database")
            Path(f"{source}-wal").write_bytes(b"wal")
            Path(f"{source}-shm").write_bytes(b"shm")
            snapshot_dir = root / "snapshot"
            snapshot_dir.mkdir()

            snapshot = _copy_database_snapshot(
                source,
                snapshot_dir / source.name,
            )

            self.assertEqual(snapshot.read_bytes(), b"database")
            self.assertEqual(Path(f"{snapshot}-wal").read_bytes(), b"wal")
            self.assertEqual(Path(f"{snapshot}-shm").read_bytes(), b"shm")

    def test_missing_rotated_source_reuses_last_verified_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "decrypted"
            cached = output / "message" / "message_0.db"
            cached.parent.mkdir(parents=True)
            connection = sqlite3.connect(cached)
            connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
            connection.commit()
            connection.close()

            output_text = io.StringIO()
            with redirect_stdout(output_text):
                result = _decrypt_database(
                    root / "db_storage",
                    output,
                    "message/message_0.db",
                    {"message/message_0.db": "0" * 64},
                )
                _decrypt_database(
                    root / "db_storage",
                    output,
                    "message/message_0.db",
                    {"message/message_0.db": "0" * 64},
                )

        self.assertEqual(result, cached)
        self.assertEqual(output_text.getvalue().count("继续使用最后一次有效缓存"), 1)

    def test_decrypt_failure_without_cache_still_raises(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = root / "db_storage"
            source = storage / "message" / "message_0.db"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"encrypted source")
            failed_export = Mock(
                returncode=1,
                stderr="database disk image is malformed",
                stdout="",
            )

            with (
                patch(
                    "app.sources.wechat_direct._sqlcipher_path",
                    return_value="/fake/sqlcipher",
                ),
                patch(
                    "app.sources.wechat_direct.subprocess.run",
                    return_value=failed_export,
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "malformed"):
                    _decrypt_database(
                        storage,
                        root / "decrypted",
                        "message/message_0.db",
                        {"message/message_0.db": "0" * 64},
                    )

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
