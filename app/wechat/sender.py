from __future__ import annotations

import re
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.config import OCRConfig
from app.sources.wechat_direct import (
    _decrypt_database,
    _load_keys,
    _read_contact_messages,
    default_key_path,
    discover_db_storage,
)
from app.storage.conversation import NativeChatMessage
from app.wechat.capture import CaptureError, WindowInfo, locate_wechat_window
from app.wechat.input import SendKey


class WeChatSendError(RuntimeError):
    """Raised when a UI send cannot proceed without risking a wrong action."""

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class WeChatSendResult:
    verified: bool
    detected_title: str


@dataclass(frozen=True)
class NativeSendRoute:
    username: str
    storage: Path
    message_relative: str


def _select_live_message_database(storage: Path, keys: dict[str, str]) -> str:
    candidates: list[tuple[int, str]] = []
    for relative_path in keys:
        match = re.fullmatch(r"message/message_(\d+)\.db", relative_path)
        if match is None or not (storage / relative_path).is_file():
            continue
        candidates.append((int(match.group(1)), relative_path))
    if not candidates:
        raise WeChatSendError("No current native WeChat message database is available.")
    return max(candidates)[1]


class WeChatUISender:
    def __init__(
        self,
        *,
        process_name: str,
        ocr_config: OCRConfig,
        send_key: SendKey,
    ) -> None:
        self.process_name = process_name
        self.send_key = send_key
        # Kept in the constructor for configuration compatibility. Sending no
        # longer captures screenshots or invokes OCR.
        self.ocr_config = ocr_config

    def inspect_route(self, send_name: str) -> str:
        name = send_name.strip()
        if not name:
            raise WeChatSendError("Refusing to search for an empty contact name.")
        try:
            self._prepare_native_route(name)
            window = self._locate_window()
            self._run_route_sequence(name, window)
            return name
        except WeChatSendError:
            raise
        except (
            CaptureError,
            OSError,
            RuntimeError,
            sqlite3.Error,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            raise WeChatSendError(str(exc)) from exc

    def send_reply(self, send_name: str, reply_text: str) -> WeChatSendResult:
        return self.send_replies(send_name, (reply_text,))[0]

    def send_replies(
        self,
        send_name: str,
        reply_texts: Sequence[str],
    ) -> tuple[WeChatSendResult, ...]:
        name = send_name.strip()
        texts = tuple(text.strip() for text in reply_texts)
        if not name:
            raise WeChatSendError("Refusing to search for an empty contact name.")
        if not texts:
            raise WeChatSendError("Refusing to send an empty reply batch.")
        if any(not text for text in texts):
            raise WeChatSendError("Refusing to send an empty reply.")

        route: NativeSendRoute | None = None
        input_attempted = False
        try:
            route = self._prepare_native_route(name)
            if self._draft_blob(route):
                raise WeChatSendError(
                    "The target conversation has an unsent draft; refusing to overwrite it."
                )
            before = self._native_messages(route)
            before_ids = {item.native_message_id for item in before}
            window = self._locate_window()

            input_attempted = True
            self._run_send_sequence(name, texts, window)

            for _ in range(20):
                time.sleep(0.5)
                results = self._verification_results(
                    name,
                    texts,
                    self._native_messages(route),
                    before_ids,
                )
                if all(result.verified for result in results):
                    return results

            return results
        except WeChatSendError:
            raise
        except (
            CaptureError,
            OSError,
            RuntimeError,
            sqlite3.Error,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            raise WeChatSendError(str(exc), uncertain=input_attempted) from exc

    @staticmethod
    def _verification_results(
        send_name: str,
        reply_texts: Sequence[str],
        messages: Sequence[NativeChatMessage],
        before_ids: set[str],
    ) -> tuple[WeChatSendResult, ...]:
        available = Counter(
            item.content
            for item in messages
            if item.native_message_id not in before_ids and item.role == "assistant"
        )
        results: list[WeChatSendResult] = []
        for text in reply_texts:
            verified = available[text] > 0
            if verified:
                available[text] -= 1
            results.append(WeChatSendResult(verified, send_name))
        return tuple(results)

    def _locate_window(self) -> WindowInfo:
        return locate_wechat_window(self.process_name, activate=False)

    @staticmethod
    def _prepare_native_route(send_name: str) -> NativeSendRoute:
        keys = _load_keys(default_key_path())
        storage = discover_db_storage()
        with tempfile.TemporaryDirectory(prefix="wechat-send-contact-") as directory:
            contact_db = _decrypt_database(
                storage,
                Path(directory),
                "contact/contact.db",
                keys,
            )
            connection = sqlite3.connect(f"file:{contact_db}?mode=ro", uri=True)
            try:
                rows = connection.execute(
                    """
                    SELECT username, remark, nick_name, alias FROM contact
                    WHERE username = ? OR remark = ? OR nick_name = ? OR alias = ?
                    UNION ALL
                    SELECT username, remark, nick_name, alias FROM stranger
                    WHERE username = ? OR remark = ? OR nick_name = ? OR alias = ?
                    """,
                    (send_name,) * 8,
                ).fetchall()
            finally:
                connection.close()

        matches = {str(row[0]) for row in rows if row[0]}
        if len(matches) != 1:
            raise WeChatSendError(
                f"Expected exactly one native WeChat contact named {send_name!r}; "
                f"found {len(matches)}."
            )
        message_relative = _select_live_message_database(storage, keys)
        return NativeSendRoute(
            username=next(iter(matches)),
            storage=storage,
            message_relative=message_relative,
        )

    @staticmethod
    def _draft_blob(route: NativeSendRoute) -> bytes:
        keys = _load_keys(default_key_path())
        with tempfile.TemporaryDirectory(prefix="wechat-send-draft-") as directory:
            database = _decrypt_database(
                route.storage,
                Path(directory),
                "session/session.db",
                keys,
            )
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            try:
                row = connection.execute(
                    "SELECT draft_data FROM SessionDraft WHERE username = ?",
                    (route.username,),
                ).fetchone()
            finally:
                connection.close()
        return bytes(row[0]) if row and row[0] else b""

    @staticmethod
    def _native_messages(route: NativeSendRoute) -> tuple[NativeChatMessage, ...]:
        keys = _load_keys(default_key_path())
        with tempfile.TemporaryDirectory(prefix="wechat-send-message-") as directory:
            database = _decrypt_database(
                route.storage,
                Path(directory),
                route.message_relative,
                keys,
            )
            return tuple(
                _read_contact_messages(
                    database,
                    route.message_relative,
                    route.username,
                )
            )

    def _run_send_sequence(
        self,
        send_name: str,
        reply_texts: Sequence[str],
        window: WindowInfo,
    ) -> None:
        input_x = int(window.x + window.width * 0.67)
        input_y = int(window.y + window.height * 0.86)
        send_action = (
            "key code 36 using command down"
            if self.send_key == "cmd-enter"
            else "key code 36"
        )
        script = f'''
on run argv
    set targetPID to (item 1 of argv) as integer
    set searchName to item 2 of argv
    set replyTexts to items 3 thru -1 of argv
    set oldClipboard to the clipboard
    set targetWasFrontmost to false
    set switchedToTarget to false
    try
        tell application "System Events"
            set targetWasFrontmost to frontmost of first application process whose unix id is targetPID
            if not targetWasFrontmost then
                key code 13 using {{command down, control down}}
                set switchedToTarget to true
                delay 0.8
            end if
        end tell
        set the clipboard to searchName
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
        repeat with replyText in replyTexts
            set the clipboard to contents of replyText
            tell application "System Events"
                keystroke "v" using command down
                delay 0.4
                {send_action}
                delay 0.8
            end tell
        end repeat
        set the clipboard to oldClipboard
        if switchedToTarget then
            tell application "System Events"
                key code 48 using command down
            end tell
        end if
    on error errorMessage number errorNumber
        set the clipboard to oldClipboard
        if switchedToTarget then
            tell application "System Events"
                key code 48 using command down
            end tell
        end if
        error errorMessage number errorNumber
    end try
end run
'''
        subprocess.run(
            [
                "osascript",
                "-e",
                script,
                "--",
                str(window.owner_pid),
                send_name,
                *reply_texts,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20 + 2 * len(reply_texts),
        )

    @staticmethod
    def _run_route_sequence(send_name: str, window: WindowInfo) -> None:
        script = '''
on run argv
    set targetPID to (item 1 of argv) as integer
    set searchName to item 2 of argv
    set oldClipboard to the clipboard
    set targetWasFrontmost to false
    set switchedToTarget to false
    try
        tell application "System Events"
            set targetWasFrontmost to frontmost of first application process whose unix id is targetPID
            if not targetWasFrontmost then
                key code 13 using {command down, control down}
                set switchedToTarget to true
                delay 0.8
            end if
        end tell
        set the clipboard to searchName
        tell application "System Events"
            key code 3 using command down
            delay 0.2
            key code 0 using command down
            keystroke "v" using command down
            delay 0.8
            key code 36
            delay 0.8
        end tell
        set the clipboard to oldClipboard
        if switchedToTarget then
            tell application "System Events"
                key code 48 using command down
            end tell
        end if
    on error errorMessage number errorNumber
        set the clipboard to oldClipboard
        if switchedToTarget then
            tell application "System Events"
                key code 48 using command down
            end tell
        end if
        error errorMessage number errorNumber
    end try
end run
'''
        subprocess.run(
            [
                "osascript",
                "-e",
                script,
                "--",
                str(window.owner_pid),
                send_name,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
