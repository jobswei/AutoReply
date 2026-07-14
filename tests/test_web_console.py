from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from app.contacts import ContactConfigError, ContactProfiles
from app.storage.conversation import ConversationStore
from app.wechat.sender import WeChatSendResult
from app.web_console import (
    INDEX_HTML,
    WatcherManager,
    load_contacts_payload,
    load_env_settings,
    make_handler,
    replan_contact_reply,
    save_contacts_payload,
    update_contact_settings,
    update_env_file,
)


class WebConsoleScrollTests(unittest.TestCase):
    def test_log_and_history_initialize_at_latest_content(self) -> None:
        self.assertIn("#logOutput {", INDEX_HTML)
        self.assertIn("scrollbar-gutter: stable", INDEX_HTML)
        self.assertIn("!state.logInitialized", INDEX_HTML)
        self.assertIn("messages.scrollTop = messages.scrollHeight", INDEX_HTML)
        self.assertIn("pane?.atBottom ? element.scrollHeight", INDEX_HTML)

    def test_settings_tabs_have_independent_scroll_containers(self) -> None:
        self.assertIn("#envTab, #contactsTab {", INDEX_HTML)
        self.assertIn("grid-row: 2", INDEX_HTML)
        self.assertIn("overflow-y: auto", INDEX_HTML)
        self.assertIn("overscroll-behavior: contain", INDEX_HTML)
        self.assertIn("height: calc(100vh - 112px)", INDEX_HTML)


