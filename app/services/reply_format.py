from __future__ import annotations

import re


def split_reply_messages(reply_text: str) -> tuple[str, ...]:
    text = reply_text.strip()
    if not text:
        return ()

    parts: list[str] = []
    current: list[str] = []
    characters = list(text)
    for index, char in enumerate(characters):
        if char in "\r\n":
            _append_part(parts, current)
            continue

        current.append(char)
        if char in "。！？!?":
            _append_part(parts, current)
            continue
        if char in ".．":
            previous = characters[index - 1] if index > 0 else ""
            following = characters[index + 1] if index + 1 < len(characters) else ""
            if char == "." and (
                following == "."
                or previous == "."
                or (previous.isdigit() and following.isdigit())
            ):
                continue
            _append_part(parts, current)

    _append_part(parts, current)
    return tuple(parts)


def prepare_reply_messages_for_send(reply_text: str) -> tuple[str, ...]:
    return tuple(
        prepared
        for part in split_reply_messages(reply_text)
        if (prepared := _strip_sentence_period(part))
    )


def _append_part(parts: list[str], current: list[str]) -> None:
    raw_part = "".join(current).strip()
    current.clear()
    if not raw_part:
        return
    part = re.sub(r"[ \t]+", " ", raw_part)
    if part:
        parts.append(part)


def _strip_sentence_period(value: str) -> str:
    text = value.rstrip()
    while text.endswith(("。", "．")):
        text = text[:-1].rstrip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].rstrip()
    return text
