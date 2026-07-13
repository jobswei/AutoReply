#!/usr/bin/env python3
"""Verify one configured WeChat send route without typing or sending."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ConfigurationError, OCRConfig  # noqa: E402
from app.contacts import ContactConfigError, ContactProfiles  # noqa: E402
from app.wechat.sender import WeChatSendError, WeChatUISender  # noqa: E402


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Open and verify a configured WeChat contact by send_name. The "
            "probe never types a reply or presses the send key."
        )
    )
    parser.add_argument("--profile", required=True, help="contacts.toml profile name")
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument("--show-text", action="store_true")
    return parser.parse_args(argv)


def displayed(value: str, show_text: bool) -> str:
    return repr(value) if show_text else f"<redacted:{len(value)} chars>"


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        profiles = ContactProfiles.from_env()
        profile = next(
            (item for item in profiles.whitelisted if item.name == args.profile),
            None,
        )
        if profile is None:
            raise ContactConfigError(
                "The requested profile is not present in the reply whitelist."
            )
        if profile.send_name is None:
            raise ContactConfigError(
                "The requested profile has no send_name in contacts.toml."
            )

        sender = WeChatUISender(
            process_name=args.process_name,
            ocr_config=OCRConfig.from_env(),
            send_key="enter",
        )
        detected_title = sender.inspect_route(profile.send_name)
    except (
        ConfigurationError,
        ContactConfigError,
        WeChatSendError,
    ) as exc:
        print(f"Send-route probe failed: {exc}", file=sys.stderr)
        return 1

    print("WeChat send route verified (no text was typed or sent)")
    print(f"  profile: {displayed(profile.name, args.show_text)}")
    print(f"  send_name: {displayed(profile.send_name, args.show_text)}")
    print(f"  detected title: {displayed(detected_title, args.show_text)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
