#!/usr/bin/env python3
"""Capture the current WeChat window and inspect local OCR results."""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import OCRConfig  # noqa: E402
from app.wechat.capture import (  # noqa: E402
    CaptureError,
    capture_window,
    locate_wechat_window,
)
from app.wechat.ocr import OCRError, OCRItem, scan_chat_image  # noqa: E402


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inspect the current WeChat chat using local macOS Vision OCR."
    )
    parser.add_argument("--process-name", default="WeChat")
    parser.add_argument(
        "--activate",
        action="store_true",
        help="bring WeChat to the current desktop before capturing",
    )
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="show recognized text; may reveal private messages",
    )
    parser.add_argument(
        "--keep-image",
        action="store_true",
        help="keep the private debug screenshot at data/ocr_debug.png",
    )
    return parser.parse_args(argv)


def rendered_text(text: str, show_text: bool) -> str:
    return repr(text) if show_text else f"<redacted:{len(text)} chars>"


def print_item(item: OCRItem, show_text: bool) -> None:
    print(
        f"  [{item.direction:8}] top={item.top:.3f} "
        f"x={item.x:.3f} confidence={item.confidence:.2f} "
        f"text={rendered_text(item.text, show_text)}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    config = OCRConfig.from_env()

    try:
        window = locate_wechat_window(
            args.process_name, activate=args.activate
        )
        with tempfile.TemporaryDirectory(prefix="wechat-ocr-") as directory:
            screenshot = capture_window(window, Path(directory) / "wechat.png")
            scan = scan_chat_image(
                screenshot,
                languages=config.languages,
                min_confidence=config.min_confidence,
            )
            if args.keep_image:
                kept_image = ROOT / "data" / "ocr_debug.png"
                kept_image.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(screenshot, kept_image)
                print(f"debug image: {kept_image}")
    except (CaptureError, OCRError) as exc:
        print(f"OCR probe failed: {exc}", file=sys.stderr)
        return 1

    print("WeChat local OCR probe (read-only)")
    print(
        f"window: id={window.window_id} size={window.width:.0f}x{window.height:.0f}"
    )
    print(f"chat title: {rendered_text(scan.title, args.show_text)}")
    print(f"recognized message-region items: {len(scan.message_items)}")
    for item in scan.message_items:
        print_item(item, args.show_text)
    print(
        "input text: "
        + (
            rendered_text(scan.input_text, args.show_text)
            if scan.input_text
            else "empty"
        )
    )

    incoming = scan.latest_incoming
    print("\nLatest incoming candidate")
    if incoming is None:
        print("  none")
        return 2
    print_item(incoming, args.show_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
