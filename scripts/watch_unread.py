#!/usr/bin/env python3
"""Detect unread chats and optionally draft or send whitelisted replies."""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import (  # noqa: E402
    AutomationConfig,
    ConfigurationError,
    ContextConfig,
    LLMConfig,
    OCRConfig,
)
from app.contacts import (  # noqa: E402
    ContactConfigError,
    ContactProfile,
    ContactProfiles,
)
from app.llm.client import LLMError, OpenAICompatibleClient  # noqa: E402
from app.services.reply_service import (  # noqa: E402
    NoIncomingMessageError,
    ReplyDraft,
    create_reply_draft,
)
from app.storage.dedup import DedupeStore, event_fingerprint  # noqa: E402
from app.wechat.capture import (  # noqa: E402
    CaptureError,
    WindowInfo,
    capture_window,
    locate_wechat_window,
)
from app.wechat.input import (  # noqa: E402
    WeChatInputError,
    click_chat_row,
    type_reply,
)
from app.wechat.focus import FocusError, temporarily_activate_process  # noqa: E402
from app.wechat.ocr import (  # noqa: E402
    ChatScan,
    OCRError,
    normalize_text,
    scan_chat_image,
)
from app.wechat.unread import (  # noqa: E402
    UnreadChat,
    UnreadDetectionError,
    detect_unread_chats,
)


Action = Literal["terminal", "draft", "send"]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Watch red unread badges and process only whitelisted chats."
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="continuously process unread chats; without it the command is read-only",
    )
    parser.add_argument(
        "--action",
        choices=("terminal", "draft", "send"),
        default="terminal",
        help="watch action (default: terminal)",
    )
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument(
        "--activate",
        action="store_true",
        help="bring WeChat forward for a one-shot scan; watch mode polls in background",
    )
    parser.add_argument(
        "--background-only",
        action="store_true",
        help=(
            "never activate, click, or type; only terminal-draft new text in "
            "the currently selected whitelisted chat"
        ),
    )
    parser.add_argument("--poll-interval", type=float, default=1.5)
    parser.add_argument(
        "--debounce",
        type=float,
        default=2.0,
        help=(
            "wait this many seconds after detecting incoming text before "
            "drafting, so split messages can settle"
        ),
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=ROOT / "data" / "auto_reply.db",
    )
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="show contact names, incoming text, and drafts in the terminal",
    )
    return parser.parse_args(argv)


def displayed(value: str, show_text: bool) -> str:
    return repr(value) if show_text else f"<redacted:{len(value)} chars>"


def capture_unread(
    process_name: str,
    ocr_config: OCRConfig,
    *,
    activate: bool,
) -> tuple[WindowInfo, tuple[UnreadChat, ...]]:
    window = locate_wechat_window(process_name, activate=activate)
    with tempfile.TemporaryDirectory(prefix="wechat-unread-") as directory:
        screenshot = capture_window(window, Path(directory) / "wechat.png")
        unread = detect_unread_chats(
            screenshot,
            languages=ocr_config.languages,
            min_confidence=ocr_config.min_confidence,
        )
    return window, unread


def capture_chat(window: WindowInfo, ocr_config: OCRConfig) -> ChatScan:
    with tempfile.TemporaryDirectory(prefix="wechat-chat-") as directory:
        screenshot = capture_window(window, Path(directory) / "wechat.png")
        return scan_chat_image(
            screenshot,
            languages=ocr_config.languages,
            min_confidence=ocr_config.min_confidence,
        )


def print_unread_report(
    unread: Sequence[UnreadChat],
    profiles: ContactProfiles,
    *,
    show_text: bool,
) -> None:
    print(f"unread chats detected: {len(unread)}")
    if not unread:
        print("  none")
        return
    for chat in unread:
        profile = profiles.resolve_whitelisted(chat.title)
        whitelist = profile.name if profile else "no"
        auto_send = str(profile.auto_send).lower() if profile else "false"
        print(
            f"  title={displayed(chat.title, show_text)} "
            f"row_y={chat.row_y:.3f} confidence={chat.confidence:.2f} "
            f"whitelist={whitelist} auto_send={auto_send}"
        )


def process_chat(
    window: WindowInfo,
    unread: UnreadChat,
    initial_profile: ContactProfile,
    *,
    process_name: str,
    action: Action,
    show_text: bool,
    ocr_config: OCRConfig,
    context_config: ContextConfig,
    automation_config: AutomationConfig,
    profiles: ContactProfiles,
    client: OpenAICompatibleClient,
    dedupe: DedupeStore,
    debounce_seconds: float,
) -> str | None:
    with temporarily_activate_process(window.owner_pid):
        active_window = locate_wechat_window(process_name, activate=False)
        click_chat_row(active_window, unread.row_y)
        time.sleep(0.25)
    time.sleep(0.55)
    scan = capture_chat(active_window, ocr_config)
    active_profile = profiles.resolve_whitelisted(scan.title)
    if active_profile is None or active_profile.name != initial_profile.name:
        raise OCRError(
            "The opened chat did not match the whitelisted unread row; refusing "
            "to generate or type a reply."
        )
    return process_active_chat(
        active_window,
        scan,
        active_profile,
        process_name=process_name,
        action=action,
        show_text=show_text,
        ocr_config=ocr_config,
        context_config=context_config,
        automation_config=automation_config,
        profiles=profiles,
        client=client,
        dedupe=dedupe,
        debounce_seconds=debounce_seconds,
    )


