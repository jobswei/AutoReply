from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager

from AppKit import (
    NSApplicationActivateAllWindows,
    NSApplicationActivateIgnoringOtherApps,
    NSRunningApplication,
    NSWorkspace,
)
import Quartz
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
    AXValueGetType,
    AXValueGetValue,
    GetProcessForPID,
    SetFrontProcessWithOptions,
    kSetFrontProcessCausedByUser,
    kSetFrontProcessFrontWindowOnly,
)


class FocusError(RuntimeError):
    """Raised when a target application cannot be activated."""


@contextmanager
def temporarily_activate_process(pid: int) -> Iterator[None]:
    workspace = NSWorkspace.sharedWorkspace()
    previous = workspace.frontmostApplication()
    target = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if target is None:
        raise FocusError(f"Application PID {pid} is no longer running.")

    previous_pid = previous.processIdentifier() if previous is not None else None
    switched = previous_pid != pid
    if switched:
        if not _activate_application(workspace, target, pid):
            _restore_if_safe(workspace, previous, previous_pid, pid)
            raise FocusError(
                "macOS did not grant foreground focus to WeChat; the action "
                "was cancelled before any click or keyboard event."
            )

    try:
        yield
    finally:
        if not switched:
            return
        _restore_if_safe(workspace, previous, previous_pid, pid)


def _restore_if_safe(
    workspace: object,
    previous: object | None,
    previous_pid: int | None,
    target_pid: int,
) -> None:
    if previous is None or previous_pid is None or previous.isTerminated():
        return
    current = workspace.frontmostApplication()
    if current is None:
        return
    current_pid = current.processIdentifier()
    # Restore when WeChat took focus, or when macOS raised its windows without
    # changing the frontmost PID. Preserve any third app chosen by the user.
    if current_pid not in (target_pid, previous_pid):
        return
    _activate_application(workspace, previous, previous_pid)


