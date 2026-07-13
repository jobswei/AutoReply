from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from app.wechat.focus import temporarily_activate_process


class WeChatFocusTests(unittest.TestCase):
    def _focus_fixture(self) -> tuple[MagicMock, MagicMock, MagicMock]:
        previous = MagicMock()
        previous.processIdentifier.return_value = 100
        previous.isTerminated.return_value = False

        target = MagicMock()
        target.processIdentifier.return_value = 200
        target.activateWithOptions_.return_value = True

        workspace = MagicMock()
        workspace.frontmostApplication.side_effect = [
            previous,
            target,
            target,
            previous,
        ]
        return workspace, previous, target

    def test_restores_previous_application_after_success(self) -> None:
        workspace, previous, target = self._focus_fixture()
        workspace_class = MagicMock()
        workspace_class.sharedWorkspace.return_value = workspace
        application_class = MagicMock()
        application_class.runningApplicationWithProcessIdentifier_.return_value = target
        with (
            patch("app.wechat.focus.NSWorkspace", workspace_class),
            patch("app.wechat.focus.NSRunningApplication", application_class),
        ):
            with temporarily_activate_process(200):
                pass

        target.activateWithOptions_.assert_called_once()
        previous.activateWithOptions_.assert_called_once()

    def test_restores_previous_application_after_action_fails(self) -> None:
        workspace, previous, target = self._focus_fixture()
        workspace_class = MagicMock()
        workspace_class.sharedWorkspace.return_value = workspace
        application_class = MagicMock()
        application_class.runningApplicationWithProcessIdentifier_.return_value = target
        with (
            patch("app.wechat.focus.NSWorkspace", workspace_class),
            patch("app.wechat.focus.NSRunningApplication", application_class),
        ):
            with self.assertRaisesRegex(RuntimeError, "send failed"):
                with temporarily_activate_process(200):
                    raise RuntimeError("send failed")

        previous.activateWithOptions_.assert_called_once()


if __name__ == "__main__":
    unittest.main()