def process_active_chat(
    window: WindowInfo,
    scan: ChatScan,
    active_profile: ContactProfile,
    *,
    process_name: str,
    action: Action,
    show_text: bool,
    ocr_config: OCRConfig,
    context_config: ContextConfig,
    automation_config: AutomationConfig,
    profiles: ContactProfiles,
    client: OpenAICompatibleClient,
    dedupe: DedupeStore,
    debounce_seconds: float,
) -> str | None:
    if scan.latest_incoming is not None and debounce_seconds > 0:
        time.sleep(debounce_seconds)
        window = locate_wechat_window(process_name, activate=False)
        scan = capture_chat(window, ocr_config)
        settled_profile = profiles.resolve_whitelisted(scan.title)
        if settled_profile is None or settled_profile.name != active_profile.name:
            raise OCRError(
                "The active chat changed while waiting for split messages; "
                "refusing to generate or type a reply."
            )

    if scan.latest_incoming is None:
        print(
            f"skip {displayed(scan.title, show_text)}: newest visible text is not incoming"
        )
        return None

    fingerprint = event_fingerprint(scan)
    if dedupe.contains(fingerprint):
        print(f"skip {displayed(scan.title, show_text)}: event already processed")
        return fingerprint

    if action == "send" and not active_profile.auto_send:
        print(
            f"skip {displayed(scan.title, show_text)}: contact auto_send is false"
        )
        return fingerprint

    draft = create_reply_draft(scan, client, active_profile, context_config)
    print("\nUnread reply candidate")
    print(f"  chat: {displayed(draft.chat_title, show_text)}")
    print(f"  prompt profile: {draft.profile_name}")
    print(f"  context messages: {draft.context_message_count}")
    print(f"  incoming: {displayed(draft.incoming_text, show_text)}")
    print(f"  draft: {displayed(draft.reply_text, show_text)}")

    if action == "terminal":
        dedupe.mark(fingerprint, scan.title, action)
        print("  action: terminal only (not typed or sent)")
        return fingerprint

    if scan.input_text:
        raise WeChatInputError(
            "The input area is not empty; refusing to overwrite an existing draft."
        )

    fresh_window = locate_wechat_window(process_name, activate=False)
    fresh_scan = capture_chat(fresh_window, ocr_config)
    fresh_profile = profiles.resolve_whitelisted(fresh_scan.title)
    if fresh_profile is None or fresh_profile.name != active_profile.name:
        raise WeChatInputError(
            "The active chat changed while generating the draft; refusing to type."
        )
    if fresh_scan.latest_incoming is None:
        raise WeChatInputError(
            "The newest visible text changed while generating; refusing to type."
        )
    if event_fingerprint(fresh_scan) != fingerprint:
        raise WeChatInputError(
            "Conversation content changed while generating; refusing to type an old draft."
        )
    if fresh_scan.input_text:
        raise WeChatInputError(
            "The input area changed while generating; refusing to overwrite it."
        )

    should_send = action == "send"
    with temporarily_activate_process(fresh_window.owner_pid):
        input_window = locate_wechat_window(process_name, activate=False)
        type_reply(
            input_window,
            draft.reply_text,
            send=should_send,
            send_key=automation_config.send_key,
        )
    time.sleep(0.8 if should_send else 0.5)
    try:
        verification = capture_chat(input_window, ocr_config)
        verified = verify_action(verification, draft, action)
    except (CaptureError, OCRError):
        verified = False
    stored_action = action if verified else f"{action}-unverified"
    dedupe.mark(fingerprint, scan.title, stored_action)
    print(f"  action: {action}; verification={str(verified).lower()}")
    if not verified:
        print("  warning: UI result was uncertain; the event will not be retried automatically")
    return fingerprint


def verify_action(scan: ChatScan, draft: ReplyDraft, action: Action) -> bool:
    if action == "draft":
        return roughly_matches(draft.reply_text, scan.input_text)
    if action == "send":
        messages = scan.conversation_messages
        if not messages or messages[-1].direction != "outgoing":
            return False
        outgoing_tail: list[str] = []
        for item in reversed(messages):
            if item.direction != "outgoing":
                break
            outgoing_tail.append(item.text)
        return roughly_matches(draft.reply_text, " ".join(reversed(outgoing_tail)))
    return True


def roughly_matches(expected: str, observed: str) -> bool:
    expected_normalized = normalize_text(expected)
    observed_normalized = normalize_text(observed)
    if not expected_normalized or not observed_normalized:
        return False
    if expected_normalized in observed_normalized or observed_normalized in expected_normalized:
        return True
    return SequenceMatcher(None, expected_normalized, observed_normalized).ratio() >= 0.72


