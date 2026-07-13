#!/usr/bin/env python3
"""Safely verify or send one WeChat message to an exact contact name."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path
from typing import Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import AutomationConfig, ConfigurationError  # noqa: E402
from app.sources.wechat_direct import (  # noqa: E402
    _decrypt_database,
    _load_keys,
    _read_contact_messages,
    default_decrypted_root,
    default_key_path,
    discover_db_storage,
)
from app.wechat.capture import CaptureError, locate_wechat_window  # noqa: E402
from app.wechat.focus import FocusError, temporarily_activate_process  # noqa: E402
from app.wechat.input import (  # noqa: E402
    WeChatInputError,
    press_send,
    select_chat_by_search,
    type_reply,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contact", required=True, help="exact WeChat chat title")
    parser.add_argument("--message", required=True, help="message text")
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument(
        "--send",
        action="store_true",
        help="type and send after route verification; otherwise only verify the route",
    )
    parser.add_argument("--show-text", action="store_true")
    return parser.parse_args(argv)


def displayed(value: str, show_text: bool) -> str:
    return repr(value) if show_text else f"<redacted:{len(value)} chars>"


def prepare_contact(contact_name: str) -> tuple[str, Path, str]:
    keys = _load_keys(default_key_path())
    storage = discover_db_storage()
    decrypted = default_decrypted_root()
    contact_db = _decrypt_database(
        storage, decrypted, "contact/contact.db", keys
    )
    connection = sqlite3.connect(f"file:{contact_db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            """
            SELECT username, remark, nick_name, alias FROM contact
            WHERE username = ? OR remark = ? OR nick_name = ? OR alias = ?
            UNION ALL
            SELECT username, remark, nick_name, alias FROM stranger
            WHERE username = ? OR remark = ? OR nick_name = ? OR alias = ?
            """,
            (contact_name,) * 8,
        ).fetchall()
    finally:
        connection.close()
    unique = {str(row[0]): row for row in rows if row[0]}
    if len(unique) != 1:
        raise ValueError(
            f"Expected exactly one native WeChat contact named {contact_name!r}; "
            f"found {len(unique)}."
        )
    username, row = next(iter(unique.items()))
    display_name = str(row[1] or row[2] or row[3] or username)

    session_db = _decrypt_database(
        storage, decrypted, "session/session.db", keys
    )
    connection = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True)
    try:
        draft = connection.execute(
            "SELECT draft_data FROM SessionDraft WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        connection.close()
    if draft is not None and draft[0]:
        raise ValueError("The target conversation has an unsent draft; refusing to overwrite it.")

    message_relative = next(
        (
            name
            for name in sorted(keys)
            if name.startswith("message/message_") and name.endswith(".db")
        ),
        None,
    )
    if message_relative is None:
        raise ValueError("No native WeChat message database key is available.")
    return username, storage, message_relative


def native_messages(
    username: str,
    storage: Path,
    message_relative: str,
) -> tuple[object, ...]:
    keys = _load_keys(default_key_path())
    message_db = _decrypt_database(
        storage,
        default_decrypted_root(),
        message_relative,
        keys,
    )
    return tuple(_read_contact_messages(message_db, message_relative, username))


def target_has_draft(username: str, storage: Path) -> bool:
    keys = _load_keys(default_key_path())
    session_db = _decrypt_database(
        storage,
        default_decrypted_root(),
        "session/session.db",
        keys,
    )
    connection = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT draft_data FROM SessionDraft WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        connection.close()
    return row is not None and bool(row[0])


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    contact = args.contact.strip()
    message = args.message.strip()
    if not contact:
        print("Contact name must not be empty.", file=sys.stderr)
        return 2
    if not message:
        print("Message must not be empty.", file=sys.stderr)
        return 2

    try:
        automation = AutomationConfig.from_env()
        if len(message) > automation.max_reply_chars:
            raise ConfigurationError(
                f"Message exceeds AUTO_SEND_MAX_REPLY_CHARS={automation.max_reply_chars}."
            )
        username, storage, message_relative = prepare_contact(contact)
        before = native_messages(username, storage, message_relative)
        if not args.send:
            print("Native WeChat contact route verified; nothing was typed or sent.")
            print(f"  contact: {displayed(contact, args.show_text)}")
            print(f"  username: {displayed(username, args.show_text)}")
            print(f"  readable messages: {len(before)}")
            return 0

        window = locate_wechat_window(args.process_name, activate=False)
        with temporarily_activate_process(window.owner_pid):
            active_window = locate_wechat_window(args.process_name, activate=False)
            select_chat_by_search(active_window, contact)
            time.sleep(1.8)
            type_reply(
                active_window,
                message,
                send=False,
                send_key=automation.send_key,
            )

        draft_verified = False
        for _ in range(12):
            time.sleep(0.5)
            if target_has_draft(username, storage):
                draft_verified = True
                break
        if not draft_verified:
            raise ValueError(
                "Typed text was not recorded as the target conversation draft; "
                "the send key was not pressed."
            )

        window = locate_wechat_window(args.process_name, activate=False)
        with temporarily_activate_process(window.owner_pid):
            active_window = locate_wechat_window(args.process_name, activate=False)
            press_send(active_window, send_key=automation.send_key)

        before_ids = {item.native_message_id for item in before}
        verified = False
        for _ in range(12):
            time.sleep(0.5)
            after = native_messages(username, storage, message_relative)
            additions = [
                item
                for item in after
                if item.native_message_id not in before_ids
                and item.role == "assistant"
                and item.content == message
            ]
            if additions:
                verified = True
                break
    except (
        CaptureError,
        ConfigurationError,
        FocusError,
        OSError,
        sqlite3.Error,
        ValueError,
        WeChatInputError,
    ) as exc:
        print(f"WeChat message send failed: {exc}", file=sys.stderr)
        return 1

    print("WeChat message send attempted.")
    print(f"  contact: {displayed(contact, args.show_text)}")
    print(f"  message: {displayed(message, args.show_text)}")
    print(f"  username: {displayed(username, args.show_text)}")
    print(f"  verified from native database: {str(verified).lower()}")
    return 0 if verified else 3


if __name__ == "__main__":
    raise SystemExit(main())
