from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable

from app.config import ContextConfig
from app.contacts import ContactProfile, ContactProfiles
from app.llm.client import ChatMessage
from app.sources.notifications import NotificationMessage


def resolve_notification_profile(
    profiles: ContactProfiles,
    message: NotificationMessage,
) -> ContactProfile | None:
    return (
        profiles.resolve_whitelisted(message.chat_id)
        or profiles.resolve_whitelisted(message.title)
    )


def initialize_notification_histories(
    messages: Iterable[NotificationMessage],
    profiles: ContactProfiles,
    context_config: ContextConfig,
    *,
    messages_per_chat: int,
    excluded_record_ids: set[int] | None = None,
) -> tuple[dict[str, deque[ChatMessage]], dict[str, int]]:
    if messages_per_chat < 0:
        raise ValueError("messages_per_chat must not be negative")
    if messages_per_chat == 0:
        return {}, {}

    excluded = excluded_record_ids or set()
    grouped: dict[
        str, list[tuple[NotificationMessage, ContactProfile]]
    ] = defaultdict(list)

    for message in messages:
        if message.record_id in excluded:
            continue
        profile = resolve_notification_profile(profiles, message)
        if profile is None:
            continue
        grouped[message.chat_id].append((message, profile))

    capacity = max(context_config.max_messages * 2, messages_per_chat + 2, 2)
    histories: dict[str, deque[ChatMessage]] = {}
    profile_counts: dict[str, int] = defaultdict(int)
    for chat_id, entries in grouped.items():
        history: deque[ChatMessage] = deque(maxlen=capacity)
        ordered = sorted(entries, key=lambda entry: entry[0].record_id)
        selected = ordered[-messages_per_chat:]
        for message, profile in selected:
            history.append(ChatMessage("user", message.body))
            profile_counts[profile.name] += 1
        histories[chat_id] = history

    return histories, dict(profile_counts)
