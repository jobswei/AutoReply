from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import zstandard

from app.contacts import ContactProfile, normalize_contact_name
from app.config import VoiceTranscriptionConfig
from app.storage.conversation import ConversationStore, NativeChatMessage
from app.wechat.voice import (
    MacOSSpeechTranscriber,
    VoiceTranscriptionError,
    extract_wechat_voice_transcript,
)


_SUCCESSFUL_DECRYPT_SIGNATURES: dict[str, tuple[int, int]] = {}
_FAILED_DECRYPT_SIGNATURES: dict[str, tuple[int, int]] = {}
_MISSING_SOURCE_CACHE_PATHS: set[str] = set()
_REPORTED_MEDIA_ERRORS: set[str] = set()
_REPORTED_VOICE_TRANSCRIPTION_ERRORS: set[str] = set()


class VoiceTranscriber(Protocol):
    def transcribe_silk(self, voice_data: bytes) -> str: ...


@dataclass(frozen=True)
class WeChatHistoryStatus:
    configured_path: str
    candidates: tuple[str, ...]
    available: bool
    reason: str

    def to_payload(self) -> dict[str, object]:
        return {
            "configured_path": self.configured_path,
            "candidates": list(self.candidates),
            "available": self.available,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class WeChatSyncResult:
    profile_name: str
    username: str
    scanned: int
    inserted: int
    matched: int

    def to_payload(self) -> dict[str, object]:
        return {
            "profile_name": self.profile_name,
            "username": self.username,
            "scanned": self.scanned,
            "inserted": self.inserted,
            "matched": self.matched,
        }


def default_xwechat_files_root() -> Path:
    return (
        Path.home()
        / "Library"
        / "Containers"
        / "com.tencent.xinWeChat"
        / "Data"
        / "Documents"
        / "xwechat_files"
    )


def discover_message_databases(root: Path | None = None) -> tuple[Path, ...]:
    base = root or default_xwechat_files_root()
    if not base.exists():
        return ()
    return tuple(
        sorted(
            path
            for path in base.glob("*/db_storage/message/message_*.db")
            if path.name.startswith("message_")
        )
    )


def probe_wechat_history_source(path: Path | None = None) -> WeChatHistoryStatus:
    configured = path or _configured_history_path()
    if configured is not None:
        candidates = (configured,)
    else:
        candidates = discover_message_databases()

    if not candidates:
        return WeChatHistoryStatus(
            configured_path=str(configured or ""),
            candidates=(),
            available=False,
            reason="未找到微信消息数据库候选文件。",
        )

    if configured is None:
        key_path = default_key_path()
        sqlcipher = _sqlcipher_path()
        if key_path.is_file() and sqlcipher is not None:
            try:
                keys = _load_keys(key_path)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                return WeChatHistoryStatus(
                    configured_path="",
                    candidates=tuple(str(item) for item in candidates),
                    available=False,
                    reason=f"微信数据库密钥文件不可用：{exc}",
                )
            message_keys = [
                name for name in keys if re.fullmatch(r"message/message_\d+\.db", name)
            ]
            if message_keys:
                return WeChatHistoryStatus(
                    configured_path=str(key_path),
                    candidates=tuple(str(item) for item in candidates),
                    available=True,
                    reason=f"已获取微信原生数据库密钥，可读取 {len(message_keys)} 个消息库。",
                )

    reasons: list[str] = []
    for candidate in candidates:
        ok, reason = _can_open_sqlite(candidate)
        if ok:
            return WeChatHistoryStatus(
                configured_path=str(configured or ""),
                candidates=tuple(str(item) for item in candidates),
                available=True,
                reason=f"可读取 SQLite 历史库：{candidate}",
            )
        reasons.append(f"{candidate}: {reason}")

    return WeChatHistoryStatus(
        configured_path=str(configured or ""),
        candidates=tuple(str(item) for item in candidates),
        available=False,
        reason=(
            "微信消息库不是普通 SQLite，当前不可直接读取；通常是加密/封装数据库。"
            "需要配置一个可读取的微信历史导出库或已解密库。"
        ),
    )


def _configured_history_path() -> Path | None:
    raw_value = os.getenv("WECHAT_HISTORY_DB_PATH", "").strip()
    return Path(raw_value).expanduser() if raw_value else None


def default_key_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "wechat_keys.json"


def default_decrypted_root() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "wechat_decrypted"


def discover_db_storage(root: Path | None = None) -> Path:
    base = root or default_xwechat_files_root()
    candidates = [
        path for path in base.glob("wxid_*/db_storage") if path.is_dir()
    ]
    if not candidates:
        raise FileNotFoundError(f"未找到微信 db_storage：{base}")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def sync_profile_history(
    profile: ContactProfile,
    store: ConversationStore,
    *,
    key_path: Path | None = None,
    decrypted_root: Path | None = None,
    voice_config: VoiceTranscriptionConfig | None = None,
    voice_transcriber: VoiceTranscriber | None = None,
) -> WeChatSyncResult:
    keys = _load_keys(key_path or default_key_path())
    db_storage = discover_db_storage()
    output_root = decrypted_root or default_decrypted_root()
    contact_db = _decrypt_database(
        db_storage,
        output_root,
        "contact/contact.db",
        keys,
    )
    username = _resolve_profile_username(contact_db, profile)
    message_paths = sorted(
        name for name in keys if re.fullmatch(r"message/message_\d+\.db", name)
    )
    resolved_voice_config = voice_config or VoiceTranscriptionConfig.from_env()
    media_paths: list[Path] = []
    if resolved_voice_config.enabled:
        for name in sorted(keys):
            if not re.fullmatch(r"message/media_\d+\.db", name):
                continue
            try:
                media_paths.append(
                    _decrypt_database(db_storage, output_root, name, keys)
                )
            except (OSError, RuntimeError, ValueError) as exc:
                detail = f"{name}: {exc}"
                if detail not in _REPORTED_MEDIA_ERRORS:
                    print(f"微信语音媒体库暂不可用，继续同步文本消息：{detail}")
                    _REPORTED_MEDIA_ERRORS.add(detail)
    resolved_voice_transcriber = voice_transcriber
    if resolved_voice_transcriber is None and resolved_voice_config.enabled:
        resolved_voice_transcriber = _default_voice_transcriber(resolved_voice_config)
    native_messages: list[NativeChatMessage] = []
    for relative_path in message_paths:
        message_db = _decrypt_database(
            db_storage,
            output_root,
            relative_path,
            keys,
        )
        native_messages.extend(
            _read_contact_messages(
                message_db,
                relative_path,
                username,
                media_databases=tuple(media_paths),
                voice_config=resolved_voice_config,
                voice_transcriber=resolved_voice_transcriber,
            )
        )
    native_messages.sort(key=lambda item: (item.created_at, item.native_message_id))
    inserted, matched = store.sync_native_messages(
        profile_name=profile.name,
        chat_id=username,
        chat_title=profile.name,
        messages=native_messages,
    )
    return WeChatSyncResult(
        profile_name=profile.name,
        username=username,
        scanned=len(native_messages),
        inserted=inserted,
        matched=matched,
    )


def _load_keys(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("微信数据库密钥文件格式错误")
    keys = {
        str(name): str(value)
        for name, value in data.items()
        if isinstance(name, str)
        and isinstance(value, str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", value)
    }
    if not keys:
        raise ValueError("微信数据库密钥文件为空")
    return keys


def _sqlcipher_path() -> str | None:
    preferred = Path("/opt/homebrew/opt/sqlcipher/bin/sqlcipher")
    if preferred.is_file():
        return str(preferred)
    return shutil.which("sqlcipher")


def _decrypt_database(
    db_storage: Path,
    output_root: Path,
    relative_path: str,
    keys: dict[str, str],
) -> Path:
    key = keys.get(relative_path)
    if key is None:
        raise ValueError(f"缺少微信数据库密钥：{relative_path}")
    sqlcipher = _sqlcipher_path()
    if sqlcipher is None:
        raise RuntimeError("未安装 sqlcipher")
    source = db_storage / relative_path
    destination = output_root / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.parent.chmod(0o700)
    if not source.is_file():
        if _is_readable_sqlite(destination):
            source_key = str(source.resolve())
            if source_key not in _MISSING_SOURCE_CACHE_PATHS:
                print(
                    f"微信数据库已轮换或暂时不存在 {relative_path}，"
                    "继续使用最后一次有效缓存"
                )
                _MISSING_SOURCE_CACHE_PATHS.add(source_key)
            return destination
        raise FileNotFoundError(f"微信数据库不存在：{source}")
    _MISSING_SOURCE_CACHE_PATHS.discard(str(source.resolve()))
    lock_path = destination.with_name(f".{destination.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        lock_path.chmod(0o600)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        signature = _source_signature(source)
        source_key = str(source.resolve())
        if (
            _SUCCESSFUL_DECRYPT_SIGNATURES.get(source_key) == signature
            and _is_readable_sqlite(destination)
        ):
            return destination
        if (
            _FAILED_DECRYPT_SIGNATURES.get(source_key) == signature
            and _is_readable_sqlite(destination)
        ):
            return destination

        descriptor, temporary_name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        temporary.unlink()
        escaped_path = str(temporary.resolve()).replace("'", "''")
        commands = (
            f'PRAGMA key = "x\'{key}\'";\n'
            "PRAGMA cipher_page_size = 4096;\n"
            f"ATTACH DATABASE '{escaped_path}' AS plaintext KEY '';\n"
            "SELECT sqlcipher_export('plaintext');\n"
            "DETACH DATABASE plaintext;\n"
        )
        try:
            with tempfile.TemporaryDirectory(
                dir=destination.parent,
                prefix=f".{source.name}.source-",
            ) as snapshot_directory:
                snapshot = _copy_database_snapshot(
                    source,
                    Path(snapshot_directory) / source.name,
                )
                result = subprocess.run(
                    [
                        sqlcipher,
                        "-batch",
                        "-bail",
                        str(snapshot),
                    ],
                    input=commands,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
            detail = result.stderr.strip() or result.stdout.strip() or "empty output"
            failed = (
                result.returncode != 0
                or "Error" in result.stderr
                or not temporary.is_file()
                or temporary.stat().st_size == 0
                or not _is_readable_sqlite(temporary)
            )
        except (OSError, subprocess.SubprocessError) as exc:
            detail = str(exc)
            failed = True
        if failed:
            temporary.unlink(missing_ok=True)
            if _is_readable_sqlite(destination):
                _FAILED_DECRYPT_SIGNATURES[source_key] = signature
                print(
                    f"微信数据库刷新失败 {relative_path}，继续使用最后一次有效缓存："
                    f"{detail[:200]}"
                )
                return destination
            raise RuntimeError(f"解密微信数据库失败 {relative_path}：{detail[:300]}")

        temporary.chmod(0o600)
        temporary.replace(destination)
        destination.chmod(0o600)
        _SUCCESSFUL_DECRYPT_SIGNATURES[source_key] = signature
        _FAILED_DECRYPT_SIGNATURES.pop(source_key, None)
        return destination


def _copy_database_snapshot(source: Path, destination: Path) -> Path:
    source_files = (
        source,
        Path(f"{source}-wal"),
        Path(f"{source}-shm"),
    )
    for _ in range(3):
        before = _snapshot_signatures(source_files)
        if before[0] is None:
            raise FileNotFoundError(f"微信数据库不存在：{source}")
        for source_file in source_files:
            (destination.parent / source_file.name).unlink(missing_ok=True)
        try:
            for source_file, signature in zip(source_files, before):
                if signature is None:
                    continue
                copied = destination.parent / source_file.name
                with source_file.open("rb") as reader, copied.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                copied.chmod(0o600)
        except OSError:
            continue
        if before == _snapshot_signatures(source_files):
            return destination
    raise RuntimeError(f"微信数据库正在持续变化，无法取得一致的只读快照：{source}")


def _snapshot_signatures(
    paths: tuple[Path, ...],
) -> tuple[tuple[int, int] | None, ...]:
    signatures: list[tuple[int, int] | None] = []
    for path in paths:
        try:
            signatures.append(_source_signature(path))
        except FileNotFoundError:
            signatures.append(None)
    return tuple(signatures)


def _source_signature(path: Path) -> tuple[int, int]:
    status = path.stat()
    return status.st_mtime_ns, status.st_size


def _is_readable_sqlite(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return True


def _resolve_profile_username(contact_db: Path, profile: ContactProfile) -> str:
    candidates = {
        value
        for value in (profile.name, *profile.aliases, profile.send_name)
        if value
    }
    connection = sqlite3.connect(f"file:{contact_db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            """
            SELECT username, alias, remark, nick_name FROM contact
            UNION ALL
            SELECT username, alias, remark, nick_name FROM stranger
            """
        ).fetchall()
    finally:
        connection.close()
    for candidate in candidates:
        for username, alias, remark, nick_name in rows:
            if candidate in (username, alias, remark, nick_name):
                return str(username)
    normalized = {normalize_contact_name(value) for value in candidates}
    for username, alias, remark, nick_name in rows:
        values = (username, alias, remark, nick_name)
        if any(
            isinstance(value, str) and normalize_contact_name(value) in normalized
            for value in values
        ):
            return str(username)
    raise ValueError(f"微信联系人中找不到配置联系人：{profile.name}")


def _read_contact_messages(
    message_db: Path,
    relative_path: str,
    username: str,
    *,
    media_databases: tuple[Path, ...] = (),
    voice_config: VoiceTranscriptionConfig | None = None,
    voice_transcriber: VoiceTranscriber | None = None,
) -> list[NativeChatMessage]:
    table = f"Msg_{hashlib.md5(username.encode('utf-8')).hexdigest()}"
    connection = sqlite3.connect(f"file:{message_db}?mode=ro", uri=True)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return []
        contact_row = connection.execute(
            "SELECT rowid FROM Name2Id WHERE user_name = ?",
            (username,),
        ).fetchone()
        if contact_row is None:
            return []
        contact_sender_id = int(contact_row[0])
        columns = {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info([{table}])")
        }
        server_id_column = "server_id" if "server_id" in columns else "0"
        packed_info_column = (
            "packed_info_data" if "packed_info_data" in columns else "NULL"
        )
        rows = connection.execute(
            f"""
            SELECT local_id, {server_id_column}, real_sender_id, create_time,
                   local_type, message_content, {packed_info_column}
            FROM [{table}]
            WHERE local_type IN (1, 34)
            ORDER BY create_time ASC, local_id ASC
            """
        ).fetchall()
    finally:
        connection.close()

    messages: list[NativeChatMessage] = []
    resolved_voice_config = voice_config or VoiceTranscriptionConfig(enabled=False)
    for (
        local_id,
        server_id,
        sender_id,
        create_time,
        local_type,
        raw_content,
        packed_info,
    ) in rows:
        message_type = "text"
        transcription_status = "not-applicable"
        transcript_source: str | None = None
        voice_duration_ms: int | None = None
        if int(local_type) == 1:
            content = _decode_text_content(raw_content)
            if not content:
                continue
        else:
            message_type = "voice"
            voice_duration_ms = _voice_duration_ms(raw_content)
            content = extract_wechat_voice_transcript(packed_info)
            if content:
                transcription_status = "completed"
                transcript_source = "wechat"
            elif (
                resolved_voice_config.enabled
                and voice_transcriber is not None
                and _voice_is_recent(
                    int(create_time), resolved_voice_config.max_age_seconds
                )
            ):
                voice_data = _read_voice_data(
                    media_databases,
                    username=username,
                    local_id=int(local_id),
                    server_id=int(server_id or 0),
                    create_time=int(create_time),
                )
                if voice_data:
                    try:
                        content = voice_transcriber.transcribe_silk(voice_data)
                    except VoiceTranscriptionError as exc:
                        transcription_status = "failed"
                        detail = str(exc)
                        if detail not in _REPORTED_VOICE_TRANSCRIPTION_ERRORS:
                            print(f"微信语音转写暂不可用：{detail}")
                            _REPORTED_VOICE_TRANSCRIPTION_ERRORS.add(detail)
                    else:
                        transcription_status = "completed"
                        transcript_source = "macos-speech"
                else:
                    transcription_status = "pending"
            else:
                transcription_status = "pending"
        messages.append(
            NativeChatMessage(
                role="user" if int(sender_id) == contact_sender_id else "assistant",
                content=content,
                native_message_id=f"{relative_path}:{table}:{int(local_id)}",
                created_at=datetime.fromtimestamp(
                    int(create_time), timezone.utc
                ).isoformat(),
                sender_username=username if int(sender_id) == contact_sender_id else "self",
                message_type=message_type,
                transcription_status=transcription_status,
                transcript_source=transcript_source,
                voice_duration_ms=voice_duration_ms,
            )
        )
    return messages


@lru_cache(maxsize=4)
def _default_voice_transcriber(
    config: VoiceTranscriptionConfig,
) -> MacOSSpeechTranscriber:
    return MacOSSpeechTranscriber(config)


def _voice_is_recent(create_time: int, max_age_seconds: float) -> bool:
    if max_age_seconds <= 0:
        return False
    age_seconds = time.time() - create_time
    return -60 <= age_seconds <= max_age_seconds


def _voice_duration_ms(raw_content: object) -> int | None:
    content = _decode_text_content(raw_content)
    if not content.startswith("<"):
        return None
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return None
    voice = root.find("voicemsg")
    if voice is None:
        return None
    try:
        duration = int(voice.attrib.get("voicelength", ""))
    except ValueError:
        return None
    return duration if duration >= 0 else None


def _read_voice_data(
    media_databases: tuple[Path, ...],
    *,
    username: str,
    local_id: int,
    server_id: int,
    create_time: int,
) -> bytes:
    for media_database in media_databases:
        connection = sqlite3.connect(
            f"file:{media_database}?mode=ro", uri=True
        )
        try:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='VoiceInfo'"
            ).fetchone()
            if exists is None:
                continue
            contact = connection.execute(
                "SELECT rowid FROM Name2Id WHERE user_name = ?", (username,)
            ).fetchone()
            if contact is None:
                continue
            rows = connection.execute(
                """
                SELECT voice_data
                FROM VoiceInfo
                WHERE chat_name_id = ?
                  AND (
                      (local_id = ? AND create_time = ?)
                      OR (? != 0 AND svr_id = ?)
                  )
                ORDER BY CAST(data_index AS INTEGER), data_index
                """,
                (int(contact[0]), local_id, create_time, server_id, server_id),
            ).fetchall()
        finally:
            connection.close()
        data = b"".join(bytes(row[0]) for row in rows if row[0])
        if data:
            return data
    return b""


def _decode_text_content(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bytes):
        try:
            return zstandard.ZstdDecompressor().decompress(value).decode("utf-8").strip()
        except (zstandard.ZstdError, UnicodeDecodeError):
            return ""
    return ""


def _can_open_sqlite(path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, "文件不存在"
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return False, str(exc)
    return True, "ok"
