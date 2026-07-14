from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import tomllib
from dotenv import dotenv_values, load_dotenv

from app import __version__
from app.config import (
    AutomationConfig,
    ConfigurationError,
    DEFAULT_LLM_SYSTEM_PROMPT,
    LLMConfig,
    OCRConfig,
)
from app.contacts import ContactConfigError, ContactProfiles, DEFAULT_SYSTEM_PROMPT
from app.llm.client import LLMError, OpenAICompatibleClient, render_system_prompt
from app.services.reply_format import prepare_reply_messages_for_send
from app.services.send_policy import AutoSendGuard, AutoSendGuardError
from app.sources.wechat_direct import probe_wechat_history_source, sync_profile_history
from app.storage.conversation import ConversationStore, StoredChatMessage
from app.wechat.sender import WeChatSendError, WeChatUISender


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
DEFAULT_CONTACTS_PATH = PROJECT_ROOT / "contacts.toml"
DEFAULT_LOG_PATH = PROJECT_ROOT / "data" / "auto_reply.log"
DEFAULT_DEDUPE_PATH = PROJECT_ROOT / "data" / "notification_dedupe.db"
DEFAULT_HISTORY_PATH = PROJECT_ROOT / "data" / "auto_reply.db"


@dataclass(frozen=True)
class EnvSettingField:
    key: str
    label: str
    section: str
    input_type: str = "text"
    value_kind: str = "str"
    default: str = ""
    secret: bool = False
    choices: tuple[str, ...] = ()
    min_value: float | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "section": self.section,
            "input_type": self.input_type,
            "value_kind": self.value_kind,
            "default": self.default,
            "secret": self.secret,
            "choices": list(self.choices),
            "min_value": self.min_value,
        }


ENV_SETTING_FIELDS: tuple[EnvSettingField, ...] = (
    EnvSettingField("LLM_BASE_URL", "模型接口地址", "模型", default="https://api.openai.com/v1"),
    EnvSettingField("LLM_API_KEY", "API Key", "模型", input_type="password", secret=True),
    EnvSettingField("LLM_MODEL", "模型名称", "模型"),
    EnvSettingField(
        "LLM_SYSTEM_PROMPT",
        "System Prompt 模板",
        "模型",
        input_type="textarea",
        default=DEFAULT_LLM_SYSTEM_PROMPT,
    ),
    EnvSettingField(
        "LLM_TIMEOUT_SECONDS",
        "超时秒数",
        "模型",
        input_type="number",
        value_kind="float",
        default="60",
        min_value=0.1,
    ),
    EnvSettingField(
        "LLM_MAX_RETRIES",
        "请求重试次数",
        "模型",
        input_type="number",
        value_kind="int",
        default="2",
        min_value=0,
    ),
    EnvSettingField(
        "LLM_RETRY_DELAY_SECONDS",
        "重试等待秒数",
        "模型",
        input_type="number",
        value_kind="float",
        default="1",
        min_value=0,
    ),
    EnvSettingField(
        "LLM_TEMPERATURE",
        "温度",
        "模型",
        input_type="number",
        value_kind="float",
        default="0.7",
        min_value=0,
    ),
    EnvSettingField(
        "LLM_MAX_TOKENS",
        "最大回复 tokens",
        "模型",
        input_type="number",
        value_kind="int",
        default="180",
        min_value=1,
    ),
    EnvSettingField(
        "CONTEXT_MAX_MESSAGES",
        "上下文消息数",
        "上下文",
        input_type="number",
        value_kind="int",
        default="12",
        min_value=1,
    ),
    EnvSettingField(
        "CONTEXT_MAX_CHARS",
        "上下文字数",
        "上下文",
        input_type="number",
        value_kind="int",
        default="1600",
        min_value=1,
    ),
    EnvSettingField(
        "AUTO_SEND_ENABLED",
        "全局自动发送",
        "自动发送",
        input_type="checkbox",
        value_kind="bool",
        default="false",
    ),
    EnvSettingField(
        "SEND_KEY",
        "发送按键",
        "自动发送",
        input_type="select",
        default="enter",
        choices=("enter", "cmd-enter"),
    ),
    EnvSettingField(
        "AUTO_SEND_SPLIT_MESSAGES",
        "多句拆分为多条消息",
        "自动发送",
        input_type="checkbox",
        value_kind="bool",
        default="true",
    ),
    EnvSettingField(
        "AUTO_SEND_SPLIT_SEPARATORS",
        "消息拆分符号",
        "自动发送",
        default="。",
    ),
    EnvSettingField(
        "AUTO_SEND_MAX_MESSAGE_AGE_SECONDS",
        "消息最大年龄秒数",
        "自动发送",
        input_type="number",
        value_kind="float",
        default="180",
        min_value=0.1,
    ),
    EnvSettingField(
        "AUTO_SEND_MIN_INTERVAL_SECONDS",
        "最小发送间隔秒数",
        "自动发送",
        input_type="number",
        value_kind="float",
        default="10",
        min_value=0,
    ),
    EnvSettingField(
        "AUTO_SEND_MAX_PER_HOUR",
        "每小时最多发送",
        "自动发送",
        input_type="number",
        value_kind="int",
        default="20",
        min_value=1,
    ),
    EnvSettingField(
        "AUTO_SEND_MAX_REPLY_CHARS",
        "回复最大字数",
        "自动发送",
        input_type="number",
        value_kind="int",
        default="300",
        min_value=1,
    ),
    EnvSettingField(
        "WATCH_MESSAGE_SOURCE",
        "消息读取来源",
        "消息源",
        input_type="select",
        default="wechat-history",
        choices=("wechat-history", "notification"),
    ),
    EnvSettingField(
        "NOTIFICATION_DB_PATH",
        "通知数据库路径",
        "通知源",
        default="~/Library/Group Containers/group.com.apple.usernoted/db2/db",
    ),
    EnvSettingField(
        "NOTIFICATION_POLL_INTERVAL",
        "轮询间隔秒数",
        "通知源",
        input_type="number",
        value_kind="float",
        default="1.0",
        min_value=0.2,
    ),
    EnvSettingField(
        "NOTIFICATION_REPLY_WAIT_SECONDS",
        "合并等待秒数",
        "通知源",
        input_type="number",
        value_kind="float",
        default="2.0",
        min_value=0,
    ),
    EnvSettingField(
        "NOTIFICATION_HISTORY_MESSAGES",
        "历史消息数",
        "通知源",
        input_type="number",
        value_kind="int",
        default="10",
        min_value=0,
    ),
    EnvSettingField(
        "NOTIFICATION_HISTORY_SCAN_LIMIT",
        "历史扫描上限",
        "通知源",
        input_type="number",
        value_kind="int",
        default="100",
        min_value=1,
    ),
    EnvSettingField("OCR_LANGUAGES", "OCR 语言", "OCR", default="zh-Hans,en-US"),
    EnvSettingField(
        "OCR_MIN_CONFIDENCE",
        "OCR 最小置信度",
        "OCR",
        input_type="number",
        value_kind="float",
        default="0.25",
        min_value=0,
    ),
    EnvSettingField("CONTACTS_CONFIG", "联系人配置文件", "文件", default="contacts.toml"),
    EnvSettingField("WECHAT_HISTORY_DB_PATH", "可读微信历史库路径", "文件"),
)
ENV_FIELD_BY_KEY = {field.key: field for field in ENV_SETTING_FIELDS}
ENV_LINE_RE = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*?)(\r?\n?)$")


def load_env_settings(path: Path = DEFAULT_ENV_PATH) -> dict[str, Any]:
    values = dotenv_values(path) if path.exists() else {}
    rendered_values: dict[str, dict[str, Any]] = {}
    for field in ENV_SETTING_FIELDS:
        raw_value = values.get(field.key)
        value = field.default if raw_value is None else str(raw_value)
        if field.secret:
            rendered_values[field.key] = {
                "value": "",
                "configured": bool(raw_value),
            }
        else:
            rendered_values[field.key] = {
                "value": value,
                "configured": raw_value is not None,
            }
    return {
        "path": str(path),
        "fields": [field.to_payload() for field in ENV_SETTING_FIELDS],
        "values": rendered_values,
    }


def update_env_file(path: Path, raw_updates: dict[str, Any]) -> None:
    updates = normalize_env_updates(raw_updates)
    if not updates:
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    seen: set[str] = set()
    rewritten: list[str] = []
    for line in lines:
        match = ENV_LINE_RE.match(line)
        if match is None:
            rewritten.append(line)
            continue
        prefix, key, separator, _rest, newline = match.groups()
        if key in updates:
            rewritten.append(f"{prefix}{key}{separator}{_format_env_value(updates[key])}{newline or os.linesep}")
            seen.add(key)
        else:
            rewritten.append(line)

    missing = [field.key for field in ENV_SETTING_FIELDS if field.key in updates and field.key not in seen]
    if missing and rewritten and not rewritten[-1].endswith(("\n", "\r")):
        rewritten[-1] = f"{rewritten[-1]}{os.linesep}"
    for key in missing:
        rewritten.append(f"{key}={_format_env_value(updates[key])}{os.linesep}")

    path.write_text("".join(rewritten), encoding="utf-8")


