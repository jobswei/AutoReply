from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal, Sequence

import httpx

from app.config import LLMConfig


class LLMError(RuntimeError):
    """Raised when the configured model cannot produce a draft."""


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    content: str


def render_system_prompt(
    template: str,
    chat_title: str,
    contact_system_prompt: str,
) -> str:
    return (
        template
        .replace("{chat_title}", chat_title or "未知")
        .replace("{contact_system_prompt}", contact_system_prompt)
    )


class OpenAICompatibleClient:
    def __init__(
        self,
        config: LLMConfig,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.config = config
        self._owns_client = http_client is None
        self.http_client = http_client or httpx.Client(
            timeout=httpx.Timeout(
                config.timeout_seconds,
                connect=min(config.timeout_seconds, 10.0),
            )
        )

    def close(self) -> None:
        if self._owns_client:
            self.http_client.close()

    def __enter__(self) -> "OpenAICompatibleClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def draft_reply(
        self,
        chat_title: str,
        conversation: Sequence[ChatMessage],
        contact_system_prompt: str,
    ) -> str:
        if not conversation:
            raise LLMError("At least one conversation message is required.")
        return self.draft_reply_from_payload(
            self.build_payload(chat_title, conversation, contact_system_prompt)
        )

    def build_payload(
        self,
        chat_title: str,
        conversation: Sequence[ChatMessage],
        contact_system_prompt: str,
    ) -> dict[str, Any]:
        if not conversation:
            raise LLMError("At least one conversation message is required.")
        system_prompt = render_system_prompt(
            self.config.system_prompt,
            chat_title,
            contact_system_prompt,
        )
        return {
            "model": self.config.model,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt,
                },
                *[
                    {"role": message.role, "content": message.content}
                    for message in conversation
                ],
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }

    def draft_reply_from_payload(self, payload: dict[str, Any]) -> str:
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        try:
            response = self._post_with_retries(headers, payload)
            try:
                data = response.json()
            except ValueError as exc:
                content_type = response.headers.get("content-type", "unknown")
                raise LLMError(
                    "Model API returned a non-JSON response "
                    f"(status={response.status_code}, content-type={content_type}). "
                    "Check that LLM_BASE_URL includes the provider's API prefix."
                ) from exc
            content = data["choices"][0]["message"]["content"]
        except LLMError:
            raise
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMError(f"Model API request failed: {exc}") from exc

        reply = _content_text(content).strip()
        if not reply:
            raise LLMError("Model API returned an empty reply.")
        return reply

    def _post_with_retries(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> httpx.Response:
        attempts = self.config.max_retries + 1
        for attempt in range(attempts):
            try:
                response = self.http_client.post(
                    self.config.endpoint,
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                if (
                    exc.response.status_code not in _RETRYABLE_STATUS_CODES
                    or attempt + 1 >= attempts
                ):
                    raise
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt + 1 >= attempts:
                    raise

            time.sleep(self.config.retry_delay_seconds * (2**attempt))

        raise AssertionError("retry loop completed without a response")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") in (None, "text")
        ]
        return "".join(parts)
    raise TypeError("Unsupported model response content")


_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
