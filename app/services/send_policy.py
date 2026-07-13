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
        if not normalized_chat_id or normalized_chat_id not in normalized_aliases:
            raise AutoSendGuardError(
                "notification chat_id is not an explicit alias for this contact"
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

