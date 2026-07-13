from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


DEFAULT_SYSTEM_PROMPT = """对方是你的普通私人联系人。回复要自然、简短、友善，像日常微信聊天；
不要使用客服腔，不要过度热情，不要编造尚未确认的安排或经历。"""


class ContactConfigError(ValueError):
    """Raised when contacts.toml is malformed."""


@dataclass(frozen=True)
class ContactProfile:
    name: str
    aliases: tuple[str, ...]
    system_prompt: str
    send_name: str | None = None
    reply_enabled: bool = False
    auto_send: bool = False
    is_default: bool = False


@dataclass(frozen=True)
class ContactProfiles:
    default: ContactProfile
    contacts: tuple[ContactProfile, ...]

    @classmethod
    def from_file(cls, path: Path) -> "ContactProfiles":
        if not path.is_file():
            raise ContactConfigError(
                f"Contact prompt file does not exist: {path}. "
                "Create it from contacts.example.toml."
            )
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ContactConfigError(f"Could not read {path}: {exc}") from exc

        default_data = data.get("default", {})
        if not isinstance(default_data, dict):
            raise ContactConfigError("[default] must be a TOML table.")
        default_prompt = _required_prompt(
            default_data.get("system_prompt", DEFAULT_SYSTEM_PROMPT),
            "default",
        )
        default = ContactProfile(
            name="default",
            aliases=(),
            system_prompt=default_prompt,
            is_default=True,
        )

        contacts_data = data.get("contacts", {})
        if not isinstance(contacts_data, dict):
            raise ContactConfigError("[contacts] must contain named TOML tables.")

        contacts: list[ContactProfile] = []
        occupied_aliases: dict[str, str] = {}
        for name, raw_profile in contacts_data.items():
            if not isinstance(raw_profile, dict):
                raise ContactConfigError(
                    f"Contact profile {name!r} must be a TOML table."
                )
            aliases = _aliases(raw_profile.get("aliases", []), str(name))
            profile = ContactProfile(
                name=str(name),
                aliases=aliases,
                system_prompt=_required_prompt(
                    raw_profile.get("system_prompt"), str(name)
                ),
                send_name=_optional_nonempty_string(
                    raw_profile.get("send_name"),
                    str(name),
                    "send_name",
                ),
                reply_enabled=_optional_bool(
                    raw_profile.get("reply_enabled", True),
                    str(name),
                    "reply_enabled",
                ),
                auto_send=_optional_bool(
                    raw_profile.get("auto_send", False),
                    str(name),
                    "auto_send",
                ),
            )
            if profile.auto_send and not profile.reply_enabled:
                raise ContactConfigError(
                    f"Contact profile {profile.name!r} cannot enable auto_send "
                    "while reply_enabled is false."
                )
            if profile.auto_send and profile.send_name is None:
                raise ContactConfigError(
                    f"Contact profile {profile.name!r} requires send_name when "
                    "auto_send is true."
                )
            routing_names = (
                (profile.send_name,) if profile.send_name is not None else ()
            )
            for alias in (profile.name, *profile.aliases, *routing_names):
                normalized = normalize_contact_name(alias)
                if not normalized:
                    raise ContactConfigError(
                        f"Contact profile {profile.name!r} has an empty alias."
                    )
                previous = occupied_aliases.get(normalized)
                if previous and previous != profile.name:
                    raise ContactConfigError(
                        f"Alias {alias!r} is shared by {previous!r} and "
                        f"{profile.name!r}."
                    )
                occupied_aliases[normalized] = profile.name
            contacts.append(profile)

        return cls(default=default, contacts=tuple(contacts))

    @classmethod
    def from_env(cls) -> "ContactProfiles":
        load_dotenv()
        path = Path(os.getenv("CONTACTS_CONFIG", "contacts.toml")).expanduser()
        return cls.from_file(path)

    def resolve(self, detected_title: str) -> ContactProfile:
        normalized_title = normalize_contact_name(detected_title)
        if not normalized_title:
            return self.default
        for profile in self.contacts:
            routing_names = (
                (profile.send_name,) if profile.send_name is not None else ()
            )
            for candidate in (profile.name, *profile.aliases, *routing_names):
                normalized_candidate = normalize_contact_name(candidate)
                if normalized_candidate == normalized_title:
                    return profile
        return self.default

    def resolve_whitelisted(self, detected_title: str) -> ContactProfile | None:
        profile = self.resolve(detected_title)
        if profile.is_default or not profile.reply_enabled:
            return None
        return profile

    @property
    def whitelisted(self) -> tuple[ContactProfile, ...]:
        return tuple(profile for profile in self.contacts if profile.reply_enabled)


def normalize_contact_name(value: str) -> str:
    return "".join(character.casefold() for character in value if character.isalnum())


def _required_prompt(value: Any, profile_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContactConfigError(
            f"Contact profile {profile_name!r} requires a non-empty system_prompt."
        )
    return value.strip()


def _aliases(value: Any, profile_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ContactConfigError(
            f"Contact profile {profile_name!r} aliases must be a list of strings."
        )
    return tuple(item.strip() for item in value)


def _optional_bool(value: Any, profile_name: str, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ContactConfigError(
            f"Contact profile {profile_name!r} {field_name} must be true or false."
        )
    return value


def _optional_nonempty_string(
    value: Any,
    profile_name: str,
    field_name: str,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContactConfigError(
            f"Contact profile {profile_name!r} {field_name} must be a "
            "non-empty string."
        )
    return value.strip()
