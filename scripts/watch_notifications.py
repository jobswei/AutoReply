#!/usr/bin/env python3
"""Draft or safely send replies from background WeChat notifications."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import (  # noqa: E402
    AutomationConfig,
    ConfigurationError,
    ContextConfig,
    LLMConfig,
    NotificationConfig,
    OCRConfig,
)
from app.contacts import (  # noqa: E402
    ContactConfigError,
    ContactProfile,
    ContactProfiles,
)
from app.llm.client import ChatMessage, LLMError, OpenAICompatibleClient  # noqa: E402
from app.services.notification_context import (  # noqa: E402
    initialize_notification_histories,
    resolve_notification_profile,
)
from app.services.reply_format import prepare_reply_messages_for_send  # noqa: E402
from app.services.send_policy import (  # noqa: E402
    AutoSendGuard,
    AutoSendGuardError,
)
from app.sources.notifications import (  # noqa: E402
    MacOSNotificationSource,
    NotificationMessage,
    NotificationSourceError,
)
from app.sources.wechat_direct import WeChatSyncResult, sync_profile_history  # noqa: E402
from app.storage.dedup import DedupeStore  # noqa: E402
from app.storage.conversation import (  # noqa: E402
    ConversationStore,
    StoredChatMessage,
)
from app.wechat.sender import (  # noqa: E402
    WeChatSendError,
    WeChatUISender,
)


Action = Literal["terminal", "send"]
HistorySync = Callable[[ContactProfile, ConversationStore], object]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Watch WeChat messages from the configured background source. "
            "Reading never uses OCR or activates WeChat; UI sending follows "
            "AUTO_SEND_ENABLED unless --action is provided."
        )
    )
    parser.add_argument("--watch", action="store_true")
    parser.add_argument(
        "--action",
        choices=("terminal", "send"),
        default=None,
        help=(
            "override the configured action; by default AUTO_SEND_ENABLED=true "
            "uses send, otherwise terminal"
        ),
    )
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument(
        "--replay-last",
        type=int,
        default=0,
        help="process the latest N stored notifications before watching",
    )
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="show chat IDs, incoming previews, and generated drafts",
    )
    parser.add_argument(
        "--history-messages",
        type=int,
        help=(
            "override NOTIFICATION_HISTORY_MESSAGES for this run; history is "
            "loaded only for whitelisted chats"
        ),
    )
    parser.add_argument(
        "--report-ignored",
        action="store_true",
        help="report non-whitelisted notifications without showing message text",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=ROOT / "data" / "notification_dedupe.db",
    )
    parser.add_argument(
        "--history-database",
        type=Path,
        default=ROOT / "data" / "auto_reply.db",
        help="stores per-contact chat history and LLM request payloads",
    )
    parser.add_argument(
        "--reply-wait",
        type=float,
        help=(
            "override NOTIFICATION_REPLY_WAIT_SECONDS for this run; messages "
            "from the same chat are batched until this idle period passes"
        ),
    )
    return parser.parse_args(argv)


def configured_action() -> Action:
    value = os.getenv("AUTO_SEND_ENABLED", "false").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return "send"
    if value in ("0", "false", "no", "off"):
        return "terminal"
    raise ConfigurationError("AUTO_SEND_ENABLED must be true or false.")


def displayed(value: str, show_text: bool) -> str:
    return repr(value) if show_text else f"<redacted:{len(value)} chars>"


def notification_fingerprint(
    message: NotificationMessage,
    source_name: str = "notification",
) -> str:
    identity = message.unique_id or f"record:{message.record_id}"
    return hashlib.sha256(f"{source_name}:{identity}".encode("utf-8")).hexdigest()


def bounded_history(
    history: Sequence[ChatMessage],
    config: ContextConfig,
) -> tuple[ChatMessage, ...]:
    selected: list[ChatMessage] = []
    remaining = config.max_chars
    for message in reversed(history[-config.max_messages :]):
        if remaining <= 0:
            break
        content = message.content
        if len(content) > remaining:
            content = "…" if remaining == 1 else f"…{content[-(remaining - 1):]}"
        selected.append(ChatMessage(message.role, content))
        remaining -= len(content)
    return tuple(reversed(selected))


@dataclass
class PendingNotificationBatch:
    profile: ContactProfile
    messages: list[NotificationMessage] = field(default_factory=list)
    fingerprints: set[str] = field(default_factory=set)
    last_received_at: float = 0.0


class NotificationBatcher:
    def __init__(
        self,
        *,
        reply_wait_seconds: float,
        profiles: ContactProfiles,
        histories: dict[str, deque[ChatMessage]],
        context_config: ContextConfig,
        client: OpenAICompatibleClient,
        dedupe: DedupeStore,
        show_text: bool,
        report_ignored: bool,
        action: Action,
        send_guard: AutoSendGuard | None,
        sender: WeChatUISender | None,
        conversation_store: ConversationStore | None = None,
        history_sync: HistorySync | None = None,
        event_source: str = "notification",
        record_user_message: bool = True,
        append_incoming_to_context: bool = True,
    ) -> None:
        self.reply_wait_seconds = max(reply_wait_seconds, 0.0)
        self.profiles = profiles
        self.histories = histories
        self.context_config = context_config
        self.client = client
        self.dedupe = dedupe
        self.show_text = show_text
        self.report_ignored = report_ignored
        self.action = action
        self.send_guard = send_guard
        self.sender = sender
        self.conversation_store = conversation_store
        self.history_sync = history_sync
        self.event_source = event_source
        self.record_user_message = record_user_message
        self.append_incoming_to_context = append_incoming_to_context
        self._pending: dict[str, PendingNotificationBatch] = {}

    def enqueue(
        self,
        message: NotificationMessage,
        *,
        now: float | None = None,
    ) -> None:
        profile = resolve_notification_profile(self.profiles, message)
        if profile is None:
            if self.report_ignored:
                print("Ignored one non-whitelisted notification.")
            return

        fingerprint = notification_fingerprint(message, self.event_source)
        if self.dedupe.contains(fingerprint):
            return

        timestamp = time.monotonic() if now is None else now
        batch = self._pending.get(message.chat_id)
        if batch is None:
            batch = PendingNotificationBatch(profile=profile)
            self._pending[message.chat_id] = batch
        elif fingerprint in batch.fingerprints:
            return
        else:
            batch.profile = profile

        batch.messages.append(message)
        batch.fingerprints.add(fingerprint)
        batch.last_received_at = timestamp

    def flush_ready(self, *, now: float | None = None) -> None:
        timestamp = time.monotonic() if now is None else now
        ready_chat_ids = [
            chat_id
            for chat_id, batch in self._pending.items()
            if timestamp - batch.last_received_at >= self.reply_wait_seconds
        ]
        for chat_id in ready_chat_ids:
            self._flush_chat(chat_id)

    def flush_all(self) -> None:
        for chat_id in list(self._pending):
            self._flush_chat(chat_id)

    def _flush_chat(self, chat_id: str) -> None:
        batch = self._pending.pop(chat_id)
        try:
            process_message_batch(
                tuple(batch.messages),
                profile=batch.profile,
                histories=self.histories,
                context_config=self.context_config,
                client=self.client,
                dedupe=self.dedupe,
                show_text=self.show_text,
                action=self.action,
                send_guard=self.send_guard,
                sender=self.sender,
                conversation_store=self.conversation_store,
                history_sync=self.history_sync,
                event_source=self.event_source,
                record_user_message=self.record_user_message,
                append_incoming_to_context=self.append_incoming_to_context,
            )
        except LLMError as exc:
            print(
                "LLM draft failed for "
                f"profile={displayed(batch.profile.name, self.show_text)}; "
                f"watcher continuing: {exc}"
            )


def process_message_batch(
    messages: Sequence[NotificationMessage],
    *,
    profile: ContactProfile,
    histories: dict[str, deque[ChatMessage]],
    context_config: ContextConfig,
    client: OpenAICompatibleClient,
    dedupe: DedupeStore,
    show_text: bool,
    action: Action = "terminal",
    send_guard: AutoSendGuard | None = None,
    sender: WeChatUISender | None = None,
    conversation_store: ConversationStore | None = None,
    history_sync: HistorySync | None = None,
    event_source: str = "notification",
    record_user_message: bool = True,
    append_incoming_to_context: bool = True,
) -> tuple[str, ...]:
    fresh_messages: list[NotificationMessage] = []
    fingerprints: list[str] = []
    for message in messages:
        fingerprint = notification_fingerprint(message, event_source)
        if dedupe.contains(fingerprint):
            continue
        fresh_messages.append(message)
        fingerprints.append(fingerprint)

    if not fresh_messages:
        return ()

    latest_message = fresh_messages[-1]
    if action == "send":
        if send_guard is None or sender is None:
            raise ConfigurationError("Send action is missing its safety components.")

    incoming_text = "\n".join(message.body for message in fresh_messages)
    history = histories.setdefault(
        latest_message.chat_id,
        deque(maxlen=max(context_config.max_messages * 2, 3)),
    )
    stored_context: tuple[ChatMessage, ...] = ()
    if conversation_store is not None:
        if history_sync is not None:
            try:
                history_sync(profile, conversation_store)
            except Exception as exc:
                print(f"WeChat native history sync skipped: {exc}")
        stored_context = conversation_store.recent_context_messages(
            profile.name,
            max(context_config.max_messages * 2, 3),
        )
        if stored_context:
            history.clear()
            history.extend(stored_context)
    if append_incoming_to_context or not stored_context:
        history.append(ChatMessage("user", incoming_text))
    context = bounded_history(tuple(history), context_config)
    request_payload: dict[str, object] | None = None
    interaction_id: int | None = None
    try:
        if conversation_store is not None and hasattr(client, "build_payload"):
            request_payload = client.build_payload(
                latest_message.title,
                context,
                profile.system_prompt,
            )
            draft = client.draft_reply_from_payload(request_payload)
        else:
            draft = client.draft_reply(
                latest_message.title,
                context,
                profile.system_prompt,
            )
    except LLMError as exc:
        if conversation_store is not None and request_payload is not None:
            interaction_id = conversation_store.record_llm_interaction(
                profile_name=profile.name,
                chat_id=latest_message.chat_id,
                chat_title=latest_message.title,
                action=action,
                model=str(request_payload.get("model", "")),
                notification_record_ids=[
                    message.record_id for message in fresh_messages
                ],
                notification_fingerprints=fingerprints,
                request_payload=request_payload,
                error=str(exc),
            )
            error_messages = (
                (
                    StoredChatMessage(
                        "user",
                        incoming_text,
                        latest_message.delivered_at.isoformat(),
                    ),
                )
                if record_user_message
                else ()
            )
            if error_messages:
                conversation_store.record_chat_messages(
                    profile_name=profile.name,
                    chat_id=latest_message.chat_id,
                    chat_title=latest_message.title,
                    source=f"{event_source}-{action}-llm-error",
                    interaction_id=interaction_id,
                    messages=error_messages,
                )
        raise
    if len(fresh_messages) == 1:
        delivered_time = latest_message.delivered_at.isoformat()
    else:
        delivered_time = (
            f"{fresh_messages[0].delivered_at.isoformat()}.."
            f"{latest_message.delivered_at.isoformat()}"
        )

    if conversation_store is not None and request_payload is not None:
        interaction_id = conversation_store.record_llm_interaction(
            profile_name=profile.name,
            chat_id=latest_message.chat_id,
            chat_title=latest_message.title,
            action=action,
            model=str(request_payload.get("model", "")),
            notification_record_ids=[message.record_id for message in fresh_messages],
            notification_fingerprints=fingerprints,
            request_payload=request_payload,
            response_text=draft,
        )

    def record_draft_node(source: str, actual_reply: str | None = None) -> None:
        if conversation_store is None or interaction_id is None:
            return
        stored_messages: list[StoredChatMessage] = []
        if record_user_message:
            stored_messages.append(
                StoredChatMessage(
                    "user",
                    incoming_text,
                    latest_message.delivered_at.isoformat(),
                )
            )
        stored_messages.append(
            StoredChatMessage(
                "assistant",
                draft,
                draft_content=draft,
                actual_content=actual_reply,
            )
        )
        conversation_store.record_chat_messages(
            profile_name=profile.name,
            chat_id=latest_message.chat_id,
            chat_title=latest_message.title,
            source=source,
            interaction_id=interaction_id,
            messages=stored_messages,
        )

    print(f"\nBackground {event_source} draft")
    print(f"  time: {delivered_time}")
    print(f"  chat_id: {displayed(latest_message.chat_id, show_text)}")
    print(f"  title: {displayed(latest_message.title, show_text)}")
    print(f"  prompt profile: {profile.name}")
    print(f"  context messages: {len(context)}")
    print(f"  batched incoming: {len(fresh_messages)}")
    print(f"  incoming: {displayed(incoming_text, show_text)}")
    print(f"  draft: {displayed(draft, show_text)}")

    if action == "terminal":
        record_draft_node(f"{event_source}-terminal-draft")
        for message, fingerprint in zip(fresh_messages, fingerprints):
            dedupe.mark(fingerprint, message.chat_id, f"{event_source}-terminal")
        print("  action: terminal only (WeChat was not activated)")
        return tuple(fingerprints)

    assert send_guard is not None
    assert sender is not None
    try:
        send_guard.validate_event(latest_message, profile)
        safe_messages = tuple(
            send_guard.validate_reply(message)
            for message in prepare_reply_messages_for_send(
                draft,
                split_messages=send_guard.config.split_messages,
                separators=send_guard.config.split_separators,
            )
        )
        if not safe_messages:
            raise AutoSendGuardError("model returned an empty reply")
        assert profile.send_name is not None
        results = sender.send_replies(profile.send_name, safe_messages)
    except AutoSendGuardError as exc:
        record_draft_node(f"{event_source}-send-aborted")
        for message, fingerprint in zip(fresh_messages, fingerprints):
            dedupe.mark(fingerprint, message.chat_id, f"{event_source}-send-aborted")
        print(f"  action: send aborted before UI input ({exc})")
        return tuple(fingerprints)
    except WeChatSendError as exc:
        if exc.uncertain:
            send_guard.record_attempt(latest_message.chat_id)
            record_draft_node(f"{event_source}-send-unverified")
            for message, fingerprint in zip(fresh_messages, fingerprints):
                dedupe.mark(
                    fingerprint,
                    message.chat_id,
                    f"{event_source}-send-unverified",
                )
        print(f"  action: send aborted ({exc})")
        if exc.uncertain:
            print("  warning: input may have changed; this event will not be retried")
            return tuple(fingerprints)
        return ()

    send_guard.record_attempt(latest_message.chat_id)
    verified = all(result.verified for result in results)
    stored_action = (
        f"{event_source}-send"
        if verified
        else f"{event_source}-send-unverified"
    )
    actual_reply = "\n".join(safe_messages) if verified else None
    record_draft_node(stored_action, actual_reply=actual_reply)
    if actual_reply is not None:
        history.append(ChatMessage("assistant", actual_reply))
    for message, fingerprint in zip(fresh_messages, fingerprints):
        dedupe.mark(fingerprint, message.chat_id, stored_action)
    print(
        "  action: send; "
        f"messages={len(safe_messages)}; verification={str(verified).lower()}"
    )
    if not verified:
        print("  warning: send result was uncertain; this event will not be retried")
    return tuple(fingerprints)


def process_message(
    message: NotificationMessage,
    *,
    profiles: ContactProfiles,
    histories: dict[str, deque[ChatMessage]],
    context_config: ContextConfig,
    client: OpenAICompatibleClient,
    dedupe: DedupeStore,
    show_text: bool,
    report_ignored: bool = False,
    action: Action = "terminal",
    send_guard: AutoSendGuard | None = None,
    sender: WeChatUISender | None = None,
    conversation_store: ConversationStore | None = None,
    history_sync: HistorySync | None = None,
    event_source: str = "notification",
    record_user_message: bool = True,
    append_incoming_to_context: bool = True,
) -> None:
    profile = resolve_notification_profile(profiles, message)
    if profile is None:
        if report_ignored:
            print("Ignored one non-whitelisted notification.")
        return

    process_message_batch(
        (message,),
        profile=profile,
        histories=histories,
        context_config=context_config,
        client=client,
        dedupe=dedupe,
        show_text=show_text,
        action=action,
        send_guard=send_guard,
        sender=sender,
        conversation_store=conversation_store,
        history_sync=history_sync,
        event_source=event_source,
        record_user_message=record_user_message,
        append_incoming_to_context=append_incoming_to_context,
    )


class WeChatHistoryMessageSource:
    def __init__(
        self,
        *,
        profiles: ContactProfiles,
        store: ConversationStore,
        show_text: bool,
        on_native_chat_id: Callable[[str, str], None] | None = None,
    ) -> None:
        self.profiles = tuple(profiles.whitelisted)
        self.store = store
        self.show_text = show_text
        self.on_native_chat_id = on_native_chat_id
        self._seen_ids: dict[str, set[str]] = {}
        self._last_errors: dict[str, str] = {}
        self._native_chat_ids: dict[str, str] = {}

    def initialize(self) -> dict[str, int]:
        initialized_counts: dict[str, int] = {}
        successful_syncs = 0
        for profile in self.profiles:
            if self._sync_profile(profile):
                successful_syncs += 1
            seen = self.store.native_user_message_ids(profile.name)
            self._seen_ids[profile.name] = set(seen)
            initialized_counts[profile.name] = len(seen)
        if successful_syncs == 0:
            raise ConfigurationError(
                "WeChat history source could not sync any whitelisted contact."
            )
        return initialized_counts

    def native_chat_id(self, profile_name: str) -> str | None:
        return self._native_chat_ids.get(profile_name)

    def latest_messages(self, limit: int) -> tuple[NotificationMessage, ...]:
        if limit <= 0:
            return ()
        messages: list[NotificationMessage] = []
        for profile in self.profiles:
            for row in self.store.native_user_messages(profile.name):
                message = _native_row_to_message(profile, row)
                if message is not None:
                    messages.append(message)
        messages.sort(key=lambda message: (message.delivered_at, message.unique_id))
        return tuple(messages[-limit:])

    def messages_after_sync(self) -> tuple[NotificationMessage, ...]:
        messages: list[NotificationMessage] = []
        for profile in self.profiles:
            if not self._sync_profile(profile):
                continue
            seen = self._seen_ids.setdefault(profile.name, set())
            for row in self.store.native_user_messages(profile.name):
                native_message_id = row.get("native_message_id")
                if not native_message_id:
                    continue
                native_id = str(native_message_id)
                if native_id in seen:
                    continue
                seen.add(native_id)
                message = _native_row_to_message(profile, row)
                if message is not None:
                    messages.append(message)
        messages.sort(key=lambda message: (message.delivered_at, message.unique_id))
        return tuple(messages)

    def _sync_profile(self, profile: ContactProfile) -> bool:
        try:
            result = sync_profile_history(profile, self.store)
            self._register_native_chat_id(profile, result)
        except Exception as exc:
            error = str(exc)
            if self._last_errors.get(profile.name) != error:
                print(
                    "WeChat history sync skipped for "
                    f"profile={displayed(profile.name, self.show_text)}: {error}"
                )
                self._last_errors[profile.name] = error
            return False
        if profile.name in self._last_errors:
            print(
                "WeChat history sync recovered for "
                f"profile={displayed(profile.name, self.show_text)}."
            )
            del self._last_errors[profile.name]
        return True

    def _register_native_chat_id(
        self,
        profile: ContactProfile,
        result: WeChatSyncResult,
    ) -> None:
        if self._native_chat_ids.get(profile.name) == result.username:
            return
        if self.on_native_chat_id is not None:
            self.on_native_chat_id(profile.name, result.username)
        self._native_chat_ids[profile.name] = result.username


def _native_row_to_message(
    profile: ContactProfile,
    row: dict[str, Any],
) -> NotificationMessage | None:
    native_message_id = row.get("native_message_id")
    body = str(row.get("content") or "")
    if not native_message_id or not body:
        return None
    delivered_at = _parse_native_datetime(
        row.get("native_created_at") or row.get("delivered_at") or row.get("created_at")
    )
    return NotificationMessage(
        record_id=int(row.get("id") or 0),
        unique_id=f"wechat-history:{native_message_id}",
        chat_id=str(row.get("chat_id") or profile.name),
        title=str(row.get("chat_title") or profile.name),
        body=body,
        delivered_at=delivered_at,
        category="wechat_history",
    )


def _parse_native_datetime(value: object) -> datetime:
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.replay_last < 0:
        print("--replay-last must not be negative", file=sys.stderr)
        return 2
    if args.history_messages is not None and args.history_messages < 0:
        print("--history-messages must not be negative", file=sys.stderr)
        return 2
    if args.reply_wait is not None and args.reply_wait < 0:
        print("--reply-wait must not be negative", file=sys.stderr)
        return 2

    try:
        notification_config = NotificationConfig.from_env()
        context_config = ContextConfig.from_env()
        llm_config = LLMConfig.from_env()
        action: Action = args.action or configured_action()
        if action == "send" and not args.watch:
            print("send action requires --watch", file=sys.stderr)
            return 2
        if action == "send" and args.replay_last:
            print("send action cannot be combined with --replay-last", file=sys.stderr)
            return 2
        profiles = ContactProfiles.from_env()
        if not profiles.whitelisted:
            raise ContactConfigError(
                "No whitelisted contacts are configured in contacts.toml."
            )
        reply_wait_seconds = (
            args.reply_wait
            if args.reply_wait is not None
            else notification_config.reply_wait_seconds
        )

        send_guard: AutoSendGuard | None = None
        sender: WeChatUISender | None = None
        if action == "send":
            automation_config = AutomationConfig.from_env()
            if not automation_config.auto_send_enabled:
                raise ConfigurationError(
                    "Send action requires AUTO_SEND_ENABLED=true in .env."
                )
            send_guard = AutoSendGuard(automation_config)
            sender = WeChatUISender(
                process_name=args.process_name,
                ocr_config=OCRConfig.from_env(),
                send_key=automation_config.send_key,
            )

        with OpenAICompatibleClient(llm_config) as client, DedupeStore(
            args.database
        ) as dedupe, ConversationStore(args.history_database) as conversation_store:
            if notification_config.message_source == "notification":
                source = MacOSNotificationSource(notification_config.database_path)
                source.check_access()
                history_messages = (
                    args.history_messages
                    if args.history_messages is not None
                    else notification_config.history_messages
                )
                history_scan_limit = max(
                    notification_config.history_scan_limit,
                    history_messages,
                    args.replay_last,
                )
                seed_messages = source.recent_messages(history_scan_limit)
                replay_messages = (
                    seed_messages[-args.replay_last :] if args.replay_last else ()
                )
                replay_ids = {message.record_id for message in replay_messages}
                histories, initialized_counts = initialize_notification_histories(
                    seed_messages,
                    profiles,
                    context_config,
                    messages_per_chat=history_messages,
                    excluded_record_ids=replay_ids,
                )

                initialized_total = sum(initialized_counts.values())
                print(
                    f"Initialized {initialized_total} historical notification(s) "
                    f"across {len(histories)} whitelisted chat(s)."
                )
                for profile in profiles.whitelisted:
                    print(
                        f"  profile={displayed(profile.name, args.show_text)} "
                        f"messages={initialized_counts.get(profile.name, 0)}"
                    )

                cursor = source.latest_record_id()
                batcher = NotificationBatcher(
                    reply_wait_seconds=reply_wait_seconds,
                    profiles=profiles,
                    histories=histories,
                    context_config=context_config,
                    client=client,
                    dedupe=dedupe,
                    show_text=args.show_text,
                    report_ignored=args.report_ignored,
                    action=action,
                    send_guard=send_guard,
                    sender=sender,
                    conversation_store=conversation_store,
                    history_sync=sync_profile_history,
                )
                for message in replay_messages:
                    batcher.enqueue(message, now=0.0)
                batcher.flush_all()

                if not args.watch:
                    print(
                        f"Notification source ready. Baseline record={cursor}. "
                        "Use --watch to wait for new messages."
                    )
                    return 0

                print(
                    f"Watching Notification Center from record {cursor}; "
                    f"action={action}; reply_wait={reply_wait_seconds:.1f}s. "
                    "Background reads use no OCR or WeChat window control. "
                    "Ctrl-C stops."
                )
                while True:
                    for message in source.messages_after(cursor):
                        cursor = max(cursor, message.record_id)
                        batcher.enqueue(message)
                    batcher.flush_ready()
                    time.sleep(notification_config.poll_interval)

            histories: dict[str, deque[ChatMessage]] = {}
            history_source = WeChatHistoryMessageSource(
                profiles=profiles,
                store=conversation_store,
                show_text=args.show_text,
                on_native_chat_id=(
                    send_guard.register_native_chat_id
                    if send_guard is not None
                    else None
                ),
            )
            initialized_counts = history_source.initialize()
            replay_messages = history_source.latest_messages(args.replay_last)
            initialized_total = sum(initialized_counts.values())
            print(
                f"Initialized {initialized_total} WeChat native incoming message(s) "
                f"across {len(initialized_counts)} whitelisted contact(s)."
            )
            for profile in profiles.whitelisted:
                native_chat_id = history_source.native_chat_id(profile.name)
                displayed_native_chat_id = (
                    displayed(native_chat_id, args.show_text)
                    if native_chat_id is not None
                    else "<unavailable>"
                )
                print(
                    f"  profile={displayed(profile.name, args.show_text)} "
                    f"native_user_messages={initialized_counts.get(profile.name, 0)} "
                    f"native_chat_id={displayed_native_chat_id}"
                )
            batcher = NotificationBatcher(
                reply_wait_seconds=reply_wait_seconds,
                profiles=profiles,
                histories=histories,
                context_config=context_config,
                client=client,
                dedupe=dedupe,
                show_text=args.show_text,
                report_ignored=args.report_ignored,
                action=action,
                send_guard=send_guard,
                sender=sender,
                conversation_store=conversation_store,
                history_sync=None,
                event_source="wechat-history",
                record_user_message=False,
                append_incoming_to_context=False,
            )
            for message in replay_messages:
                batcher.enqueue(message, now=0.0)
            batcher.flush_all()

            if not args.watch:
                print(
                    "WeChat history source ready. "
                    "Use --watch to wait for new native messages."
                )
                return 0

            print(
                "Watching WeChat native history; "
                f"action={action}; reply_wait={reply_wait_seconds:.1f}s; "
                f"poll_interval={notification_config.poll_interval:.1f}s. "
                "Background reads use no OCR or WeChat window control. "
                "Ctrl-C stops."
            )
            while True:
                for message in history_source.messages_after_sync():
                    batcher.enqueue(message)
                batcher.flush_ready()
                time.sleep(notification_config.poll_interval)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0
    except (
        ConfigurationError,
        ContactConfigError,
        LLMError,
        NotificationSourceError,
    ) as exc:
        print(f"Message watcher failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
