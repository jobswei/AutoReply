from __future__ import annotations

from dataclasses import dataclass

from app.config import ContextConfig
from app.contacts import ContactProfile
from app.llm.client import ChatMessage, OpenAICompatibleClient
from app.wechat.ocr import ChatScan


class NoIncomingMessageError(RuntimeError):
    """Raised when no incoming text message is visible in the current chat."""


@dataclass(frozen=True)
class ReplyDraft:
    chat_title: str
    profile_name: str
    context_message_count: int
    incoming_text: str
    reply_text: str


def create_reply_draft(
    scan: ChatScan,
    client: OpenAICompatibleClient,
    profile: ContactProfile,
    context_config: ContextConfig,
) -> ReplyDraft:
    incoming = scan.latest_incoming
    if incoming is None:
        raise NoIncomingMessageError(
            "No incoming text was recognized in the visible message area."
        )
    context = build_context(scan, context_config)
    reply = client.draft_reply(scan.title, context, profile.system_prompt)
    return ReplyDraft(
        chat_title=scan.title,
        profile_name=profile.name,
        context_message_count=len(context),
        incoming_text=incoming.text,
        reply_text=reply,
    )


def build_context(
    scan: ChatScan,
    config: ContextConfig,
) -> tuple[ChatMessage, ...]:
    selected: list[ChatMessage] = []
    remaining_chars = config.max_chars
    candidates = scan.conversation_messages[-config.max_messages :]

    for item in reversed(candidates):
        if remaining_chars <= 0:
            break
        text = item.text
        if len(text) > remaining_chars:
            if remaining_chars == 1:
                text = "…"
            else:
                text = f"…{text[-(remaining_chars - 1):]}"
        role = "user" if item.direction == "incoming" else "assistant"
        selected.append(ChatMessage(role=role, content=text))
        remaining_chars -= len(text)

    return tuple(reversed(selected))