class WebConsoleWatcherManagerTests(unittest.TestCase):
    def test_restart_if_running_preserves_start_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = WatcherManager(root, root / "watcher.log", root / "history.db")
            manager._process = Mock()
            manager._process.poll.return_value = None
            manager._last_show_text = True
            manager._last_report_ignored = True

            with (
                patch.object(manager, "stop") as stop,
                patch.object(manager, "start") as start,
            ):
                restarted = manager.restart_if_running()

        self.assertTrue(restarted)
        stop.assert_called_once_with()
        start.assert_called_once_with(show_text=True, report_ignored=True)

    def test_restart_if_running_leaves_stopped_watcher_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = WatcherManager(root, root / "watcher.log", root / "history.db")

            with (
                patch.object(manager, "stop") as stop,
                patch.object(manager, "start") as start,
            ):
                restarted = manager.restart_if_running()

        self.assertFalse(restarted)
        stop.assert_not_called()
        start.assert_not_called()

    def test_settings_save_reports_watcher_restart(self) -> None:
        self.assertIn("运行设置已保存，watcher 已重启生效", INDEX_HTML)
        self.assertIn("联系人配置已保存，watcher 已重启生效", INDEX_HTML)

    def test_settings_endpoints_restart_running_watcher(self) -> None:
        contacts_payload = {
            "default": {"system_prompt": "默认语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "小李",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env_path = root / ".env"
            contacts_path = root / "contacts.toml"
            manager = Mock()
            manager.restart_if_running.return_value = True
            manager.status.return_value = {"running": True, "pid": 1234}
            handler = make_handler(
                manager,
                env_path,
                contacts_path,
                root / "dedupe.db",
                root / "history.db",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()

            def post(path: str, payload: dict[str, object]) -> dict[str, object]:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=3) as response:
                    return json.loads(response.read())

            try:
                with (
                    patch("app.web_console.build_state", return_value={"watcher": {}}),
                    patch("app.web_console.load_dotenv") as load_dotenv,
                ):
                    env_response = post(
                        "/api/settings/env",
                        {"values": {"AUTO_SEND_ENABLED": True}},
                    )
                    contacts_response = post(
                        "/api/settings/contacts",
                        contacts_payload,
                    )
                    detail_response = post(
                        "/api/contacts/%E5%B0%8F%E6%9D%8E/settings",
                        {"reply_enabled": False},
                    )
            finally:
                server.shutdown()
                server.server_close()
                server_thread.join(timeout=3)

            loaded_contacts = load_contacts_payload(contacts_path)

        self.assertTrue(env_response["watcher_restarted"])
        self.assertTrue(contacts_response["watcher_restarted"])
        self.assertTrue(detail_response["watcher_restarted"])
        self.assertEqual(manager.restart_if_running.call_count, 3)
        load_dotenv.assert_called_once_with(env_path, override=True)
        self.assertFalse(loaded_contacts["contacts"][0]["reply_enabled"])
        self.assertFalse(loaded_contacts["contacts"][0]["auto_send"])
        self.assertFalse(detail_response["contact"]["reply_enabled"])
        self.assertFalse(detail_response["contact"]["auto_send"])


class WebConsoleContactNavigationTests(unittest.TestCase):
    def test_global_contact_hub_opens_last_or_first_contact(self) -> None:
        self.assertIn('id="contactHubBtn"', INDEX_HTML)
        self.assertIn("人物详情", INDEX_HTML)
        self.assertIn("renderContactHub(data.contacts?.contacts || [])", INDEX_HTML)
        self.assertIn("auto_reply_last_contact", INDEX_HTML)
        self.assertIn(
            "button.href = `/contacts/${encodeURIComponent(targetName)}`",
            INDEX_HTML,
        )

    def test_contact_detail_has_direct_contact_switcher(self) -> None:
        self.assertIn('class="contact-toolbar"', INDEX_HTML)
        self.assertIn('id="contactSwitcher"', INDEX_HTML)
        self.assertIn("state.data?.contacts?.contacts", INDEX_HTML)
        self.assertIn("bindContactSwitcher", INDEX_HTML)
        self.assertIn(
            "window.location.assign(`/contacts/${encodeURIComponent(contactName)}`)",
            INDEX_HTML,
        )

    def test_contact_detail_can_edit_and_autosave_contact_settings(self) -> None:
        self.assertIn('id="detailReplyEnabled"', INDEX_HTML)
        self.assertIn('id="detailAutoSend"', INDEX_HTML)
        self.assertIn('id="detailSystemPrompt"', INDEX_HTML)
        self.assertIn('id="saveContactConfigBtn"', INDEX_HTML)
        self.assertIn("saveContactDetailToggle", INDEX_HTML)
        self.assertIn("saveContactDetailSettings", INDEX_HTML)
        self.assertIn("saveContactListToggle", INDEX_HTML)
        self.assertIn("/settings`,", INDEX_HTML)


class WebConsoleReplyHistoryTests(unittest.TestCase):
    def test_actual_reply_is_read_only(self) -> None:
        self.assertIn('class="actual-reply"', INDEX_HTML)
        self.assertIn("已自动同步实际回复", INDEX_HTML)
        self.assertNotIn("data-actual-reply", INDEX_HTML)
        self.assertNotIn("data-save-actual", INDEX_HTML)
        self.assertNotIn("保存实际回复", INDEX_HTML)


class WebConsoleReplanTests(unittest.TestCase):
    def test_replan_button_posts_contact_replan_endpoint(self) -> None:
        self.assertIn('id="replanBtn"', INDEX_HTML)
        self.assertIn("重新生成并发送", INDEX_HTML)
        self.assertIn("/replan", INDEX_HTML)
        self.assertIn("replanReply", INDEX_HTML)

    def test_replan_regenerates_sends_and_records_history(self) -> None:
        contacts_payload = {
            "default": {"system_prompt": "默认语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "小李",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "朋友语气",
                }
            ],
        }

        class FakeClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def draft_reply_from_payload(self, payload):
                self.payload = payload
                return "重新生成的回复。"

        with tempfile.TemporaryDirectory() as directory:
            contacts_path = Path(directory) / "contacts.toml"
            history_path = Path(directory) / "history.db"
            env_path = Path(directory) / ".env"
            save_contacts_payload(contacts_path, contacts_payload)
            env_path.write_text(
                "LLM_BASE_URL=https://example.test/v1\n"
                "LLM_MODEL=test-model\n"
                'LLM_SYSTEM_PROMPT="新规则 {chat_title} / {contact_system_prompt}"\n'
                "AUTO_SEND_ENABLED=true\n"
                "SEND_KEY=enter\n",
                encoding="utf-8",
            )
            with ConversationStore(history_path) as store:
                store.record_llm_interaction(
                    profile_name="小李",
                    chat_id="wxid_alice",
                    chat_title="小李",
                    action="wechat-history-send",
                    model="old-model",
                    notification_record_ids=[],
                    notification_fingerprints=[],
                    request_payload={
                        "model": "old-model",
                        "messages": [{"role": "user", "content": "在吗"}],
                    },
                    response_text="旧回复",
                )

            sender = Mock()
            sender.send_replies.return_value = (WeChatSendResult(True, "小李"),)
            with (
                patch("app.web_console.OpenAICompatibleClient", FakeClient),
                patch("app.web_console.WeChatUISender", return_value=sender),
                patch("app.web_console.sync_profile_history") as sync_history,
            ):
                sync_history.return_value.to_payload.return_value = {"inserted": 1}
                result = replan_contact_reply(
                    contacts_path,
                    history_path,
                    "小李",
                    env_path=env_path,
                )

            with ConversationStore(history_path) as store:
                rows = store.recent_messages("小李", 20)
                interactions = store.recent_interactions("小李", 5)

        self.assertTrue(result["verified"])
        sender.send_replies.assert_called_once_with("小李", ("重新生成的回复",))
        self.assertEqual(rows[-1]["source"], "replan-send")
        self.assertEqual(rows[-1]["actual_content"], "重新生成的回复")
        self.assertEqual(interactions[0]["action"], "replan-send")
        self.assertEqual(interactions[0]["response_text"], "重新生成的回复。")
        self.assertEqual(
            interactions[0]["request_payload"]["messages"][0],
            {"role": "system", "content": "新规则 小李 / 朋友语气"},
        )


class WebConsoleEnvTests(unittest.TestCase):
    def test_exposes_reply_split_settings(self) -> None:
        settings = load_env_settings(Path("/missing/env/file"))
        fields = {item["key"]: item for item in settings["fields"]}

        self.assertEqual(
            fields["AUTO_SEND_SPLIT_MESSAGES"]["input_type"],
            "checkbox",
        )
        self.assertEqual(fields["AUTO_SEND_SPLIT_MESSAGES"]["default"], "true")
        self.assertEqual(fields["AUTO_SEND_SPLIT_SEPARATORS"]["default"], "。")

    def test_exposes_llm_timeout_and_retry_settings(self) -> None:
        settings = load_env_settings(Path("/missing/env/file"))
        fields = {item["key"]: item for item in settings["fields"]}

        self.assertEqual(fields["LLM_TIMEOUT_SECONDS"]["default"], "60")
        self.assertEqual(fields["LLM_MAX_RETRIES"]["default"], "2")
        self.assertEqual(fields["LLM_MAX_RETRIES"]["value_kind"], "int")
        self.assertEqual(fields["LLM_RETRY_DELAY_SECONDS"]["default"], "1")
        self.assertIn('field.value_kind === "int"', INDEX_HTML)

    def test_exposes_multiline_llm_system_prompt_setting(self) -> None:
        settings = load_env_settings(Path("/missing/env/file"))
        field = next(
            item for item in settings["fields"]
            if item["key"] == "LLM_SYSTEM_PROMPT"
        )

        self.assertEqual(field["input_type"], "textarea")
        self.assertIn("{chat_title}", field["default"])
        self.assertIn("{contact_system_prompt}", field["default"])
        self.assertIn('field.input_type === "textarea"', INDEX_HTML)

    def test_updates_env_file_without_losing_comments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "LLM_MODEL=old-model\n"
                "# keep this local note\n"
                "SEND_KEY=enter\n",
                encoding="utf-8",
            )

            update_env_file(
                path,
                {
                    "LLM_MODEL": "new model",
                    "AUTO_SEND_ENABLED": True,
                    "NOTIFICATION_POLL_INTERVAL": "0.5",
                    "WATCH_MESSAGE_SOURCE": "notification",
                    "LLM_SYSTEM_PROMPT": "第一行\n第二行 {chat_title}",
                },
            )

            text = path.read_text(encoding="utf-8")
            settings = load_env_settings(path)

        self.assertIn("# keep this local note", text)
        self.assertIn('LLM_MODEL="new model"', text)
        self.assertIn("AUTO_SEND_ENABLED=true", text)
        self.assertEqual(
            settings["values"]["LLM_SYSTEM_PROMPT"]["value"],
            "第一行\n第二行 {chat_title}",
        )
        self.assertEqual(settings["values"]["LLM_MODEL"]["value"], "new model")
        self.assertEqual(
            settings["values"]["NOTIFICATION_POLL_INTERVAL"]["value"],
            "0.5",
        )
        self.assertEqual(
            settings["values"]["WATCH_MESSAGE_SOURCE"]["value"],
            "notification",
        )

    def test_blank_secret_update_keeps_existing_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("LLM_API_KEY=already-set\n", encoding="utf-8")

            update_env_file(path, {"LLM_API_KEY": ""})

            text = path.read_text(encoding="utf-8")
            settings = load_env_settings(path)

        self.assertIn("LLM_API_KEY=already-set", text)
        self.assertTrue(settings["values"]["LLM_API_KEY"]["configured"])
        self.assertEqual(settings["values"]["LLM_API_KEY"]["value"], "")


