#!/usr/bin/env python3
"""Inspect WeChat notifications without screenshots or OCR."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ConfigurationError, NotificationConfig  # noqa: E402
from app.sources.notifications import (  # noqa: E402
    MacOSNotificationSource,
    NotificationSourceError,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read recent WeChat message previews from Notification Center."
    )
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="show local chat IDs, titles, and message previews",
    )
    return parser.parse_args(argv)


def displayed(value: str, show_text: bool) -> str:
    return repr(value) if show_text else f"<redacted:{len(value)} chars>"


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = NotificationConfig.from_env()
        source = MacOSNotificationSource(config.database_path)
        source.check_access()
        messages = source.recent_messages(max(args.limit, 1))
    except (ConfigurationError, NotificationSourceError) as exc:
        print(f"Notification probe failed: {exc}", file=sys.stderr)
        return 1

    print("WeChat Notification Center probe (no OCR)")
    print(f"database: {config.database_path}")
    print(f"messages returned: {len(messages)}")
    print(f"distinct chats: {len({message.chat_id for message in messages})}")
    for message in messages:
        print(
            f"  record={message.record_id} "
            f"time={message.delivered_at.isoformat()} "
            f"chat_id={displayed(message.chat_id, args.show_text)} "
            f"title={displayed(message.title, args.show_text)} "
            f"body={displayed(message.body, args.show_text)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

