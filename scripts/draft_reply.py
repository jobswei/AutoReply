#!/usr/bin/env python3
"""Generate, but never send, a reply draft for the current WeChat chat."""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import (  # noqa: E402
    ConfigurationError,
    ContextConfig,
    LLMConfig,
    OCRConfig,
)
from app.contacts import ContactConfigError, ContactProfiles  # noqa: E402
from app.llm.client import LLMError, OpenAICompatibleClient  # noqa: E402
from app.services.reply_service import (  # noqa: E402
    NoIncomingMessageError,
    create_reply_draft,
)
from app.wechat.capture import (  # noqa: E402
    CaptureError,
    capture_window,
    locate_wechat_window,
)
from app.wechat.ocr import (  # noqa: E402
    ChatScan,
    OCRError,
    scan_chat_image,
    titles_match,
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a terminal-only draft from the current WeChat chat."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="draft from the latest currently visible incoming message (default)",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="wait for a new incoming message and draft when it appears",
    )
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument("--expected-chat", help="refuse to draft if the title differs")
    parser.add_argument(
        "--activate",
        action="store_true",
        help="bring WeChat to the current desktop before the first capture",
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--debounce", type=float, default=2.0)
    return parser.parse_args(argv)


class Scanner:
    def __init__(
        self,
        process_name: str,
        ocr_config: OCRConfig,
        *,
        activate_first: bool,
    ) -> None:
        self.process_name = process_name
        self.ocr_config = ocr_config
        self.activate_first = activate_first
        self._first_scan = True

    def scan(self) -> ChatScan:
        window = locate_wechat_window(
            self.process_name,
            activate=self.activate_first and self._first_scan,
        )
        self._first_scan = False
        with tempfile.TemporaryDirectory(prefix="wechat-draft-") as directory:
            screenshot = capture_window(window, Path(directory) / "wechat.png")
            return scan_chat_image(
                screenshot,
                languages=self.ocr_config.languages,
                min_confidence=self.ocr_config.min_confidence,
            )


def validate_chat(scan: ChatScan, expected_chat: str | None) -> None:
    if not scan.title:
        raise OCRError("The current chat title could not be recognized.")
    if expected_chat and not titles_match(expected_chat, scan.title):
        raise OCRError(
            f"Chat title mismatch: expected {expected_chat!r}, detected {scan.title!r}."
        )


def print_draft(
    scan: ChatScan,
    client: OpenAICompatibleClient,
    profiles: ContactProfiles,
    context_config: ContextConfig,
) -> None:
    profile = profiles.resolve(scan.title)
    draft = create_reply_draft(scan, client, profile, context_config)
    print("\nDetected")
    print(f"  chat: {draft.chat_title}")
    print(f"  prompt profile: {draft.profile_name}")
    print(f"  context messages: {draft.context_message_count}")
    print(f"  incoming: {draft.incoming_text}")
    print("\nDraft (not sent)")
    print(draft.reply_text)


def watch(
    scanner: Scanner,
    client: OpenAICompatibleClient,
    profiles: ContactProfiles,
    context_config: ContextConfig,
    *,
    expected_chat: str | None,
    interval: float,
    debounce: float,
) -> None:
    scan = scanner.scan()
    validate_chat(scan, expected_chat)
    locked_title = expected_chat or scan.title
    latest = scan.latest_incoming
    last_signature = latest.signature if latest else None
    print(f"Watching chat: {scan.title}")
    print("Baseline captured. Waiting for a new incoming text message. Ctrl-C stops.")

    while True:
        time.sleep(max(interval, 0.2))
        scan = scanner.scan()
        validate_chat(scan, locked_title)
        latest = scan.latest_incoming
        if latest is None or latest.signature == last_signature:
            continue

        time.sleep(max(debounce, 0.0))
        settled_scan = scanner.scan()
        validate_chat(settled_scan, locked_title)
        settled_latest = settled_scan.latest_incoming
        if settled_latest is None:
            continue
        if settled_latest.signature == last_signature:
            continue

        print_draft(settled_scan, client, profiles, context_config)
        last_signature = settled_latest.signature
        print("\nWaiting for the next incoming text message...")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        llm_config = LLMConfig.from_env()
        ocr_config = OCRConfig.from_env()
        context_config = ContextConfig.from_env()
        profiles = ContactProfiles.from_env()
        scanner = Scanner(
            args.process_name,
            ocr_config,
            activate_first=args.activate,
        )
        with OpenAICompatibleClient(llm_config) as client:
            if args.watch:
                watch(
                    scanner,
                    client,
                    profiles,
                    context_config,
                    expected_chat=args.expected_chat,
                    interval=args.interval,
                    debounce=args.debounce,
                )
            else:
                scan = scanner.scan()
                validate_chat(scan, args.expected_chat)
                print_draft(scan, client, profiles, context_config)
    except KeyboardInterrupt:
        print("\nStopped. No message was sent.")
        return 0
    except (
        CaptureError,
        ConfigurationError,
        ContactConfigError,
        LLMError,
        NoIncomingMessageError,
        OCRError,
    ) as exc:
        print(f"Draft failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