def watch_loop(args: argparse.Namespace, profiles: ContactProfiles) -> None:
    if not profiles.whitelisted:
        raise ContactConfigError(
            "No whitelisted contacts are configured. Add a [contacts.\"name\"] "
            "entry with reply_enabled=true to contacts.toml."
        )
    automation_config = AutomationConfig.from_env()
    if args.background_only and args.action != "terminal":
        raise ConfigurationError(
            "--background-only supports only --action terminal because typing "
            "requires foreground focus."
        )
    if args.debounce < 0:
        raise ConfigurationError("--debounce must not be negative.")
    if args.action == "send" and not automation_config.auto_send_enabled:
        raise ConfigurationError(
            "Send mode requires AUTO_SEND_ENABLED=true in .env."
        )

    llm_config = LLMConfig.from_env()
    ocr_config = OCRConfig.from_env()
    context_config = ContextConfig.from_env()
    reported: set[tuple[str, str]] = set()
    active_baselines: dict[str, str | None] = {}
    if args.background_only:
        print(
            "Strict background mode: only the currently selected whitelisted "
            f"chat is monitored; debounce={args.debounce:.1f}s. "
            "Unread rows are not clicked. Ctrl-C stops."
        )
    else:
        print(
            f"Watching unread chats in the background; action={args.action}; "
            f"debounce={args.debounce:.1f}s. "
            "WeChat is foregrounded only briefly for a required click or input, "
            "then the previous app is restored. Ctrl-C stops."
        )

    with OpenAICompatibleClient(llm_config) as client, DedupeStore(
        args.database
    ) as dedupe:
        while True:
            window, unread_chats = capture_unread(
                args.process_name,
                ocr_config,
                activate=False,
            )
            processed_one = False
            for unread in unread_chats:
                profile = profiles.resolve_whitelisted(unread.title)
                if profile is None:
                    key = (unread.title, "not-whitelisted")
                    if key not in reported:
                        print(
                            f"ignore {displayed(unread.title, args.show_text)}: not whitelisted"
                        )
                        reported.add(key)
                    continue
                if args.background_only:
                    key = (profile.name, "background-only")
                    if key not in reported:
                        print(
                            f"report {displayed(unread.title, args.show_text)}: "
                            "whitelisted unread, not opened in background-only mode"
                        )
                        reported.add(key)
                    continue
                if args.action == "send" and not profile.auto_send:
                    key = (profile.name, "auto-send-disabled")
                    if key not in reported:
                        print(
                            f"ignore {displayed(unread.title, args.show_text)}: "
                            "contact auto_send is false"
                        )
                        reported.add(key)
                    continue

                process_chat(
                    window,
                    unread,
                    profile,
                    process_name=args.process_name,
                    action=args.action,
                    show_text=args.show_text,
                    ocr_config=ocr_config,
                    context_config=context_config,
                    automation_config=automation_config,
                    profiles=profiles,
                    client=client,
                    dedupe=dedupe,
                    debounce_seconds=args.debounce,
                )
                processed_one = True
                break

            if not processed_one:
                active_scan = capture_chat(window, ocr_config)
                active_profile = profiles.resolve_whitelisted(active_scan.title)
                if active_profile is not None:
                    active_fingerprint = (
                        event_fingerprint(active_scan)
                        if active_scan.latest_incoming is not None
                        else None
                    )
                    if active_profile.name not in active_baselines:
                        active_baselines[active_profile.name] = active_fingerprint
                        print(
                            f"baseline current chat: "
                            f"{displayed(active_scan.title, args.show_text)}"
                        )
                    elif active_fingerprint != active_baselines[active_profile.name]:
                        if active_fingerprint is not None:
                            processed_fingerprint = process_active_chat(
                                window,
                                active_scan,
                                active_profile,
                                process_name=args.process_name,
                                action=args.action,
                                show_text=args.show_text,
                                ocr_config=ocr_config,
                                context_config=context_config,
                                automation_config=automation_config,
                                profiles=profiles,
                                client=client,
                                dedupe=dedupe,
                                debounce_seconds=args.debounce,
                            )
                            active_baselines[active_profile.name] = (
                                processed_fingerprint
                            )
                        else:
                            active_baselines[active_profile.name] = active_fingerprint

            time.sleep(0.5 if processed_one else max(args.poll_interval, 0.5))


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        profiles = ContactProfiles.from_env()
        if args.watch:
            watch_loop(args, profiles)
        else:
            ocr_config = OCRConfig.from_env()
            _, unread = capture_unread(
                args.process_name,
                ocr_config,
                activate=args.activate,
            )
            print("WeChat unread scan (read-only)")
            print_unread_report(unread, profiles, show_text=args.show_text)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0
    except (
        CaptureError,
        ConfigurationError,
        ContactConfigError,
        FocusError,
        LLMError,
        NoIncomingMessageError,
        OCRError,
        UnreadDetectionError,
        WeChatInputError,
    ) as exc:
        print(f"Unread watcher failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
