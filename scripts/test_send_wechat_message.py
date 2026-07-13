#!/usr/bin/env python3
"""Send the fixed WeChat test message with one uninterrupted UI sequence."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.wechat.capture import locate_wechat_window  # noqa: E402


SEARCH_NAME = "恒源赵"
MESSAGE = "codex测试：try"


def main() -> int:
    try:
        window = locate_wechat_window("WeChat", activate=False)
        input_x = int(window.x + window.width * 0.67)
        input_y = int(window.y + window.height * 0.86)
        script = f'''
set oldClipboard to the clipboard
try
    tell application "System Events"
        key code 13 using {{command down, control down}}
        delay 0.8
    end tell

    set the clipboard to "{SEARCH_NAME}"
    tell application "System Events"
        key code 3 using command down
        delay 0.2
        key code 0 using command down
        keystroke "v" using command down
        delay 0.8
        key code 36
        delay 1.5
        do shell script "/opt/homebrew/bin/cliclick c:{input_x},{input_y}"
        delay 0.2
        key code 0 using command down
        key code 51
    end tell

    set the clipboard to "{MESSAGE}"
    tell application "System Events"
        keystroke "v" using command down
        delay 0.4
        key code 36
        delay 0.8
        key code 48 using command down
    end tell

    set the clipboard to oldClipboard
on error errorMessage number errorNumber
    set the clipboard to oldClipboard
    error errorMessage number errorNumber
end try
'''
        subprocess.run(
            ["osascript", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"WeChat test send failed: {exc}", file=sys.stderr)
        return 1

    print("WeChat test send sequence completed.")
    print("  contact: 恒源赵")
    print(f"  message: {MESSAGE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
