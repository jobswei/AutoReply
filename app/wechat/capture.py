from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import Quartz
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXValueGetType,
    AXValueGetValue,
)
from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication


class CaptureError(RuntimeError):
    """Raised when the WeChat window cannot be found or captured."""


@dataclass(frozen=True)
class WindowInfo:
    window_id: int
    owner_pid: int
    width: float
    height: float
    x: float
    y: float
    on_screen: bool

    @property
    def area(self) -> float:
        return self.width * self.height


def find_process_ids(process_name: str = "WeChat") -> list[int]:
    result = subprocess.run(
        ["/usr/bin/pgrep", "-x", process_name],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise CaptureError(f"Could not inspect processes: {detail}")
    return [int(line) for line in result.stdout.splitlines() if line.strip()]


def activate_process(pid: int) -> None:
    application = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if application is None:
        raise CaptureError(f"WeChat PID {pid} stopped before it could be activated.")
    application.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    time.sleep(0.4)


def _window_info(raw: dict[str, Any], on_screen: bool) -> WindowInfo | None:
    try:
        bounds = dict(raw[Quartz.kCGWindowBounds])
        return WindowInfo(
            window_id=int(raw[Quartz.kCGWindowNumber]),
            owner_pid=int(raw[Quartz.kCGWindowOwnerPID]),
            width=float(bounds["Width"]),
            height=float(bounds["Height"]),
            x=float(bounds["X"]),
            y=float(bounds["Y"]),
            on_screen=on_screen,
        )
    except (KeyError, TypeError, ValueError):
        return None


def select_main_window(
    windows: Iterable[WindowInfo],
    preferred_geometry: tuple[float, float, float, float] | None = None,
) -> WindowInfo | None:
    candidates = [
        window
        for window in windows
        if window.width >= 600 and window.height >= 400 and window.area > 0
    ]
    if preferred_geometry is not None:
        preferred_x, preferred_y, preferred_width, preferred_height = preferred_geometry
        matching = [
            window
            for window in candidates
            if abs(window.x - preferred_x) <= 8
            and abs(window.y - preferred_y) <= 8
            and abs(window.width - preferred_width) <= 8
            and abs(window.height - preferred_height) <= 8
        ]
        if not matching:
            return None
        return min(
            matching,
            key=lambda window: (
                abs(window.x - preferred_x)
                + abs(window.y - preferred_y)
                + abs(window.width - preferred_width)
                + abs(window.height - preferred_height)
            ),
        )
    return max(candidates, key=lambda window: window.area, default=None)


def accessibility_main_window_geometry(
    pid: int,
) -> tuple[float, float, float, float] | None:
    app = AXUIElementCreateApplication(pid)
    window = _copy_ax_attribute(app, "AXMainWindow")
    if window is None:
        return None
    position_value = _copy_ax_attribute(window, "AXPosition")
    size_value = _copy_ax_attribute(window, "AXSize")
    if position_value is None or size_value is None:
        return None
    try:
        position_ok, position = AXValueGetValue(
            position_value, AXValueGetType(position_value), None
        )
        size_ok, size = AXValueGetValue(size_value, AXValueGetType(size_value), None)
    except Exception:
        return None
    if not position_ok or not size_ok:
        return None
    return (
        float(position.x),
        float(position.y),
        float(size.width),
        float(size.height),
    )


def _copy_ax_attribute(element: Any, name: str) -> Any | None:
    try:
        error, value = AXUIElementCopyAttributeValue(element, name, None)
    except Exception:
        return None
    return value if error == 0 else None


def _windows_for_pid(pid: int, on_screen_only: bool) -> list[WindowInfo]:
    option = (
        Quartz.kCGWindowListOptionOnScreenOnly
        if on_screen_only
        else Quartz.kCGWindowListOptionAll
    )
    option |= Quartz.kCGWindowListExcludeDesktopElements
    raw_windows = Quartz.CGWindowListCopyWindowInfo(option, Quartz.kCGNullWindowID)
    windows: list[WindowInfo] = []
    for raw in raw_windows or []:
        if int(raw.get(Quartz.kCGWindowOwnerPID, -1)) != pid:
            continue
        if int(raw.get(Quartz.kCGWindowLayer, -1)) != 0:
            continue
        parsed = _window_info(dict(raw), on_screen_only)
        if parsed is not None:
            windows.append(parsed)
    return windows


def locate_wechat_window(
    process_name: str = "WeChat", *, activate: bool = False
) -> WindowInfo:
    pids = find_process_ids(process_name)
    if not pids:
        raise CaptureError(
            f"No process named {process_name!r} is running. Start desktop WeChat first."
        )

    pid = pids[0]
    if activate:
        activate_process(pid)
    preferred_geometry = accessibility_main_window_geometry(pid)

    window = select_main_window(
        _windows_for_pid(pid, on_screen_only=True), preferred_geometry
    )
    if window is not None:
        return window

    window = select_main_window(
        _windows_for_pid(pid, on_screen_only=False), preferred_geometry
    )
    if window is not None:
        return window

    raise CaptureError(
        "No main WeChat window was found. Open the main window and a conversation."
    )


def capture_window(window: WindowInfo, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "/usr/sbin/screencapture",
            "-x",
            "-o",
            "-l",
            str(window.window_id),
            str(destination),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not destination.is_file():
        detail = result.stderr.strip() or "macOS returned no image"
        raise CaptureError(
            "Could not capture the WeChat window. Keep it visible on the current "
            "desktop and allow Screen Recording for Codex/Terminal. "
            f"Detail: {detail}"
        )
    if destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise CaptureError("The captured WeChat image was empty.")
    return destination