def normalize_env_updates(raw_updates: dict[str, Any]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for key, raw_value in raw_updates.items():
        field = ENV_FIELD_BY_KEY.get(key)
        if field is None:
            raise ValueError(f"Unsupported setting: {key}")
        normalized = _normalize_env_value(field, raw_value)
        if normalized is not None:
            updates[key] = normalized
    return updates


def _normalize_env_value(field: EnvSettingField, raw_value: Any) -> str | None:
    if field.secret and raw_value in (None, ""):
        return None
    if field.value_kind == "bool":
        if isinstance(raw_value, bool):
            return "true" if raw_value else "false"
        value = str(raw_value).strip().lower()
        if value in ("1", "true", "yes", "on"):
            return "true"
        if value in ("0", "false", "no", "off"):
            return "false"
        raise ValueError(f"{field.key} must be true or false.")

    value = "" if raw_value is None else str(raw_value).strip()
    if field.input_type == "select" and value not in field.choices:
        allowed = ", ".join(field.choices)
        raise ValueError(f"{field.key} must be one of: {allowed}.")
    if field.value_kind == "int":
        try:
            number = int(value)
        except ValueError as exc:
            raise ValueError(f"{field.key} must be an integer.") from exc
        if field.min_value is not None and number < field.min_value:
            raise ValueError(f"{field.key} must be at least {field.min_value:g}.")
        return str(number)
    if field.value_kind == "float":
        try:
            number = float(value)
        except ValueError as exc:
            raise ValueError(f"{field.key} must be a number.") from exc
        if field.min_value is not None and number < field.min_value:
            raise ValueError(f"{field.key} must be at least {field.min_value:g}.")
        return f"{number:g}"
    return value


def _format_env_value(value: str) -> str:
    if value == "":
        return ""
    if re.search(r"\s|#|['\"]", value):
        return json.dumps(value, ensure_ascii=False)
    return value


def load_contacts_payload(path: Path = DEFAULT_CONTACTS_PATH) -> dict[str, Any]:
    if not path.exists():
        return {
            "path": str(path),
            "default": {"system_prompt": DEFAULT_SYSTEM_PROMPT},
            "contacts": [],
        }
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ContactConfigError(f"Could not read {path}: {exc}") from exc

    default_data = data.get("default", {})
    if default_data is None:
        default_data = {}
    if not isinstance(default_data, dict):
        raise ContactConfigError("[default] must be a TOML table.")
    contacts_data = data.get("contacts", {})
    if contacts_data is None:
        contacts_data = {}
    if not isinstance(contacts_data, dict):
        raise ContactConfigError("[contacts] must contain named TOML tables.")

    contacts: list[dict[str, Any]] = []
    for name, raw_profile in contacts_data.items():
        if not isinstance(raw_profile, dict):
            raise ContactConfigError(f"Contact profile {name!r} must be a TOML table.")
        aliases = raw_profile.get("aliases", [])
        if not isinstance(aliases, list):
            raise ContactConfigError(f"Contact profile {name!r} aliases must be a list.")
        contacts.append(
            {
                "name": str(name),
                "aliases": [str(alias) for alias in aliases],
                "send_name": str(raw_profile.get("send_name", "") or ""),
                "reply_enabled": bool(raw_profile.get("reply_enabled", True)),
                "auto_send": bool(raw_profile.get("auto_send", False)),
                "system_prompt": str(raw_profile.get("system_prompt", "")),
            }
        )

    return {
        "path": str(path),
        "default": {
            "system_prompt": str(default_data.get("system_prompt", DEFAULT_SYSTEM_PROMPT)),
        },
        "contacts": contacts,
    }


def save_contacts_payload(path: Path, payload: dict[str, Any]) -> None:
    rendered = render_contacts_toml(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temp_path = Path(handle.name)
        handle.write(rendered)
    try:
        ContactProfiles.from_file(temp_path)
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def update_contact_settings(
    path: Path,
    contact_name: str,
    updates: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(updates, dict):
        raise ValueError("Contact settings must be an object.")
    allowed_fields = {
        "aliases",
        "send_name",
        "reply_enabled",
        "auto_send",
        "system_prompt",
    }
    unsupported = set(updates) - allowed_fields
    if unsupported:
        raise ValueError(f"Unsupported contact setting: {sorted(unsupported)[0]}")
    if not updates:
        raise ValueError("At least one contact setting is required.")

    contacts_payload = load_contacts_payload(path)
    contact = next(
        (
            item
            for item in contacts_payload.get("contacts", [])
            if isinstance(item, dict) and item.get("name") == contact_name
        ),
        None,
    )
    if contact is None:
        raise ValueError(f"Unknown contact: {contact_name}")

    normalized: dict[str, Any] = {}
    for field, value in updates.items():
        if field in {"reply_enabled", "auto_send"}:
            if not isinstance(value, bool):
                raise ValueError(f"{field} must be a boolean.")
            normalized[field] = value
        elif field == "aliases":
            if not isinstance(value, list) or not all(
                isinstance(alias, str) for alias in value
            ):
                raise ValueError("aliases must be an array of strings.")
            normalized[field] = value
        else:
            if not isinstance(value, str):
                raise ValueError(f"{field} must be a string.")
            normalized[field] = value

    contact.update(normalized)
    if normalized.get("reply_enabled") is False:
        contact["auto_send"] = False
    if normalized.get("auto_send") is True:
        contact["reply_enabled"] = True

    save_contacts_payload(path, contacts_payload)
    saved_payload = load_contacts_payload(path)
    return next(
        item
        for item in saved_payload["contacts"]
        if item.get("name") == contact_name
    )


def render_contacts_toml(payload: dict[str, Any]) -> str:
    default_data = payload.get("default", {})
    if not isinstance(default_data, dict):
        raise ContactConfigError("default must be an object.")
    default_prompt = str(default_data.get("system_prompt", "")).strip()
    if not default_prompt:
        raise ContactConfigError("default.system_prompt is required.")

    raw_contacts = payload.get("contacts", [])
    if not isinstance(raw_contacts, list):
        raise ContactConfigError("contacts must be a list.")

    names: set[str] = set()
    lines = [
        "# Managed by scripts/web_console.py. A backup is written to contacts.toml.bak before each save.",
        "",
        "[default]",
        f"system_prompt = {_toml_string(default_prompt)}",
        "",
    ]
    for raw_contact in raw_contacts:
        if not isinstance(raw_contact, dict):
            raise ContactConfigError("Each contact must be an object.")
        name = str(raw_contact.get("name", "")).strip()
        if not name:
            raise ContactConfigError("Each contact requires a name.")
        if name in names:
            raise ContactConfigError(f"Duplicate contact profile: {name!r}.")
        names.add(name)
        aliases = raw_contact.get("aliases", [])
        if isinstance(aliases, str):
            aliases = [item.strip() for item in re.split(r"[\n,]", aliases) if item.strip()]
        if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
            raise ContactConfigError(f"Contact profile {name!r} aliases must be strings.")
        send_name = str(raw_contact.get("send_name", "") or "").strip()
        reply_enabled = bool(raw_contact.get("reply_enabled", True))
        auto_send = bool(raw_contact.get("auto_send", False))
        system_prompt = str(raw_contact.get("system_prompt", "")).strip()
        if not system_prompt:
            raise ContactConfigError(f"Contact profile {name!r} requires a system_prompt.")

        lines.extend(
            [
                f"[contacts.{_toml_string(name)}]",
                f"aliases = {_toml_array([alias.strip() for alias in aliases if alias.strip()])}",
            ]
        )
        if send_name:
            lines.append(f"send_name = {_toml_string(send_name)}")
        lines.extend(
            [
                f"reply_enabled = {str(reply_enabled).lower()}",
                f"auto_send = {str(auto_send).lower()}",
                f"system_prompt = {_toml_string(system_prompt)}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def _toml_string(value: str) -> str:
    if "\n" in value and "'''" not in value:
        return "'''\n" + value + "\n'''"
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: list[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def read_log_tail(path: Path = DEFAULT_LOG_PATH, max_bytes: int = 160_000) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(size - max_bytes, 0))
        data = handle.read()
    return data.decode("utf-8", errors="replace")


def load_recent_events(path: Path = DEFAULT_DEDUPE_PATH, limit: int = 80) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "events": [], "error": None}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                """
                SELECT fingerprint, chat_hash, action, created_at
                FROM processed_events
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return {"path": str(path), "events": [], "error": str(exc)}

    return {
        "path": str(path),
        "events": [
            {
                "fingerprint": row[0][:12],
                "chat_hash": row[1][:12],
                "action": row[2],
                "created_at": row[3],
            }
            for row in rows
        ],
        "error": None,
    }


def attach_history_counts(contacts: dict[str, Any], history_path: Path) -> None:
    try:
        with ConversationStore(history_path) as store:
            counts = store.contact_counts()
    except sqlite3.Error:
        return
    for contact in contacts.get("contacts", []):
        if isinstance(contact, dict):
            contact["history"] = counts.get(
                str(contact.get("name", "")),
                {"messages": 0, "interactions": 0},
            )


def load_contact_detail(
    contacts_path: Path,
    history_path: Path,
    contact_name: str,
) -> dict[str, Any]:
    contacts = load_contacts_payload(contacts_path)
    contact = next(
        (
            item
            for item in contacts.get("contacts", [])
            if isinstance(item, dict) and item.get("name") == contact_name
        ),
        None,
    )
    if contact is None:
        raise ValueError(f"Unknown contact: {contact_name}")
    with ConversationStore(history_path) as store:
        return {
            "contact": contact,
            "messages": store.recent_messages(contact_name),
            "interactions": store.recent_interactions(contact_name, limit=1),
            "database_path": str(history_path),
        }


def replan_contact_reply(
    contacts_path: Path,
    history_path: Path,
    contact_name: str,
    *,
    env_path: Path = DEFAULT_ENV_PATH,
) -> dict[str, Any]:
    load_dotenv(env_path, override=True)
    profiles = ContactProfiles.from_file(contacts_path)
    profile = next((item for item in profiles.contacts if item.name == contact_name), None)
    if profile is None:
        raise ValueError(f"Unknown contact: {contact_name}")
    if not profile.auto_send:
        raise ValueError(f"Contact {contact_name} does not allow auto_send.")
    if profile.send_name is None:
        raise ValueError(f"Contact {contact_name} has no send_name configured.")

    automation_config = AutomationConfig.from_env()
    if not automation_config.auto_send_enabled:
        raise ConfigurationError("AUTO_SEND_ENABLED must be true before replan send.")

    llm_config = LLMConfig.from_env()
    with ConversationStore(history_path) as store:
        interactions = store.recent_interactions(contact_name, limit=1)
        if not interactions:
            raise ValueError(f"No LLM interaction has been recorded for {contact_name}.")
        previous = interactions[0]
        chat_id = str(previous.get("chat_id") or profile.name)
        chat_title = str(previous.get("chat_title") or profile.name)
        request_payload = _replan_payload(
            previous.get("request_payload"),
            llm_config,
            system_prompt=render_system_prompt(
                llm_config.system_prompt,
                chat_title,
                profile.system_prompt,
            ),
        )

        with OpenAICompatibleClient(llm_config) as client:
            draft = client.draft_reply_from_payload(request_payload)

        interaction_id = store.record_llm_interaction(
            profile_name=profile.name,
            chat_id=chat_id,
            chat_title=chat_title,
            action="replan-send",
            model=str(request_payload.get("model", "")),
            notification_record_ids=[],
            notification_fingerprints=[],
            request_payload=request_payload,
            response_text=draft,
        )

        guard = AutoSendGuard(automation_config)
        source = "replan-send-aborted"
        actual_reply: str | None = None
        verified = False
        detected_title = ""
        try:
            safe_messages = tuple(
                guard.validate_reply(message)
                for message in prepare_reply_messages_for_send(
                    draft,
                    split_messages=automation_config.split_messages,
                    separators=automation_config.split_separators,
                )
            )
            if not safe_messages:
                raise AutoSendGuardError("model returned an empty reply")
            sender = WeChatUISender(
                process_name=os.getenv("WECHAT_PROCESS_NAME", "WeChat"),
                ocr_config=OCRConfig.from_env(),
                send_key=automation_config.send_key,
            )
            results = sender.send_replies(profile.send_name, safe_messages)
            guard.record_attempt(chat_id)
            verified = all(result.verified for result in results)
            detected_title = results[-1].detected_title if results else ""
            source = "replan-send" if verified else "replan-send-unverified"
            actual_reply = "\n".join(safe_messages) if verified else None
        except AutoSendGuardError:
            store.record_chat_messages(
                profile_name=profile.name,
                chat_id=chat_id,
                chat_title=chat_title,
                source=source,
                interaction_id=interaction_id,
                messages=(
                    StoredChatMessage(
                        "assistant",
                        draft,
                        draft_content=draft,
                    ),
                ),
            )
            raise
        except WeChatSendError as exc:
            if exc.uncertain:
                source = "replan-send-unverified"
                guard.record_attempt(chat_id)
            store.record_chat_messages(
                profile_name=profile.name,
                chat_id=chat_id,
                chat_title=chat_title,
                source=source,
                interaction_id=interaction_id,
                messages=(
                    StoredChatMessage(
                        "assistant",
                        draft,
                        draft_content=draft,
                    ),
                ),
            )
            raise

        store.record_chat_messages(
            profile_name=profile.name,
            chat_id=chat_id,
            chat_title=chat_title,
            source=source,
            interaction_id=interaction_id,
            messages=(
                StoredChatMessage(
                    "assistant",
                    draft,
                    draft_content=draft,
                    actual_content=actual_reply,
                ),
            ),
        )
        sync_payload: dict[str, Any] | None = None
        sync_error: str | None = None
        if verified:
            try:
                sync_payload = sync_profile_history(profile, store).to_payload()
            except Exception as exc:  # pragma: no cover - depends on local WeChat files.
                sync_error = str(exc)

    return {
        "interaction_id": interaction_id,
        "source": source,
        "verified": verified,
        "detected_title": detected_title,
        "draft": draft,
        "sync": sync_payload,
        "sync_error": sync_error,
    }


def _replan_payload(
    raw_payload: Any,
    llm_config: LLMConfig,
    *,
    system_prompt: str,
) -> dict[str, Any]:
    if not isinstance(raw_payload, dict):
        raise ValueError("Latest LLM interaction has no request payload.")
    messages = raw_payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("Latest LLM interaction has no request messages.")
    rendered_messages = [dict(item) if isinstance(item, dict) else item for item in messages]
    first = rendered_messages[0]
    if isinstance(first, dict) and first.get("role") == "system":
        first["content"] = system_prompt
    else:
        rendered_messages.insert(0, {"role": "system", "content": system_prompt})
    payload = dict(raw_payload)
    payload.update(
        {
            "model": llm_config.model,
            "messages": rendered_messages,
            "temperature": llm_config.temperature,
            "max_tokens": llm_config.max_tokens,
            "stream": False,
        }
    )
    return payload


class WatcherManager:
    def __init__(self, root: Path, log_path: Path, history_path: Path) -> None:
        self.root = root
        self.log_path = log_path
        self.history_path = history_path
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._started_at: str | None = None
        self._last_command: list[str] = []
        self._last_show_text = False
        self._last_report_ignored = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_unlocked()

    def _status_unlocked(self) -> dict[str, Any]:
        process = self._process
        running = process is not None and process.poll() is None
        return {
            "running": running,
            "pid": process.pid if process is not None and running else None,
            "returncode": None if process is None or running else process.returncode,
            "started_at": self._started_at,
            "command": self._last_command,
            "log_path": str(self.log_path),
        }

    def start(self, *, show_text: bool, report_ignored: bool) -> dict[str, Any]:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return self._status_unlocked()

            command = [
                sys.executable,
                str(self.root / "scripts" / "watch_notifications.py"),
                "--watch",
                "--history-database",
                str(self.history_path),
            ]
            if show_text:
                command.append("--show-text")
            if report_ignored:
                command.append("--report-ignored")

            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._append_log(
                "\n"
                f"=== {datetime.now().isoformat(timespec='seconds')} "
                f"starting watcher action=config show_text={str(show_text).lower()} ===\n"
            )
            environment = os.environ.copy()
            environment["PYTHONUNBUFFERED"] = "1"
            process = subprocess.Popen(
                command,
                cwd=self.root,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self._process = process
            self._started_at = datetime.now().isoformat(timespec="seconds")
            self._last_command = command
            self._last_show_text = show_text
            self._last_report_ignored = report_ignored
            self._reader = threading.Thread(
                target=self._copy_output,
                args=(process,),
                name="auto-reply-watcher-log",
                daemon=True,
            )
            self._reader.start()
            return self._status_unlocked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                return self._status_unlocked()
            self._append_log(
                f"\n=== {datetime.now().isoformat(timespec='seconds')} stopping watcher ===\n"
            )
            process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        with self._lock:
            self._append_log(
                f"=== {datetime.now().isoformat(timespec='seconds')} watcher stopped returncode={process.returncode} ===\n"
            )
            return self._status_unlocked()

    def restart_if_running(self) -> bool:
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                return False
            show_text = self._last_show_text
            report_ignored = self._last_report_ignored

        self.stop()
        self.start(show_text=show_text, report_ignored=report_ignored)
        return True

    def _copy_output(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                self._append_log(line)
        finally:
            process.stdout.close()
            returncode = process.wait()
            self._append_log(
                f"=== {datetime.now().isoformat(timespec='seconds')} watcher exited returncode={returncode} ===\n"
            )

    def _append_log(self, text: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(text)


def build_state(
    manager: WatcherManager,
    env_path: Path,
    contacts_path: Path,
    dedupe_path: Path,
    history_path: Path,
) -> dict[str, Any]:
    errors: dict[str, str] = {}
    load_dotenv(env_path, override=True)
    try:
        env = load_env_settings(env_path)
    except Exception as exc:  # pragma: no cover - defensive for malformed local files.
        errors["env"] = str(exc)
        env = {"path": str(env_path), "fields": [field.to_payload() for field in ENV_SETTING_FIELDS], "values": {}}
    try:
        contacts = load_contacts_payload(contacts_path)
        attach_history_counts(contacts, history_path)
    except Exception as exc:
        errors["contacts"] = str(exc)
        contacts = {"path": str(contacts_path), "default": {"system_prompt": ""}, "contacts": []}
    events = load_recent_events(dedupe_path)
    if events["error"]:
        errors["events"] = str(events["error"])
    wechat_history = probe_wechat_history_source().to_payload()
    return {
        "version": __version__,
        "project_root": str(PROJECT_ROOT),
        "env": env,
        "contacts": contacts,
        "wechat_history": wechat_history,
        "watcher": manager.status(),
        "log": {
            "path": str(manager.log_path),
            "tail": read_log_tail(manager.log_path),
        },
        "events": events,
        "errors": errors,
    }


def make_handler(
    manager: WatcherManager,
    env_path: Path,
    contacts_path: Path,
    dedupe_path: Path,
    history_path: Path,
) -> type[BaseHTTPRequestHandler]:
    class ConsoleRequestHandler(BaseHTTPRequestHandler):
        server_version = f"AutoReplyConsole/{__version__}"

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path in ("/", "/index.html") or parsed.path.startswith("/contacts/"):
                    body = INDEX_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/state":
                    self._send_json(
                        build_state(
                            manager,
                            env_path,
                            contacts_path,
                            dedupe_path,
                            history_path,
                        )
                    )
                    return
                if parsed.path.startswith("/api/contacts/"):
                    contact_name = unquote(parsed.path.removeprefix("/api/contacts/"))
                    self._send_json(
                        load_contact_detail(contacts_path, history_path, contact_name)
                    )
                    return
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, ContactConfigError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:  # pragma: no cover - keeps browser API useful on local failures.
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_HEAD(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html") or parsed.path.startswith("/contacts/"):
                body = INDEX_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return
            if parsed.path == "/api/state":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                payload = self._read_json()
                if parsed.path == "/api/settings/env":
                    values = payload.get("values", {})
                    if not isinstance(values, dict):
                        raise ValueError("values must be an object.")
                    update_env_file(env_path, values)
                    load_dotenv(env_path, override=True)
                    watcher_restarted = manager.restart_if_running()
                    response = build_state(
                        manager,
                        env_path,
                        contacts_path,
                        dedupe_path,
                        history_path,
                    )
                    response["watcher_restarted"] = watcher_restarted
                    self._send_json(response)
                    return
                if parsed.path == "/api/settings/contacts":
                    save_contacts_payload(contacts_path, payload)
                    watcher_restarted = manager.restart_if_running()
                    response = build_state(
                        manager,
                        env_path,
                        contacts_path,
                        dedupe_path,
                        history_path,
                    )
                    response["watcher_restarted"] = watcher_restarted
                    self._send_json(response)
                    return
                if parsed.path.startswith("/api/contacts/") and parsed.path.endswith(
                    "/settings"
                ):
                    contact_name = unquote(
                        parsed.path.removeprefix("/api/contacts/").removesuffix(
                            "/settings"
                        )
                    )
                    saved_contact = update_contact_settings(
                        contacts_path,
                        contact_name,
                        payload,
                    )
                    watcher_restarted = manager.restart_if_running()
                    self._send_json(
                        {
                            "contact": saved_contact,
                            "detail": load_contact_detail(
                                contacts_path, history_path, contact_name
                            ),
                            "watcher": manager.status(),
                            "watcher_restarted": watcher_restarted,
                        }
                    )
                    return
                if parsed.path.startswith("/api/messages/") and parsed.path.endswith("/actual-reply"):
                    message_id_text = parsed.path.removeprefix("/api/messages/").removesuffix("/actual-reply")
                    actual_reply = payload.get("actual_reply", "")
                    if not isinstance(actual_reply, str):
                        raise ValueError("actual_reply must be a string.")
                    with ConversationStore(history_path) as store:
                        store.update_actual_reply(int(message_id_text), actual_reply)
                    self._send_json({"ok": True})
                    return
                if parsed.path.startswith("/api/contacts/") and parsed.path.endswith("/sync-wechat"):
                    contact_name = unquote(
                        parsed.path.removeprefix("/api/contacts/").removesuffix(
                            "/sync-wechat"
                        )
                    )
                    profiles = ContactProfiles.from_file(contacts_path)
                    profile = next(
                        (
                            item
                            for item in profiles.contacts
                            if item.name == contact_name
                        ),
                        None,
                    )
                    if profile is None:
                        raise ValueError(f"Unknown contact: {contact_name}")
                    with ConversationStore(history_path) as store:
                        result = sync_profile_history(profile, store)
                    self._send_json(
                        {
                            "sync": result.to_payload(),
                            "detail": load_contact_detail(
                                contacts_path, history_path, contact_name
                            ),
                        }
                    )
                    return
                if parsed.path.startswith("/api/contacts/") and parsed.path.endswith("/replan"):
                    contact_name = unquote(
                        parsed.path.removeprefix("/api/contacts/").removesuffix(
                            "/replan"
                        )
                    )
                    result = replan_contact_reply(
                        contacts_path,
                        history_path,
                        contact_name,
                        env_path=env_path,
                    )
                    self._send_json(
                        {
                            "replan": result,
                            "detail": load_contact_detail(
                                contacts_path, history_path, contact_name
                            ),
                        }
                    )
                    return
                if parsed.path == "/api/watcher/start":
                    manager.start(
                        show_text=bool(payload.get("show_text", False)),
                        report_ignored=bool(payload.get("report_ignored", False)),
                    )
                    self._send_json(
                        build_state(
                            manager,
                            env_path,
                            contacts_path,
                            dedupe_path,
                            history_path,
                        )
                    )
                    return
                if parsed.path == "/api/watcher/stop":
                    manager.stop()
                    self._send_json(
                        build_state(
                            manager,
                            env_path,
                            contacts_path,
                            dedupe_path,
                            history_path,
                        )
                    )
                    return
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except (
                ValueError,
                ContactConfigError,
                ConfigurationError,
                LLMError,
                AutoSendGuardError,
                WeChatSendError,
            ) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:  # pragma: no cover - keeps browser API useful on local failures.
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(
                "%s - - [%s] %s\n"
                % (self.address_string(), self.log_date_time_string(), format % args)
            )

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length == 0:
                return {}
            raw_body = self.rfile.read(length)
            data = json.loads(raw_body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Request body must be a JSON object.")
            return data

        def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ConsoleRequestHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local Auto Reply web console.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--contacts-file", type=Path, default=DEFAULT_CONTACTS_PATH)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--dedupe-db", type=Path, default=DEFAULT_DEDUPE_PATH)
    parser.add_argument("--history-db", type=Path, default=DEFAULT_HISTORY_PATH)
    args = parser.parse_args(argv)

    manager = WatcherManager(
        PROJECT_ROOT,
        args.log_file.expanduser(),
        args.history_db.expanduser(),
    )
    handler = make_handler(
        manager,
        args.env_file.expanduser(),
        args.contacts_file.expanduser(),
        args.dedupe_db.expanduser(),
        args.history_db.expanduser(),
    )
    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{httpd.server_port}"
    print(f"Auto Reply web console: {url}", flush=True)
    print("Press Ctrl-C to stop the console.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping web console.")
        manager.stop()
        return 0
    finally:
        httpd.server_close()
    return 0


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AutoReply __APP_VERSION__ · Console</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f6f4ef;
      --panel: #fffdf8;
      --line: #d8d2c5;
      --text: #1f2428;
      --muted: #6f766f;
      --accent: #2e7d6b;
      --accent-2: #b45f3a;
      --danger: #b6403a;
      --input: #ffffff;
      --code: #171b1d;
      --code-line: #30383b;
      --shadow: 0 16px 40px rgba(34, 29, 20, 0.10);
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px;
      letter-spacing: 0;
    }
    button, input, select, textarea {
      font: inherit;
      letter-spacing: 0;
    }
    .app {
      min-height: 100vh;
      display: flex;
      flex-direction: column;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 16px 20px 12px;
      border-bottom: 1px solid var(--line);
      background: rgba(255, 253, 248, 0.94);
      position: sticky;
      top: 0;
      z-index: 5;
      backdrop-filter: blur(12px);
    }
    h1 {
      margin: 0;
      font-size: 20px;
      line-height: 1.2;
    }
    .path {
      color: var(--muted);
      font-size: 12px;
      margin-top: 4px;
      overflow-wrap: anywhere;
    }
    .runbar {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .status {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      min-height: 34px;
      padding: 0 11px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      white-space: nowrap;
    }
    .dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: var(--muted);
    }
    .dot.running { background: var(--accent); }
    .button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-height: 34px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--input);
      color: var(--text);
      padding: 0 12px;
      cursor: pointer;
    }
    .button.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: white;
    }
    .contact-hub-button {
      min-height: 38px;
      padding: 0 15px;
      background: #20322e;
      border-color: #20322e;
      color: white;
      font-weight: 700;
      box-shadow: 0 5px 14px rgba(32, 50, 46, 0.18);
    }
    .contact-hub-button[aria-disabled="true"] {
      opacity: 0.5;
      pointer-events: none;
      box-shadow: none;
    }
    .button.danger {
      color: var(--danger);
    }
    .button:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }
    .select-sm {
      min-height: 34px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--input);
      color: var(--text);
      padding: 0 30px 0 10px;
    }
    .check {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      color: var(--muted);
      min-height: 34px;
      white-space: nowrap;
    }
    main {
      flex: 1;
      display: grid;
      grid-template-columns: minmax(420px, 1.35fr) minmax(360px, 0.9fr);
      gap: 16px;
      padding: 16px 20px 20px;
      min-height: 0;
    }
    .panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: var(--shadow);
      min-width: 0;
    }
    .log-panel {
      display: grid;
      grid-template-rows: auto minmax(280px, 1fr) auto;
      height: calc(100vh - 112px);
      max-height: calc(100vh - 112px);
      min-height: calc(100vh - 112px);
      overflow: hidden;
    }
    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 14px;
      border-bottom: 1px solid var(--line);
    }
    .panel-title {
      font-weight: 700;
      line-height: 1.2;
    }
    .muted {
      color: var(--muted);
      font-size: 12px;
    }
    pre {
      margin: 0;
      padding: 14px;
      background: var(--code);
      color: #f4f1e9;
      overflow: auto;
      font-size: 12px;
      line-height: 1.55;
      white-space: pre-wrap;
      word-break: break-word;
      min-height: 0;
    }
    #logOutput {
      max-height: 100%;
      overflow-y: auto;
      overscroll-behavior: contain;
      scrollbar-gutter: stable;
    }
    .events {
      border-top: 1px solid var(--line);
      padding: 10px 14px 12px;
      max-height: 190px;
      overflow: auto;
    }
    main.contact-mode {
      grid-template-columns: 1fr;
      overflow: hidden;
    }
    main.contact-mode .log-panel,
    main.contact-mode .settings {
      display: none;
    }
    .contact-page {
      display: grid;
      grid-template-rows: auto auto auto minmax(0, 1fr);
      height: calc(100vh - 112px);
      min-height: 0;
      overflow: hidden;
    }
    .contact-toolbar {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px 14px;
      border-bottom: 1px solid var(--line);
      background: var(--panel);
      min-width: 0;
    }
    .contact-picker {
      display: grid;
      grid-template-columns: auto minmax(180px, 320px);
      align-items: center;
      gap: 8px;
      min-width: 0;
    }
    .contact-picker select {
      min-width: 0;
      font-weight: 600;
    }
    .contact-toolbar-meta {
      min-width: 0;
      margin-left: auto;
      text-align: right;
    }
    .contact-toolbar-meta .muted {
      max-width: min(42vw, 560px);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .contact-config {
      padding: 10px 14px;
      border-bottom: 1px solid var(--line);
      background: #fffdf8;
    }
    .contact-config-summary {
      display: flex;
      align-items: center;
      gap: 14px;
      min-width: 0;
    }
    .contact-config-name {
      min-width: 120px;
    }
    .contact-config-switches {
      display: flex;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
    }
    .contact-config-summary > .button {
      margin-left: auto;
      flex: 0 0 auto;
    }
    .contact-config-fields {
      display: grid;
      grid-template-columns: minmax(180px, 0.4fr) minmax(260px, 0.6fr);
      gap: 10px 12px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--line);
    }
    .contact-config-fields[hidden] { display: none; }
    .contact-config-fields .prompt-field { grid-column: 1 / -1; }
    .contact-config-fields textarea { min-height: 68px; }
    .contact-config-actions {
      grid-column: 1 / -1;
      display: flex;
      justify-content: flex-end;
    }
    .contact-detail-grid {
      display: grid;
      grid-template-columns: minmax(320px, 0.85fr) minmax(420px, 1.15fr);
      gap: 14px;
      padding: 14px;
      min-height: 0;
      overflow: hidden;
    }
    .detail-column {
      min-width: 0;
      min-height: 0;
      display: grid;
      grid-template-rows: auto minmax(0, 1fr);
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fffaf0;
    }
    .detail-column-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 12px;
      border-bottom: 1px solid var(--line);
      background: var(--panel);
      z-index: 1;
    }
    .message-list, .llm-list {
      display: grid;
      gap: 10px;
      padding: 12px;
      min-height: 0;
      overflow: auto;
      align-content: start;
    }
    .bubble {
      max-width: min(720px, 92%);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 9px 10px;
      background: var(--input);
    }
    .bubble.assistant {
      margin-left: auto;
      background: #e9f4f0;
      border-color: #b8d6cc;
    }
    .bubble-meta, .llm-meta {
      color: var(--muted);
      font-size: 11px;
      margin-bottom: 5px;
      overflow-wrap: anywhere;
    }
    .bubble-text {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      line-height: 1.45;
    }
    .actual-reply {
      display: grid;
      gap: 7px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid #cfe2dc;
    }
    .reply-status {
      color: var(--muted);
      font-size: 12px;
    }
    .llm-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--input);
      padding: 10px;
    }
    .llm-message {
      border-top: 1px solid #ebe4d8;
      padding-top: 8px;
      margin-top: 8px;
    }
    .llm-role {
      display: inline-flex;
      align-items: center;
      min-height: 22px;
      padding: 0 7px;
      border-radius: 6px;
      background: #20322e;
      color: white;
      font-size: 11px;
      margin-bottom: 5px;
    }
    .llm-content {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      line-height: 1.45;
      color: var(--text);
    }
    .raw-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      margin: 10px 0 6px;
    }
    .raw-box {
      width: 100%;
      min-height: 150px;
      max-height: 420px;
      resize: vertical;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfaf7;
      color: var(--text);
      padding: 9px 10px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      line-height: 1.5;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      overflow: auto;
      user-select: text;
    }
    .response-box {
      min-height: 76px;
      background: #e9f4f0;
      border-color: #b8d6cc;
    }
    .payload-box {
      min-height: 220px;
    }
    .empty-state {
      color: var(--muted);
      padding: 18px 12px;
      line-height: 1.5;
    }
    .source-status {
      margin: 10px 14px 0;
      padding: 9px 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fffaf0;
      color: var(--muted);
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .source-status.ok {
      color: #205c4d;
      border-color: #9ccabe;
      background: #eef8f4;
    }
    .source-status.bad {
      color: var(--danger);
      border-color: #e2b4ae;
      background: #fff5f2;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }
    th, td {
      text-align: left;
      border-bottom: 1px solid #e8e2d7;
      padding: 7px 6px;
      vertical-align: top;
    }
    th { color: var(--muted); font-weight: 600; }
    .settings {
      height: calc(100vh - 112px);
      max-height: calc(100vh - 112px);
      min-height: calc(100vh - 112px);
      display: grid;
      grid-template-rows: auto minmax(0, 1fr);
      overflow: hidden;
    }
    .tabs {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      padding: 12px;
      border-bottom: 1px solid var(--line);
    }
    .tab {
      min-height: 34px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--input);
      cursor: pointer;
    }
    .tab.active {
      background: #20322e;
      color: #fff;
      border-color: #20322e;
    }
    .tab-content {
      display: grid;
      grid-template-rows: auto minmax(0, 1fr);
      min-height: 0;
      overflow: hidden;
    }
    .tab-content > .error.global {
      margin: 10px 14px 0;
    }
    #envTab, #contactsTab {
      grid-row: 2;
      min-height: 0;
      height: 100%;
      overflow-y: auto;
      overscroll-behavior: contain;
      scrollbar-gutter: stable;
      padding: 14px;
    }
    .section-title {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin: 8px 0 10px;
      font-weight: 700;
    }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    .field {
      display: grid;
      gap: 6px;
      min-width: 0;
    }
    .field.full { grid-column: 1 / -1; }
    label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
    }
    input[type="text"], input[type="password"], input[type="number"], select, textarea {
      width: 100%;
      min-height: 36px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--input);
      color: var(--text);
      padding: 8px 10px;
      outline: none;
    }
    textarea {
      resize: vertical;
      min-height: 92px;
      line-height: 1.45;
    }
    input:focus, select:focus, textarea:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px rgba(46, 125, 107, 0.16);
    }
    .divider {
      border-top: 1px solid var(--line);
      margin: 16px 0;
    }
    .contact-item {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 12px;
      background: #fffaf0;
    }
    .contact-top {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
      gap: 10px;
      align-items: end;
    }
    .contact-tools {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .switch-row {
      display: flex;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
      margin: 10px 0;
    }
    .actions {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      margin-top: 14px;
      position: sticky;
      bottom: -14px;
      background: linear-gradient(to top, var(--panel) 75%, rgba(255, 253, 248, 0));
      padding: 12px 0 0;
    }
    .toast {
      position: fixed;
      left: 50%;
      bottom: 18px;
      transform: translateX(-50%);
      max-width: min(520px, calc(100vw - 32px));
      background: #20322e;
      color: #fff;
      padding: 10px 14px;
      border-radius: 8px;
      box-shadow: var(--shadow);
      display: none;
      z-index: 10;
    }
    .toast.show { display: block; }
    .error {
      color: var(--danger);
      font-size: 12px;
      margin-top: 8px;
      overflow-wrap: anywhere;
    }
    @media (max-width: 980px) {
      header { align-items: flex-start; flex-direction: column; }
      .runbar { justify-content: flex-start; }
      main { grid-template-columns: 1fr; }
      .contact-detail-grid { grid-template-columns: 1fr; }
      .log-panel {
        height: 520px;
        min-height: 520px;
        max-height: 520px;
      }
      .settings {
        height: 520px;
        min-height: 520px;
        max-height: 520px;
      }
    }
    @media (max-width: 620px) {
      main { padding: 12px; }
      header { padding: 14px 12px 10px; }
      .form-grid, .contact-top { grid-template-columns: 1fr; }
      .tabs { grid-template-columns: 1fr; }
      .actions { justify-content: stretch; }
      .actions .button { flex: 1; }
      .contact-toolbar { align-items: stretch; flex-wrap: wrap; }
      .contact-picker { flex: 1; grid-template-columns: 1fr; }
      .contact-toolbar-meta { display: none; }
      .contact-config-summary { align-items: flex-start; flex-wrap: wrap; }
      .contact-config-name { width: 100%; }
      .contact-config-summary > .button { margin-left: 0; }
      .contact-config-fields { grid-template-columns: 1fr; }
      .contact-config-fields .prompt-field,
      .contact-config-actions { grid-column: 1; }
    }
  </style>
</head>
<body>
  <div class="app">
    <header>
      <div>
        <h1>AutoReply <span class="muted">__APP_VERSION__</span></h1>
        <div class="path" id="projectRoot"></div>
      </div>
      <div class="runbar">
        <a class="button contact-hub-button" id="contactHubBtn" href="/" aria-disabled="true" title="打开人物详情"><span>↗</span><span>人物详情</span></a>
        <span class="status"><span class="dot" id="statusDot"></span><span id="statusText">读取中</span></span>
        <label class="check"><input type="checkbox" id="runShowText">日志显示正文</label>
        <label class="check"><input type="checkbox" id="runReportIgnored">报告忽略项</label>
        <button class="button primary" id="startBtn" title="启动 watcher"><span>▶</span><span>启动</span></button>
        <button class="button danger" id="stopBtn" title="停止 watcher"><span>■</span><span>停止</span></button>
      </div>
    </header>
    <main>
      <section class="panel log-panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">运行日志</div>
            <div class="muted" id="logPath"></div>
          </div>
          <label class="check"><input type="checkbox" id="autoScroll" checked>自动滚动</label>
        </div>
        <pre id="logOutput"></pre>
        <div class="events">
          <div class="panel-title">处理记录</div>
          <table>
            <thead><tr><th>时间</th><th>动作</th><th>会话哈希</th><th>事件</th></tr></thead>
            <tbody id="eventsBody"></tbody>
          </table>
        </div>
      </section>
      <aside class="panel settings">
        <nav class="tabs">
          <button class="tab active" data-tab="env">运行设置</button>
          <button class="tab" data-tab="contacts">联系人</button>
        </nav>
        <div class="tab-content">
          <section id="envTab"></section>
          <section id="contactsTab" hidden></section>
        </div>
      </aside>
      <section class="panel contact-page" id="contactPage" hidden></section>
    </main>
  </div>
  <div class="toast" id="toast"></div>
  <script>
    const state = {
      data: null,
      activeTab: "env",
      timer: null,
      activeContactName: null,
      contactDetail: null,
      detailRendered: false,
      detailContactName: null,
      detailSignature: null,
      contactConfigExpanded: false,
      contactConfigDraft: null,
      autoSyncAttemptedContacts: new Set(),
      autoSyncInFlightContactName: null,
      logInitialized: false,
      dirty: { env: false, contacts: false },
      rendered: { env: false, contacts: false }
    };
    const $ = (selector, root = document) => root.querySelector(selector);
    const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

    function escapeHtml(value) {
      return String(value ?? "").replace(/[&<>"']/g, char => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      })[char]);
    }

    function showToast(message, isError = false) {
      const toast = $("#toast");
      toast.textContent = message;
      toast.style.background = isError ? "#8f312d" : "#20322e";
      toast.classList.add("show");
      window.clearTimeout(showToast._timer);
      showToast._timer = window.setTimeout(() => toast.classList.remove("show"), 2600);
    }

    async function api(path, options = {}) {
      const response = await fetch(path, {
        ...options,
        headers: { "Content-Type": "application/json", ...(options.headers || {}) }
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "请求失败");
      return payload;
    }

    async function loadState({ quiet = false } = {}) {
      try {
        state.activeContactName = contactNameFromPath();
        state.data = await api("/api/state");
        if (state.activeContactName) {
          state.contactDetail = await api(`/api/contacts/${encodeURIComponent(state.activeContactName)}`);
        } else {
          state.contactDetail = null;
        }
        render();
      } catch (error) {
        if (!quiet) showToast(error.message, true);
      }
    }

    function render() {
      const data = state.data;
      if (!data) return;
      const detailMode = Boolean(state.activeContactName);
      $("#projectRoot").textContent = data.project_root;
      $("#logPath").textContent = data.log.path;
      renderContactHub(data.contacts?.contacts || []);
      renderStatus(data.watcher);
      renderLog(data.log.tail);
      renderEvents(data.events.events || []);
      renderErrors(data.errors || {});
      $("main").classList.toggle("contact-mode", detailMode);
      $("#contactPage").hidden = !detailMode;
      if (detailMode) {
        const signature = contactDetailSignature(
          state.contactDetail,
          state.data?.wechat_history,
          state.data?.contacts?.contacts
        );
        const shouldRenderDetail = !state.detailRendered
          || state.detailContactName !== state.activeContactName
          || state.detailSignature !== signature;
        if (shouldRenderDetail) {
          const initialContactRender = state.detailContactName !== state.activeContactName
            || !$("#contactMessages");
          const scrollState = initialContactRender ? null : captureContactPageScroll();
          renderContactPage(state.contactDetail);
          state.detailRendered = true;
          state.detailContactName = state.activeContactName;
          state.detailSignature = signature;
          restoreContactPageScroll(scrollState);
        }
        maybeAutoSyncContactDetail();
        return;
      }
      state.detailRendered = false;
      state.detailContactName = null;
      state.detailSignature = null;
      if (state.activeTab === "env" && (!state.dirty.env || !state.rendered.env)) renderEnv(data.env);
      if (state.activeTab === "contacts" && (!state.dirty.contacts || !state.rendered.contacts)) renderContacts(data.contacts);
    }

    function renderContactHub(contacts) {
      const button = $("#contactHubBtn");
      const names = (contacts || []).map(contact => contact.name).filter(Boolean);
      let storedName = "";
      try {
        storedName = window.localStorage.getItem("auto_reply_last_contact") || "";
      } catch (_error) {
        storedName = "";
      }
      const targetName = names.includes(state.activeContactName)
        ? state.activeContactName
        : names.includes(storedName)
          ? storedName
          : names[0] || "";
      if (!targetName) {
        button.href = "/";
        button.setAttribute("aria-disabled", "true");
        button.title = "暂无可查看的联系人";
        return;
      }
      if (state.activeContactName === targetName) {
        try {
          window.localStorage.setItem("auto_reply_last_contact", targetName);
        } catch (_error) {
          // The direct link still works when browser storage is unavailable.
        }
      }
      button.href = `/contacts/${encodeURIComponent(targetName)}`;
      button.removeAttribute("aria-disabled");
      button.title = `打开 ${targetName} 的人物详情`;
    }

    function contactDetailSignature(detail, source, contacts) {
      if (!detail) return "loading";
      const messages = (detail.messages || []).map(message => [
        message.id,
        message.role,
        message.created_at,
        message.delivered_at,
        message.source,
        message.content,
        message.draft_content,
        message.actual_content,
        message.actual_updated_at
      ]);
      const interactions = (detail.interactions || []).map(interaction => [
        interaction.id,
        interaction.created_at,
        interaction.model,
        interaction.action,
        interaction.request_messages_raw,
        interaction.request_payload_raw,
        interaction.response_text,
        interaction.error
      ]);
      return JSON.stringify({
        contact: {
          name: detail.contact?.name || state.activeContactName || "",
          aliases: detail.contact?.aliases || [],
          send_name: detail.contact?.send_name || "",
          reply_enabled: Boolean(detail.contact?.reply_enabled),
          auto_send: Boolean(detail.contact?.auto_send),
          system_prompt: detail.contact?.system_prompt || ""
        },
        database_path: detail.database_path || "",
        source_available: Boolean(source?.available),
        source_reason: source?.reason || "",
        contact_names: (contacts || []).map(contact => contact.name || ""),
        messages,
        interactions
      });
    }

    function captureContactPageScroll() {
      const root = $("#contactPage");
      const active = document.activeElement;
      return {
        panes: $$(".message-list, .llm-list", root).map(element => ({
          top: element.scrollTop,
          atBottom: element.scrollHeight - element.clientHeight - element.scrollTop <= 24
        })),
        rawBoxes: $$(".raw-box", root).map(element => element.scrollTop),
        activeRawIndex: active?.classList?.contains("raw-box") ? $$(".raw-box", root).indexOf(active) : -1,
        selectionStart: active?.classList?.contains("raw-box") ? active.selectionStart : null,
        selectionEnd: active?.classList?.contains("raw-box") ? active.selectionEnd : null
      };
    }

    function restoreContactPageScroll(scrollState) {
      window.requestAnimationFrame(() => {
        if (!scrollState) {
          const messages = $("#contactMessages");
          if (messages) messages.scrollTop = messages.scrollHeight;
          return;
        }
        $$(".message-list, .llm-list", $("#contactPage")).forEach((element, index) => {
          const pane = scrollState.panes?.[index];
          element.scrollTop = pane?.atBottom ? element.scrollHeight : pane?.top || 0;
        });
        const rawBoxes = $$(".raw-box", $("#contactPage"));
        rawBoxes.forEach((element, index) => {
          element.scrollTop = scrollState.rawBoxes[index] || 0;
        });
        if (scrollState.activeRawIndex >= 0 && rawBoxes[scrollState.activeRawIndex]) {
          const rawBox = rawBoxes[scrollState.activeRawIndex];
          rawBox.focus();
          if (scrollState.selectionStart !== null && scrollState.selectionEnd !== null) {
            rawBox.setSelectionRange(scrollState.selectionStart, scrollState.selectionEnd);
          }
        }
      });
    }

    function contactNameFromPath() {
      if (!window.location.pathname.startsWith("/contacts/")) return null;
      return decodeURIComponent(window.location.pathname.slice("/contacts/".length));
    }

    function renderStatus(watcher) {
      const running = Boolean(watcher.running);
      $("#statusDot").classList.toggle("running", running);
      $("#statusText").textContent = running ? `运行中 PID ${watcher.pid}` : "已停止";
      $("#startBtn").disabled = running;
      $("#stopBtn").disabled = !running;
    }

    function renderLog(text) {
      const pre = $("#logOutput");
      const next = text || "暂无日志。通过上方按钮启动 watcher，或把现有输出写入 data/auto_reply.log。";
      if (pre.textContent !== next) {
        const previousTop = pre.scrollTop;
        pre.textContent = next;
        const shouldScrollToBottom = !state.logInitialized || $("#autoScroll").checked;
        state.logInitialized = true;
        window.requestAnimationFrame(() => {
          pre.scrollTop = shouldScrollToBottom ? pre.scrollHeight : previousTop;
        });
      }
    }

    function renderEvents(events) {
      const rows = events.map(event => `
        <tr>
          <td>${escapeHtml(event.created_at)}</td>
          <td>${escapeHtml(event.action)}</td>
          <td>${escapeHtml(event.chat_hash)}</td>
          <td>${escapeHtml(event.fingerprint)}</td>
        </tr>`).join("");
      $("#eventsBody").innerHTML = rows || `<tr><td colspan="4" class="muted">暂无处理记录</td></tr>`;
    }

    function renderErrors(errors) {
      const current = $(".error.global");
      if (current) current.remove();
      const messages = Object.entries(errors).map(([key, value]) => `${key}: ${value}`);
      if (!messages.length) return;
      const div = document.createElement("div");
      div.className = "error global";
      div.textContent = messages.join("；");
      $(".tab-content").prepend(div);
    }

    function renderContactPage(detail) {
      const root = $("#contactPage");
      const selectedName = detail?.contact?.name || state.activeContactName || "";
      const contacts = state.data?.contacts?.contacts || [];
      const knownNames = new Set(contacts.map(contact => contact.name).filter(Boolean));
      const options = [
        ...contacts.map(contact => contact.name).filter(Boolean),
        ...(selectedName && !knownNames.has(selectedName) ? [selectedName] : [])
      ].map(name => `
        <option value="${escapeHtml(name)}" ${name === selectedName ? "selected" : ""}>${escapeHtml(name)}</option>
      `).join("");
      const toolbar = databasePath => `
        <div class="contact-toolbar">
          <a class="button" href="/" title="返回控制台"><span>←</span><span>控制台</span></a>
          <div class="contact-picker">
            <label for="contactSwitcher">当前联系人</label>
            <select id="contactSwitcher" ${options ? "" : "disabled"}>${options}</select>
          </div>
          <div class="contact-toolbar-meta">
            <div class="panel-title">联系人详情</div>
            <div class="muted" title="${escapeHtml(databasePath || "")}">${escapeHtml(databasePath || "正在读取历史记录")}</div>
          </div>
        </div>
      `;
      if (!detail) {
        root.innerHTML = `${toolbar("")}<div class="empty-state">正在读取联系人历史。</div>`;
        bindContactSwitcher();
        return;
      }
      const contact = detail.contact || {};
      const contactConfig = state.contactConfigDraft?.name === selectedName
        ? { ...contact, ...state.contactConfigDraft }
        : contact;
      const messages = detail.messages || [];
      const interactions = detail.interactions || [];
      const source = state.data?.wechat_history || {};
      const assistantMessages = messages.filter(message => message.role === "assistant");
      const actualReplies = assistantMessages.filter(message => message.actual_content);
      const actualSyncText = source.available
        ? "实际回复自动获取：可用 · watcher 会在生成回复前同步，也可以手动立即同步。"
        : "实际回复自动获取：不可用 · 当前只能读取通知中心里的对方新消息；微信聊天库不可直接读取，所以你手动在微信里发出的回复不会自动记录。";
      root.innerHTML = `
        ${toolbar(detail.database_path)}
        <section class="contact-config">
          <div class="contact-config-summary">
            <div class="contact-config-name">
              <div class="panel-title">${escapeHtml(contact.name || selectedName)}</div>
              <div class="muted">人物配置</div>
            </div>
            <div class="contact-config-switches">
              <label class="check" title="关闭后不再为此联系人调用 LLM">
                <input id="detailReplyEnabled" data-detail-toggle="reply_enabled" type="checkbox" ${contact.reply_enabled ? "checked" : ""}>
                启用自动回复
              </label>
              <label class="check" title="允许把生成的回复自动发送到微信">
                <input id="detailAutoSend" data-detail-toggle="auto_send" type="checkbox" ${contact.auto_send ? "checked" : ""}>
                自动发送到微信
              </label>
            </div>
            <button class="button" id="editContactConfigBtn" aria-expanded="${state.contactConfigExpanded ? "true" : "false"}">
              <span>✎</span><span>${state.contactConfigExpanded ? "收起配置" : "编辑配置"}</span>
            </button>
          </div>
          <div class="contact-config-fields" id="contactConfigFields" ${state.contactConfigExpanded ? "" : "hidden"}>
            <div class="field">
              <label for="detailSendName">发送名称</label>
              <input id="detailSendName" type="text" value="${escapeHtml(contactConfig.send_name || "")}">
            </div>
            <div class="field">
              <label for="detailAliases">别名 / chat_id</label>
              <textarea id="detailAliases">${escapeHtml((contactConfig.aliases || []).join("\n"))}</textarea>
            </div>
            <div class="field prompt-field">
              <label for="detailSystemPrompt">System Prompt</label>
              <textarea id="detailSystemPrompt">${escapeHtml(contactConfig.system_prompt || "")}</textarea>
            </div>
            <div class="contact-config-actions">
              <button class="button primary" id="saveContactConfigBtn"><span>✓</span><span>保存人物配置</span></button>
            </div>
          </div>
        </section>
        <div class="source-status ${source.available ? "ok" : "bad"}">
          微信历史源：${source.available ? "可读" : "不可直接读取"} · ${escapeHtml(source.reason || "")}
          <br>
          ${escapeHtml(actualSyncText)}
          <br>
          已记录实际回复：${actualReplies.length}/${assistantMessages.length}
        </div>
        <div class="contact-detail-grid">
          <section class="detail-column">
            <div class="detail-column-head">
              <div>
                <div class="panel-title">聊天历史</div>
                <div class="muted">${messages.length} 条已记录消息</div>
              </div>
              <button class="button" id="syncWechatBtn" title="从微信原生数据库同步聊天历史"><span>↻</span><span>同步微信历史</span></button>
            </div>
            <div class="message-list" id="contactMessages"></div>
          </section>
          <section class="detail-column">
            <div class="detail-column-head">
              <div>
                <div class="panel-title">最近一次发给 LLM 的内容</div>
                <div class="muted">${interactions.length ? "已记录最近一次请求" : "暂无请求"}</div>
              </div>
              <button class="button" id="replanBtn" title="重新生成并发送" ${interactions.length ? "" : "disabled"}><span>↻</span><span>Replan</span></button>
            </div>
            <div class="llm-list" id="llmInteractions"></div>
          </section>
        </div>
      `;
      bindContactSwitcher();
      bindContactSettings();
      $("#syncWechatBtn")?.addEventListener("click", () => syncWechatHistory());
      $("#replanBtn")?.addEventListener("click", () => replanReply());
      renderContactMessages(messages, source);
      renderLlmInteractions(interactions, contact);
    }

    function bindContactSwitcher() {
      $("#contactSwitcher")?.addEventListener("change", event => {
        const contactName = event.currentTarget.value;
        if (!contactName || contactName === state.activeContactName) return;
        window.location.assign(`/contacts/${encodeURIComponent(contactName)}`);
      });
    }

    function bindContactSettings() {
      $("#editContactConfigBtn")?.addEventListener("click", event => {
        state.contactConfigExpanded = !state.contactConfigExpanded;
        const fields = $("#contactConfigFields");
        if (fields) fields.hidden = !state.contactConfigExpanded;
        event.currentTarget.setAttribute("aria-expanded", String(state.contactConfigExpanded));
        const label = $("span:last-child", event.currentTarget);
        if (label) label.textContent = state.contactConfigExpanded ? "收起配置" : "编辑配置";
      });
      $$('[data-detail-toggle]').forEach(input => {
        input.addEventListener("change", () => saveContactDetailToggle(input));
      });
      $$("#detailSendName, #detailAliases, #detailSystemPrompt").forEach(input => {
        input.addEventListener("input", captureContactConfigDraft);
      });
      $("#saveContactConfigBtn")?.addEventListener("click", saveContactDetailSettings);
    }

    function captureContactConfigDraft() {
      state.contactConfigDraft = {
        name: state.activeContactName,
        send_name: $("#detailSendName").value,
        aliases: $("#detailAliases").value.split(/\n|,/).map(value => value.trim()).filter(Boolean),
        system_prompt: $("#detailSystemPrompt").value
      };
    }

    async function saveContactDetailToggle(input) {
      const replyInput = $("#detailReplyEnabled");
      const autoSendInput = $("#detailAutoSend");
      const updates = { [input.dataset.detailToggle]: input.checked };
      if (input.dataset.detailToggle === "reply_enabled" && !input.checked) {
        autoSendInput.checked = false;
        updates.auto_send = false;
      }
      if (input.dataset.detailToggle === "auto_send" && input.checked) {
        replyInput.checked = true;
        updates.reply_enabled = true;
      }
      await persistContactSettings(updates, { restoreOnError: true });
    }

    async function saveContactDetailSettings() {
      const button = $("#saveContactConfigBtn");
      if (button) button.disabled = true;
      const updates = {
        send_name: $("#detailSendName").value,
        aliases: $("#detailAliases").value.split(/\n|,/).map(value => value.trim()).filter(Boolean),
        system_prompt: $("#detailSystemPrompt").value,
        reply_enabled: $("#detailReplyEnabled").checked,
        auto_send: $("#detailAutoSend").checked
      };
      try {
        await persistContactSettings(updates, {
          restoreOnError: true,
          clearDraftOnSuccess: true
        });
      } finally {
        const currentButton = $("#saveContactConfigBtn");
        if (currentButton) currentButton.disabled = false;
      }
    }

    async function persistContactSettings(updates, options = {}) {
      const contactName = state.activeContactName;
      if (!contactName) return;
      $$('[data-detail-toggle]').forEach(input => { input.disabled = true; });
      try {
        const result = await api(`/api/contacts/${encodeURIComponent(contactName)}/settings`, {
          method: "POST",
          body: JSON.stringify(updates)
        });
        if (state.activeContactName === contactName) {
          if (options.clearDraftOnSuccess) state.contactConfigDraft = null;
          state.contactDetail = result.detail;
          state.data.watcher = result.watcher;
          replaceContactInState(result.contact);
          state.detailRendered = false;
          render();
        }
        showToast(result.watcher_restarted
          ? "人物配置已保存，watcher 已重启生效"
          : "人物配置已保存");
      } catch (error) {
        if (options.restoreOnError && state.activeContactName === contactName) {
          state.detailRendered = false;
          render();
        }
        showToast(error.message, true);
      } finally {
        $$('[data-detail-toggle]').forEach(input => { input.disabled = false; });
      }
    }

    function replaceContactInState(savedContact) {
      const contacts = state.data?.contacts?.contacts || [];
      const index = contacts.findIndex(contact => contact.name === savedContact?.name);
      if (index >= 0) contacts[index] = { ...contacts[index], ...savedContact };
    }

    function renderContactMessages(messages, source = {}) {
      const list = $("#contactMessages");
      if (!messages.length) {
        list.innerHTML = `<div class="empty-state">还没有这个联系人的聊天历史。启动 watcher 后，新处理的通知和模型草稿会记录在这里。</div>`;
        return;
      }
      list.innerHTML = messages.map(message => {
        if (message.message_type === "voice") {
          const statusText = message.transcription_status === "completed"
            ? `已转写${message.transcript_source ? " · " + message.transcript_source : ""}`
            : message.transcription_status === "failed"
              ? "转写失败，将按重试间隔再次尝试"
              : "等待语音数据或转写";
          const durationText = message.voice_duration_ms != null
            ? ` · ${(Number(message.voice_duration_ms) / 1000).toFixed(1)} 秒`
            : "";
          const roleText = message.role === "assistant" ? "我的语音" : "对方语音";
          const bubbleClass = message.role === "assistant" ? "assistant" : "user";
          return `
            <article class="bubble ${bubbleClass}">
              <div class="bubble-meta">${roleText}${durationText} · ${escapeHtml(message.native_created_at || message.delivered_at || message.created_at || "")} · ${escapeHtml(statusText)}</div>
              <div class="bubble-text">${escapeHtml(message.content || "（尚无转写文字）")}</div>
            </article>
          `;
        }
        if (message.role !== "assistant") {
          return `
            <article class="bubble user">
              <div class="bubble-meta">对方消息 · ${escapeHtml(message.native_created_at || message.delivered_at || message.created_at || "")} · ${escapeHtml(message.source || "")}</div>
              <div class="bubble-text">${escapeHtml(message.content || "")}</div>
            </article>
          `;
        }
        const draft = message.draft_content || message.content || "";
        const actual = message.actual_content || "";
        if (!message.draft_content && actual) {
          return `
            <article class="bubble assistant">
              <div class="bubble-meta">我的实际回复 · ${escapeHtml(message.native_created_at || message.delivered_at || message.created_at || "")} · ${escapeHtml(message.source || "")}</div>
              <div class="bubble-text">${escapeHtml(actual)}</div>
            </article>
          `;
        }
        const missingActualText = source.available
          ? "尚未同步到实际回复；发给 LLM 时会使用上方草稿替代"
          : "未获取到实际回复；发给 LLM 时会使用上方草稿替代";
        const actualStatus = actual
          ? `已自动同步实际回复${message.actual_updated_at ? " · " + escapeHtml(message.actual_updated_at) : ""}`
          : escapeHtml(missingActualText);
        return `
          <article class="bubble assistant">
            <div class="bubble-meta">助手草稿 · ${escapeHtml(message.created_at || "")} · ${escapeHtml(message.source || "")}</div>
            <div class="raw-label">草稿</div>
            <div class="bubble-text">${escapeHtml(draft)}</div>
            <div class="actual-reply">
              <div class="raw-label">实际回复</div>
              ${actual ? `<div class="bubble-text">${escapeHtml(actual)}</div>` : ""}
              <div class="reply-status">${actualStatus}</div>
            </div>
          </article>
        `;
      }).join("");
    }

    function maybeAutoSyncContactDetail() {
      const contactName = state.activeContactName;
      const source = state.data?.wechat_history || {};
      if (!contactName || !state.contactDetail || !source.available) return;
      if (state.autoSyncAttemptedContacts.has(contactName)) return;
      if (state.autoSyncInFlightContactName) return;
      state.autoSyncAttemptedContacts.add(contactName);
      syncWechatHistory({ silent: true, automatic: true });
    }

    async function syncWechatHistory(options = {}) {
      if (!state.activeContactName) return;
      const contactName = state.activeContactName;
      const button = $("#syncWechatBtn");
      state.autoSyncInFlightContactName = options.automatic ? contactName : state.autoSyncInFlightContactName;
      if (button) button.disabled = true;
      try {
        const result = await api(`/api/contacts/${encodeURIComponent(contactName)}/sync-wechat`, {
          method: "POST",
          body: JSON.stringify({})
        });
        if (state.activeContactName === contactName) {
          state.contactDetail = result.detail;
          state.detailRendered = false;
          render();
        }
        const sync = result.sync || {};
        if (!options.silent) {
          showToast(`微信历史已同步：新增 ${sync.inserted || 0}，匹配 ${sync.matched || 0}`);
        }
      } catch (error) {
        if (!options.silent) showToast(error.message, true);
      } finally {
        if (state.autoSyncInFlightContactName === contactName) {
          state.autoSyncInFlightContactName = null;
        }
        if (button) button.disabled = false;
      }
    }

    async function replanReply() {
      if (!state.activeContactName) return;
      const contactName = state.activeContactName;
      const button = $("#replanBtn");
      if (button) button.disabled = true;
      try {
        const result = await api(`/api/contacts/${encodeURIComponent(contactName)}/replan`, {
          method: "POST",
          body: JSON.stringify({})
        });
        if (state.activeContactName === contactName) {
          state.contactDetail = result.detail;
          state.detailRendered = false;
          render();
        }
        const replan = result.replan || {};
        const status = replan.verified ? "已重新生成并发送" : "已重新生成，发送未确认";
        showToast(`${status}：${replan.source || ""}`);
      } catch (error) {
        showToast(error.message, true);
      } finally {
        if (button) button.disabled = false;
      }
    }

    function renderLlmInteractions(interactions, contact) {
      const list = $("#llmInteractions");
      if (!interactions.length) {
        list.innerHTML = `<div class="empty-state">还没有发给 LLM 的请求。下一次这个联系人触发自动回复后，这里会显示完整 system / user / assistant messages。</div>`;
        return;
      }
      list.innerHTML = interactions.map(interaction => {
        const messagesRaw = formatJsonText(interaction.request_messages_raw, interaction.request_messages || []);
        const payloadRaw = formatJsonText(interaction.request_payload_raw, interaction.request_payload || {});
        return `
          <article class="llm-card">
            <div class="llm-meta">
              #${escapeHtml(interaction.id)} · ${escapeHtml(interaction.created_at || "")} · model=${escapeHtml(interaction.model || "")} · action=${escapeHtml(interaction.action || "")}
            </div>
            <div class="llm-meta">chat_id=${escapeHtml(interaction.chat_id || "")} · title=${escapeHtml(interaction.chat_title || contact.name || "")}</div>
            <div class="raw-label">原始 messages JSON（实际传给 LLM 的 messages 字段）</div>
            <textarea class="raw-box" readonly spellcheck="false">${escapeHtml(messagesRaw)}</textarea>
            <div class="raw-label">原始 request payload JSON（实际 POST 的 JSON body）</div>
            <textarea class="raw-box payload-box" readonly spellcheck="false">${escapeHtml(payloadRaw)}</textarea>
            <div class="raw-label">原始 response text</div>
            <textarea class="raw-box response-box" readonly spellcheck="false">${escapeHtml(interaction.response_text || "")}</textarea>
            ${interaction.error ? `<div class="error">${escapeHtml(interaction.error)}</div>` : ""}
          </article>
        `;
      }).join("");
    }

    function formatJsonText(rawValue, fallbackValue) {
      if (typeof rawValue === "string" && rawValue.trim()) {
        try {
          return JSON.stringify(JSON.parse(rawValue), null, 2);
        } catch (_error) {
          return rawValue;
        }
      }
      return JSON.stringify(fallbackValue, null, 2);
    }

    function groupedFields(env) {
      const groups = new Map();
      for (const field of env.fields || []) {
        if (!groups.has(field.section)) groups.set(field.section, []);
        groups.get(field.section).push(field);
      }
      return groups;
    }

    function renderEnv(env) {
      const root = $("#envTab");
      const focused = document.activeElement?.dataset?.key;
      root.innerHTML = "";
      for (const [section, fields] of groupedFields(env)) {
        const title = document.createElement("div");
        title.className = "section-title";
        title.textContent = section;
        root.appendChild(title);
        const grid = document.createElement("div");
        grid.className = "form-grid";
        for (const field of fields) grid.appendChild(renderEnvField(field, env.values[field.key] || {}));
        root.appendChild(grid);
        const divider = document.createElement("div");
        divider.className = "divider";
        root.appendChild(divider);
      }
      const actions = document.createElement("div");
      actions.className = "actions";
      actions.innerHTML = `<button class="button primary" id="saveEnvBtn"><span>✓</span><span>保存运行设置</span></button>`;
      root.appendChild(actions);
      $("#saveEnvBtn").addEventListener("click", saveEnv);
      bindDirty(root, "env");
      state.rendered.env = true;
      if (focused) $(`[data-key="${CSS.escape(focused)}"]`)?.focus();
    }

    function renderEnvField(field, record) {
      const wrapper = document.createElement("div");
      wrapper.className = "field";
      if (field.input_type === "textarea" || field.key === "NOTIFICATION_DB_PATH" || field.key === "CONTACTS_CONFIG") wrapper.classList.add("full");
      const id = `env_${field.key}`;
      const value = record.value ?? field.default ?? "";
      const configured = Boolean(record.configured);
      let input = "";
      if (field.input_type === "checkbox") {
        input = `<label class="check"><input id="${id}" data-key="${field.key}" type="checkbox" ${String(value).toLowerCase() === "true" ? "checked" : ""}>启用</label>`;
      } else if (field.input_type === "select") {
        input = `<select id="${id}" data-key="${field.key}">
          ${(field.choices || []).map(choice => `<option value="${escapeHtml(choice)}" ${choice === value ? "selected" : ""}>${escapeHtml(choice)}</option>`).join("")}
        </select>`;
      } else if (field.input_type === "textarea") {
        input = `<textarea id="${id}" data-key="${field.key}">${escapeHtml(value)}</textarea>`;
      } else {
        const type = field.input_type === "password" ? "password" : field.input_type === "number" ? "number" : "text";
        const step = field.input_type === "number" ? ` step="${field.value_kind === "int" ? "1" : "0.1"}"` : "";
        const placeholder = field.secret ? (configured ? "已设置，留空不修改" : "未设置") : "";
        input = `<input id="${id}" data-key="${field.key}" type="${type}" value="${field.secret ? "" : escapeHtml(value)}" placeholder="${placeholder}"${step}>`;
      }
      wrapper.innerHTML = `<label for="${id}">${escapeHtml(field.label)}</label>${input}`;
      return wrapper;
    }

    async function saveEnv() {
      const values = {};
      for (const field of state.data.env.fields) {
        const input = $(`[data-key="${CSS.escape(field.key)}"]`, $("#envTab"));
        if (!input) continue;
        if (field.input_type === "checkbox") {
          values[field.key] = input.checked;
        } else if (field.secret && !input.value) {
          continue;
        } else {
          values[field.key] = input.value;
        }
      }
      try {
        state.data = await api("/api/settings/env", { method: "POST", body: JSON.stringify({ values }) });
        const watcherRestarted = Boolean(state.data.watcher_restarted);
        state.dirty.env = false;
        state.rendered.env = false;
        render();
        showToast(watcherRestarted ? "运行设置已保存，watcher 已重启生效" : "运行设置已保存");
      } catch (error) {
        showToast(error.message, true);
      }
    }

    function renderContacts(contacts) {
      const root = $("#contactsTab");
      root.innerHTML = `
        <div class="field full">
          <label for="defaultPrompt">默认系统提示词</label>
          <textarea id="defaultPrompt">${escapeHtml(contacts.default?.system_prompt || "")}</textarea>
        </div>
        <div class="divider"></div>
        <div class="section-title">
          <span>联系人配置</span>
          <button class="button" id="addContactBtn"><span>＋</span><span>新增</span></button>
        </div>
        <div id="contactList"></div>
        <div class="actions">
          <button class="button primary" id="saveContactsBtn"><span>✓</span><span>保存联系人</span></button>
        </div>
      `;
      const list = $("#contactList");
      for (const [index, contact] of (contacts.contacts || []).entries()) {
        list.appendChild(renderContactItem(contact, index));
      }
      $("#addContactBtn").addEventListener("click", () => {
        state.dirty.contacts = true;
        list.appendChild(renderContactItem({
          name: "",
          aliases: [],
          send_name: "",
          reply_enabled: true,
          auto_send: false,
          system_prompt: ""
        }, Date.now()));
      });
      $("#saveContactsBtn").addEventListener("click", saveContacts);
      bindDirty(root, "contacts");
      state.rendered.contacts = true;
    }

    function renderContactItem(contact, index) {
      const node = document.createElement("div");
      node.className = "contact-item";
      node.dataset.contact = String(index);
      const history = contact.history || { messages: 0, interactions: 0 };
      const contactHref = contact.name ? `/contacts/${encodeURIComponent(contact.name)}` : "#";
      node.innerHTML = `
        <div class="contact-top">
          <div class="field">
            <label>配置名称</label>
            <input type="text" data-contact-field="name" value="${escapeHtml(contact.name || "")}">
          </div>
          <div class="field">
            <label>发送名称</label>
            <input type="text" data-contact-field="send_name" value="${escapeHtml(contact.send_name || "")}">
          </div>
          <div class="contact-tools">
            <a class="button" href="${escapeHtml(contactHref)}" title="打开联系人历史"><span>↗</span><span>历史</span></a>
            <button class="button danger" data-remove-contact title="删除联系人"><span>×</span></button>
          </div>
        </div>
        <div class="muted" style="margin-top:8px">已记录 ${escapeHtml(history.messages || 0)} 条消息，${escapeHtml(history.interactions || 0)} 次 LLM 请求</div>
        <div class="switch-row">
          <label class="check"><input type="checkbox" data-contact-field="reply_enabled" ${contact.name ? 'data-autosave-contact="true"' : ""} ${contact.reply_enabled ? "checked" : ""}>启用自动回复</label>
          <label class="check"><input type="checkbox" data-contact-field="auto_send" ${contact.name ? 'data-autosave-contact="true"' : ""} ${contact.auto_send ? "checked" : ""}>自动发送到微信</label>
        </div>
        <div class="field full">
          <label>别名 / chat_id</label>
          <textarea data-contact-field="aliases">${escapeHtml((contact.aliases || []).join("\n"))}</textarea>
        </div>
        <div class="field full" style="margin-top:10px">
          <label>系统提示词</label>
          <textarea data-contact-field="system_prompt">${escapeHtml(contact.system_prompt || "")}</textarea>
        </div>
      `;
      $("[data-remove-contact]", node).addEventListener("click", () => {
        state.dirty.contacts = true;
        node.remove();
      });
      if (contact.name) {
        $$('[data-autosave-contact]', node).forEach(input => {
          input.addEventListener("change", () => saveContactListToggle(contact.name, node, input));
        });
      }
      return node;
    }

    async function saveContactListToggle(contactName, node, input) {
      const replyInput = $('[data-contact-field="reply_enabled"]', node);
      const autoSendInput = $('[data-contact-field="auto_send"]', node);
      const savedContact = (state.data?.contacts?.contacts || [])
        .find(contact => contact.name === contactName);
      const updates = { [input.dataset.contactField]: input.checked };
      if (input.dataset.contactField === "reply_enabled" && !input.checked) {
        autoSendInput.checked = false;
        updates.auto_send = false;
      }
      if (input.dataset.contactField === "auto_send" && input.checked) {
        replyInput.checked = true;
        updates.reply_enabled = true;
      }
      replyInput.disabled = true;
      autoSendInput.disabled = true;
      try {
        const result = await api(`/api/contacts/${encodeURIComponent(contactName)}/settings`, {
          method: "POST",
          body: JSON.stringify(updates)
        });
        state.data.watcher = result.watcher;
        replaceContactInState(result.contact);
        renderStatus(result.watcher);
        showToast(result.watcher_restarted
          ? "联系人开关已保存，watcher 已重启生效"
          : "联系人开关已保存");
      } catch (error) {
        replyInput.checked = Boolean(savedContact?.reply_enabled);
        autoSendInput.checked = Boolean(savedContact?.auto_send);
        showToast(error.message, true);
      } finally {
        replyInput.disabled = false;
        autoSendInput.disabled = false;
      }
    }

    async function saveContacts() {
      const payload = {
        default: { system_prompt: $("#defaultPrompt").value },
        contacts: $$(".contact-item", $("#contactList")).map(item => ({
          name: $('[data-contact-field="name"]', item).value,
          send_name: $('[data-contact-field="send_name"]', item).value,
          reply_enabled: $('[data-contact-field="reply_enabled"]', item).checked,
          auto_send: $('[data-contact-field="auto_send"]', item).checked,
          aliases: $('[data-contact-field="aliases"]', item).value.split(/\n|,/).map(v => v.trim()).filter(Boolean),
          system_prompt: $('[data-contact-field="system_prompt"]', item).value
        }))
      };
      try {
        state.data = await api("/api/settings/contacts", { method: "POST", body: JSON.stringify(payload) });
        const watcherRestarted = Boolean(state.data.watcher_restarted);
        state.dirty.contacts = false;
        state.rendered.contacts = false;
        render();
        showToast(watcherRestarted ? "联系人配置已保存，watcher 已重启生效" : "联系人配置已保存");
      } catch (error) {
        showToast(error.message, true);
      }
    }

    function bindDirty(root, name) {
      if (root.dataset.dirtyBound === name) return;
      root.dataset.dirtyBound = name;
      root.addEventListener("input", event => {
        if (!event.target.dataset.autosaveContact) state.dirty[name] = true;
      });
      root.addEventListener("change", event => {
        if (!event.target.dataset.autosaveContact) state.dirty[name] = true;
      });
    }

    async function startWatcher() {
      try {
        state.data = await api("/api/watcher/start", {
          method: "POST",
          body: JSON.stringify({
            show_text: $("#runShowText").checked,
            report_ignored: $("#runReportIgnored").checked
          })
        });
        render();
        showToast("watcher 已启动");
      } catch (error) {
        showToast(error.message, true);
      }
    }

    async function stopWatcher() {
      try {
        state.data = await api("/api/watcher/stop", { method: "POST", body: "{}" });
        render();
        showToast("watcher 已停止");
      } catch (error) {
        showToast(error.message, true);
      }
    }

    $$(".tab").forEach(button => {
      button.addEventListener("click", () => {
        state.activeTab = button.dataset.tab;
        $$(".tab").forEach(tab => tab.classList.toggle("active", tab === button));
        $("#envTab").hidden = state.activeTab !== "env";
        $("#contactsTab").hidden = state.activeTab !== "contacts";
        render();
      });
    });
    $("#startBtn").addEventListener("click", startWatcher);
    $("#stopBtn").addEventListener("click", stopWatcher);
    loadState();
    state.timer = window.setInterval(() => loadState({ quiet: true }), 2000);
  </script>
</body>
</html>
""".replace("__APP_VERSION__", __version__)


if __name__ == "__main__":
    raise SystemExit(main())
