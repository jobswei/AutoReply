from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone

from app.config import AutomationConfig
from app.contacts import ContactProfile, normalize_contact_name
from app.sources.notifications import NotificationMessage


class AutoSendGuardError(RuntimeError):
    """Raised when an automatic send fails a local safety policy."""


class AutoSendGuard:
    def __init__(
        self,
        config: AutomationConfig,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._monotonic = monotonic
        self._attempts: deque[float] = deque()
        self._last_attempt_by_chat: dict[str, float] = {}
        self._native_chat_id_by_profile: dict[str, str] = {}
        self._native_chat_id_owners: dict[str, str] = {}

    def register_native_chat_id(self, profile_name: str, chat_id: str) -> None:
        normalized_chat_id = normalize_contact_name(chat_id)
        if not normalized_chat_id:
            raise AutoSendGuardError(
                f"native chat ID for {profile_name!r} must not be empty"
            )
        owner = self._native_chat_id_owners.get(normalized_chat_id)
        if owner is not None and owner != profile_name:
            raise AutoSendGuardError(
                f"native chat ID is shared by {owner!r} and {profile_name!r}"
            )

        previous = self._native_chat_id_by_profile.get(profile_name)
        if previous is not None and previous != normalized_chat_id:
            if self._native_chat_id_owners.get(previous) == profile_name:
                del self._native_chat_id_owners[previous]
        self._native_chat_id_by_profile[profile_name] = normalized_chat_id
        self._native_chat_id_owners[normalized_chat_id] = profile_name

    def validate_event(
        self,
        message: NotificationMessage,
        profile: ContactProfile,
        *,
        now: datetime | None = None,
    ) -> None:
        if not self.config.auto_send_enabled:
            raise AutoSendGuardError("global AUTO_SEND_ENABLED is false")
        if not profile.auto_send:
            raise AutoSendGuardError("contact auto_send is false")
        if profile.send_name is None:
            raise AutoSendGuardError("contact send_name is not configured")

        normalized_chat_id = normalize_contact_name(message.chat_id)
        normalized_aliases = {
            normalize_contact_name(alias) for alias in profile.aliases
        }
        initialized_chat_id = self._native_chat_id_by_profile.get(profile.name)
        if not normalized_chat_id or (
            normalized_chat_id not in normalized_aliases
            and normalized_chat_id != initialized_chat_id
        ):
            raise AutoSendGuardError(
                "message chat_id is not an explicit alias or initialized "
                "native ID for this contact"
            )

        current = now or datetime.now(timezone.utc)
        delivered_at = message.delivered_at
        if delivered_at.tzinfo is None:
            delivered_at = delivered_at.replace(tzinfo=timezone.utc)
        age_seconds = (current - delivered_at.astimezone(timezone.utc)).total_seconds()
        if age_seconds > self.config.max_message_age_seconds:
            raise AutoSendGuardError("notification is too old for automatic sending")

        timestamp = self._monotonic()
        self._prune(timestamp)
        previous = self._last_attempt_by_chat.get(message.chat_id)
        if (
            previous is not None
            and timestamp - previous < self.config.min_send_interval_seconds
        ):
            raise AutoSendGuardError("contact is inside the send cooldown")
        if len(self._attempts) >= self.config.max_sends_per_hour:
            raise AutoSendGuardError("hourly automatic-send limit reached")

    def validate_reply(self, reply_text: str) -> str:
        text = reply_text.strip()
        if not text:
            raise AutoSendGuardError("model returned an empty reply")
        if len(text) > self.config.max_reply_chars:
            raise AutoSendGuardError(
                f"reply exceeds the {self.config.max_reply_chars}-character limit"
            )
        return text

    def record_attempt(self, chat_id: str) -> None:
        timestamp = self._monotonic()
        self._prune(timestamp)
        self._attempts.append(timestamp)
        self._last_attempt_by_chat[chat_id] = timestamp

    def _prune(self, timestamp: float) -> None:
        cutoff = timestamp - 3600.0
        while self._attempts and self._attempts[0] <= cutoff:
            self._attempts.popleft()
