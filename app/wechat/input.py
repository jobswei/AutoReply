from __future__ import annotations

import time
from typing import Literal

import Quartz
from AppKit import (
    NSPasteboard,
    NSPasteboardItem,
    NSPasteboardTypeString,
    NSWorkspace,
)

from app.wechat.capture import WindowInfo


SendKey = Literal["enter", "cmd-enter"]


class WeChatInputError(RuntimeError):
    """Raised when a click or keyboard event cannot be posted safely."""


def window_point(window: WindowInfo, x_ratio: float, y_ratio: float) -> tuple[float, float]:
    if not 0.0 <= x_ratio <= 1.0 or not 0.0 <= y_ratio <= 1.0:
        raise ValueError("Window point ratios must be between 0 and 1.")
    return (
        window.x + window.width * x_ratio,
        window.y + window.height * y_ratio,
    )


def click_chat_row(window: WindowInfo, row_y: float) -> None:
    _ensure_frontmost(window)
    _click(window_point(window, 0.20, row_y))


def select_chat_by_search(window: WindowInfo, search_name: str) -> None:
    query = search_name.strip()
    if not query:
        raise WeChatInputError("Refusing to search for an empty contact name.")

    _ensure_frontmost(window)
    _post_key(3, flags=Quartz.kCGEventFlagMaskCommand)  # Command-F
    time.sleep(0.2)
    _ensure_frontmost(window)
    _post_key(0, flags=Quartz.kCGEventFlagMaskCommand)  # Command-A
    _paste_text(query)
    time.sleep(0.8)
    _ensure_frontmost(window)
    _post_key(36)


def type_reply(
    window: WindowInfo,
    reply_text: str,
    *,
    send: bool,
    send_key: SendKey = "enter",
) -> None:
    text = reply_text.strip()
    if not text:
        raise WeChatInputError("Refusing to type an empty reply.")
    if send_key not in ("enter", "cmd-enter"):
        raise WeChatInputError(f"Unsupported send key: {send_key}")

    _ensure_frontmost(window)
    _click(window_point(window, 0.67, 0.86))
    time.sleep(0.15)
    _ensure_frontmost(window)
    _paste_text(text)
    if send:
        time.sleep(0.1)
        press_send(window, send_key=send_key)


def press_send(window: WindowInfo, *, send_key: SendKey = "enter") -> None:
    if send_key not in ("enter", "cmd-enter"):
        raise WeChatInputError(f"Unsupported send key: {send_key}")
    _ensure_frontmost(window)
    flags = Quartz.kCGEventFlagMaskCommand if send_key == "cmd-enter" else 0
    _post_key(36, flags=flags)


def _ensure_frontmost(window: WindowInfo) -> None:
    application = NSWorkspace.sharedWorkspace().frontmostApplication()
    if application is None or application.processIdentifier() != window.owner_pid:
        raise WeChatInputError(
            "WeChat is not the frontmost application; refusing to post input events."
        )


def _click(point: tuple[float, float]) -> None:
    down = Quartz.CGEventCreateMouseEvent(
        None,
        Quartz.kCGEventLeftMouseDown,
        point,
        Quartz.kCGMouseButtonLeft,
    )
    up = Quartz.CGEventCreateMouseEvent(
        None,
        Quartz.kCGEventLeftMouseUp,
        point,
        Quartz.kCGMouseButtonLeft,
    )
    if down is None or up is None:
        raise WeChatInputError("macOS could not create a mouse event.")
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


def _post_key(key_code: int, *, flags: int = 0) -> None:
    down = Quartz.CGEventCreateKeyboardEvent(None, key_code, True)
    up = Quartz.CGEventCreateKeyboardEvent(None, key_code, False)
    if down is None or up is None:
        raise WeChatInputError("macOS could not create a keyboard event.")
    if flags:
        Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventSetFlags(up, flags)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


def _paste_text(text: str) -> None:
    pasteboard = NSPasteboard.generalPasteboard()
    snapshot: list[dict[object, object]] = []
    for item in pasteboard.pasteboardItems() or []:
        values: dict[object, object] = {}
        for value_type in item.types() or []:
            data = item.dataForType_(value_type)
            if data is not None:
                values[value_type] = data
        snapshot.append(values)

    pasteboard.clearContents()
    if not pasteboard.setString_forType_(text, NSPasteboardTypeString):
        _restore_pasteboard(pasteboard, snapshot)
        raise WeChatInputError("macOS could not place reply text on the clipboard.")
    try:
        _post_key(9, flags=Quartz.kCGEventFlagMaskCommand)  # Command-V
        time.sleep(0.1)
    finally:
        _restore_pasteboard(pasteboard, snapshot)


def _restore_pasteboard(
    pasteboard: object,
    snapshot: list[dict[object, object]],
) -> None:
    pasteboard.clearContents()
    restored_items: list[object] = []
    for values in snapshot:
        item = NSPasteboardItem.alloc().init()
        for value_type, data in values.items():
            item.setData_forType_(data, value_type)
        restored_items.append(item)
    if restored_items:
        pasteboard.writeObjects_(restored_items)