def _activate_application(workspace: object, application: object, pid: int) -> bool:
    application.unhide()
    application.activateWithOptions_(
        NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps
    )
    if _wait_for_frontmost(workspace, pid, timeout=0.4):
        return True

    localized_name = application.localizedName()
    if localized_name:
        subprocess.run(
            ["open", "-a", str(localized_name)],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if _wait_for_frontmost(workspace, pid, timeout=0.6):
            return True

    executable_url = application.executableURL()
    process_name = (
        str(executable_url.lastPathComponent()) if executable_url is not None else ""
    )
    process_selector = (
        f'process "{process_name.replace(chr(34), "")}"'
        if process_name
        else f"first process whose unix id is {pid}"
    )
    result = subprocess.run(
        [
            "osascript",
            "-e",
            (
                'tell application "System Events" to set frontmost of '
                f"{process_selector} to true"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )
    if result.returncode == 0 and _wait_for_frontmost(workspace, pid, timeout=0.6):
        return True

    try:
        status, process = GetProcessForPID(pid, None)
        if status == 0:
            status = SetFrontProcessWithOptions(
                process,
                kSetFrontProcessCausedByUser | kSetFrontProcessFrontWindowOnly,
            )
            if status == 0 and _wait_for_frontmost(workspace, pid, timeout=0.6):
                return True
    except (TypeError, ValueError):
        pass

    if _press_dock_item(application) and _wait_for_frontmost(
        workspace, pid, timeout=1.5
    ):
        return True

    if not _click_title_bar(pid):
        return False
    return _wait_for_frontmost(workspace, pid, timeout=1.0)


def _press_dock_item(application: object) -> bool:
    name = application.localizedName()
    if not name:
        return False
    result = subprocess.run(
        ["/usr/bin/pgrep", "-x", "Dock"],
        check=False,
        capture_output=True,
        text=True,
        timeout=2,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return False
    dock_pid = int(result.stdout.splitlines()[0])
    queue = [AXUIElementCreateApplication(dock_pid)]
    visited = 0
    while queue and visited < 100:
        element = queue.pop(0)
        visited += 1
        title_error, title = AXUIElementCopyAttributeValue(
            element, "AXTitle", None
        )
        subrole_error, subrole = AXUIElementCopyAttributeValue(
            element, "AXSubrole", None
        )
        if (
            title_error == 0
            and str(title) == str(name)
            and subrole_error == 0
            and str(subrole) == "AXApplicationDockItem"
        ):
            cliclick = shutil.which("cliclick")
            position_error, position_value = AXUIElementCopyAttributeValue(
                element, "AXPosition", None
            )
            size_error, size_value = AXUIElementCopyAttributeValue(
                element, "AXSize", None
            )
            if (
                cliclick is not None
                and position_error == 0
                and size_error == 0
            ):
                position_ok, position = AXValueGetValue(
                    position_value, AXValueGetType(position_value), None
                )
                size_ok, size = AXValueGetValue(
                    size_value, AXValueGetType(size_value), None
                )
                if position_ok and size_ok:
                    current_event = Quartz.CGEventCreate(None)
                    original = (
                        Quartz.CGEventGetLocation(current_event)
                        if current_event is not None
                        else None
                    )
                    display = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
                    bottom = int(display.origin.y + display.size.height - 1)
                    hover = (int(position.x + size.width / 2), bottom)
                    try:
                        reveal = subprocess.run(
                            [cliclick, f"m:{hover[0]},{hover[1]}"],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=3,
                        )
                        if reveal.returncode != 0:
                            return False
                        time.sleep(0.7)

                        position_error, revealed_position_value = AXUIElementCopyAttributeValue(
                            element, "AXPosition", None
                        )
                        size_error, revealed_size_value = AXUIElementCopyAttributeValue(
                            element, "AXSize", None
                        )
                        if position_error != 0 or size_error != 0:
                            return False
                        position_ok, position = AXValueGetValue(
                            revealed_position_value,
                            AXValueGetType(revealed_position_value),
                            None,
                        )
                        size_ok, size = AXValueGetValue(
                            revealed_size_value,
                            AXValueGetType(revealed_size_value),
                            None,
                        )
                        if not position_ok or not size_ok:
                            return False
                        point = (
                            int(position.x + size.width / 2),
                            int(position.y + min(size.height / 2, 25)),
                        )
                        click = subprocess.run(
                            [cliclick, f"c:{point[0]},{point[1]}"],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=3,
                        )
                        if click.returncode == 0:
                            time.sleep(0.2)
                        return click.returncode == 0
                    finally:
                        if original is not None:
                            subprocess.run(
                                [
                                    cliclick,
                                    f"m:{int(original.x)},{int(original.y)}",
                                ],
                                check=False,
                                capture_output=True,
                                timeout=3,
                            )
            return AXUIElementPerformAction(element, "AXPress") == 0
        children_error, children = AXUIElementCopyAttributeValue(
            element, "AXChildren", None
        )
        if children_error == 0 and children:
            queue.extend(children)
    return False


def _click_title_bar(pid: int) -> bool:
    app_element = AXUIElementCreateApplication(pid)
    error, main_window = AXUIElementCopyAttributeValue(
        app_element, "AXMainWindow", None
    )
    if error == 0 and main_window is not None:
        AXUIElementPerformAction(main_window, "AXRaise")
        time.sleep(0.1)

    options = (
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements
    )
    windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
    candidates: list[tuple[float, dict[str, object]]] = []
    for raw in windows or []:
        if int(raw.get(Quartz.kCGWindowOwnerPID, -1)) != pid:
            continue
        if int(raw.get(Quartz.kCGWindowLayer, -1)) != 0:
            continue
        bounds = dict(raw.get(Quartz.kCGWindowBounds, {}))
        width = float(bounds.get("Width", 0))
        height = float(bounds.get("Height", 0))
        if width >= 600 and height >= 400:
            candidates.append((width * height, bounds))
    if not candidates:
        return False

    _, bounds = max(candidates, key=lambda item: item[0])
    point = (
        float(bounds["X"]) + float(bounds["Width"]) / 2,
        float(bounds["Y"]) + 18,
    )
    cliclick = shutil.which("cliclick")
    if cliclick is not None:
        result = subprocess.run(
            [cliclick, "-r", f"c:{int(point[0])},{int(point[1])}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        return result.returncode == 0

    current_event = Quartz.CGEventCreate(None)
    original = Quartz.CGEventGetLocation(current_event) if current_event else None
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
        return False
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
    if original is not None:
        move = Quartz.CGEventCreateMouseEvent(
            None,
            Quartz.kCGEventMouseMoved,
            original,
            Quartz.kCGMouseButtonLeft,
        )
        if move is not None:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    return True


def _wait_for_frontmost(workspace: object, pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = workspace.frontmostApplication()
        if current is not None and current.processIdentifier() == pid:
            return True
        time.sleep(0.05)
    return False