class WebConsoleContactTests(unittest.TestCase):
    def test_disabling_reply_also_disables_auto_send(self) -> None:
        payload = {
            "default": {"system_prompt": "普通语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "小李",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            save_contacts_payload(path, payload)

            saved = update_contact_settings(
                path,
                "小李",
                {"reply_enabled": False},
            )
            profiles = ContactProfiles.from_file(path)

        self.assertFalse(saved["reply_enabled"])
        self.assertFalse(saved["auto_send"])
        self.assertFalse(profiles.resolve("小李").reply_enabled)
        self.assertFalse(profiles.resolve("小李").auto_send)

    def test_enabling_auto_send_also_enables_reply(self) -> None:
        payload = {
            "default": {"system_prompt": "普通语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "小李",
                    "reply_enabled": False,
                    "auto_send": False,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            save_contacts_payload(path, payload)

            saved = update_contact_settings(
                path,
                "小李",
                {"auto_send": True},
            )

        self.assertTrue(saved["reply_enabled"])
        self.assertTrue(saved["auto_send"])

    def test_contact_toggle_update_requires_json_boolean(self) -> None:
        payload = {
            "default": {"system_prompt": "普通语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": [],
                    "send_name": "小李",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            save_contacts_payload(path, payload)

            with self.assertRaisesRegex(ValueError, "must be a boolean"):
                update_contact_settings(
                    path,
                    "小李",
                    {"reply_enabled": "false"},
                )

    def test_saves_contacts_toml_and_creates_backup_on_second_save(self) -> None:
        first_payload = {
            "default": {"system_prompt": "普通语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice", "李同学"],
                    "send_name": "李同学",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "像老朋友一样轻松回复\n不要太长。",
                }
            ],
        }
        second_payload = {
            **first_payload,
            "default": {"system_prompt": "更新后的普通语气"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"

            save_contacts_payload(path, first_payload)
            save_contacts_payload(path, second_payload)
            profiles = ContactProfiles.from_file(path)
            loaded = load_contacts_payload(path)
            backup_exists = path.with_suffix(path.suffix + ".bak").exists()

        self.assertTrue(backup_exists)
        self.assertEqual(profiles.resolve("wxid_alice").name, "小李")
        self.assertTrue(profiles.resolve("李同学").auto_send)
        self.assertEqual(loaded["default"]["system_prompt"], "更新后的普通语气")
        self.assertEqual(loaded["contacts"][0]["aliases"], ["wxid_alice", "李同学"])

    def test_rejects_auto_send_without_send_name(self) -> None:
        payload = {
            "default": {"system_prompt": "普通语气"},
            "contacts": [
                {
                    "name": "小李",
                    "aliases": ["wxid_alice"],
                    "send_name": "",
                    "reply_enabled": True,
                    "auto_send": True,
                    "system_prompt": "朋友语气",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.toml"
            with self.assertRaises(ContactConfigError):
                save_contacts_payload(path, payload)


if __name__ == "__main__":
    unittest.main()
