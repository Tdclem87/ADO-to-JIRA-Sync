import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cli
import config
import menu
import sync_service


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.runtime_config = Mock()
        self.runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://example.invalid"}
        }
        self.runtime_config.update_grouping = {"enabled": True}
        self.runtime_config.queue_monitor = {"enabled": False, "rules": []}
        self.runtime_config.unattended = {"allow_jira_writes": False}
        self.runtime_config.jira_base_url = "https://example.invalid"

    def test_blank_required_input_retries(self):
        with patch("builtins.input", side_effect=["", "  ", "value"]):
            with redirect_stdout(io.StringIO()) as output:
                result = config.get_required_input("Value: ")
        self.assertEqual(result, "value")
        self.assertEqual(output.getvalue().count("required"), 2)

    def test_navigation_commands_are_case_insensitive(self):
        for value, signal in [
            ("b", config.NavigationBack),
            ("B", config.NavigationBack),
            ("0", config.WorkflowCancelled),
            ("q", config.WorkflowCancelled),
            ("Q", config.WorkflowCancelled),
        ]:
            with self.subTest(value=value):
                with patch("builtins.input", return_value=value):
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaises(signal):
                            config.get_required_input("Value: ")

    def test_back_returns_to_prefix_and_invalid_prefix_retries(self):
        run_sync = Mock()
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch("builtins.input", side_effect=["bad", "MBSD", "b", "MBSD", "510626"]):
                with redirect_stdout(io.StringIO()) as output:
                    menu.create_ticket(run_sync)
        self.assertIn("Choose one", output.getvalue())
        run_sync.assert_called_once_with({
            "mode": "create", "prefix": "MBSD", "work_item_id": "510626"
        })

    def test_cancel_creation_or_existing_ticket_returns_to_main_without_writes(self):
        for inputs in (["2", "MBSD", "0", "0"], ["1", "q", "0"]):
            with self.subTest(inputs=inputs):
                run_sync = Mock()
                ledger = Mock()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(menu.RUNTIME, "config", self.runtime_config))
                    stack.enter_context(patch.object(menu.RUNTIME, "run_state", {}))
                    stack.enter_context(patch.object(menu.RUNTIME, "ledger", ledger))
                    stack.enter_context(patch("builtins.input", side_effect=inputs))
                    with redirect_stdout(io.StringIO()) as output:
                        menu.run_main_menu(run_sync)
                run_sync.assert_not_called()
                ledger.complete_event.assert_not_called()
                self.assertIn("Returning to the main menu", output.getvalue())
                self.assertNotIn("Traceback", output.getvalue())

    def test_back_from_settings_action_returns_to_settings(self):
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch("builtins.input", side_effect=["3", "b", "0"]):
                with patch.object(menu, "set_update_grouping") as setter:
                    with redirect_stdout(io.StringIO()) as output:
                        with self.assertRaises(config.WorkflowCancelled):
                            menu.settings_menu()
        self.assertGreaterEqual(output.getvalue().count("Settings & Configuration"), 2)
        setter.assert_not_called()

    def test_cancel_settings_to_main_without_changing_configuration(self):
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch("builtins.input", side_effect=["6", "3", "Q", "0"]):
                with patch.object(menu, "set_update_grouping") as setter:
                    with redirect_stdout(io.StringIO()):
                        menu.run_main_menu(Mock())
        setter.assert_not_called()

    def test_cancel_bulk_preview_stops_before_processing_and_completion(self):
        ledger = Mock()
        with patch.object(sync_service.RUNTIME, "ledger", ledger):
            with patch.object(sync_service, "_run_sync_once", return_value={"preview": True}) as run:
                with patch("builtins.input", return_value="0"):
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaises(config.WorkflowCancelled):
                            sync_service._run_bulk_sync("MBSD", ["510626", "510627"])
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.kwargs["preview_only"] for call in run.call_args_list))
        ledger.complete_event.assert_not_called()

    def test_navigation_during_bulk_preview_is_not_swallowed(self):
        with patch.object(sync_service, "_run_sync_once", side_effect=config.WorkflowCancelled):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(config.WorkflowCancelled):
                    sync_service._run_bulk_sync("MBSD", ["510626"])

    def test_cancel_issue_type_selection_does_not_save_or_create(self):
        with patch.object(sync_service.RUNTIME, "config", self.runtime_config):
            with patch.object(sync_service.jira_client, "get_jira_project_issue_types",
                              return_value=[{"id": "1", "name": "Task"}]):
                with patch.object(sync_service, "save_jira_issue_type_mapping") as save:
                    with patch.object(sync_service.jira_client, "create_jira_issue") as create:
                        with patch("builtins.input", return_value="q"):
                            with redirect_stdout(io.StringIO()):
                                with self.assertRaises(config.WorkflowCancelled):
                                    sync_service._resolve_jira_issue_type("MBSD", "Bug", "token")
        save.assert_not_called()
        create.assert_not_called()

    def test_cancel_at_creation_confirmation_does_not_create_or_complete(self):
        ledger = Mock()
        ledger.get_created_issue.return_value = None
        ledger.get_creation_claim.return_value = None
        item = Mock()
        item.fields = {"System.WorkItemType": "Bug", "System.Title": "Example"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", self.runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", None))
            stack.enter_context(patch.object(sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]))
            stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=({}, None, item)))
            stack.enter_context(patch.object(sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_create_field_metadata",
                                             return_value=[{"fieldId": "summary", "required": True}]))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            stack.enter_context(patch("builtins.input", return_value="q"))
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(config.WorkflowCancelled):
                    sync_service._create_or_reuse_jira_issue("MBSD", "510626", "token")
        create.assert_not_called()
        ledger.complete_event.assert_not_called()
        ledger.save_verified_mapping.assert_not_called()

    def test_back_from_sync_confirmation_returns_to_issue_prompt(self):
        run_sync = Mock(side_effect=[config.NavigationBack, None])
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch.object(menu.RUNTIME, "run_state", {}):
                with patch("builtins.input", side_effect=["MBSD-123", "MBSD-456"]):
                    with redirect_stdout(io.StringIO()) as output:
                        menu.sync_existing_ticket(run_sync)
        self.assertEqual(run_sync.call_count, 2)
        self.assertIn("not rolled back", output.getvalue())

    def test_invalid_existing_ticket_key_retries(self):
        run_sync = Mock()
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch.object(menu.RUNTIME, "run_state", {}):
                with patch("builtins.input", side_effect=["bad", "MBSD-123"]):
                    with redirect_stdout(io.StringIO()):
                        menu.sync_existing_ticket(run_sync)
        run_sync.assert_called_once_with({"mode": "sync", "jira_issue_key": "MBSD-123"})

    def test_cancel_required_field_recovery_does_not_retry_or_complete_event(self):
        response = Mock()
        response.json.return_value = {"errors": {"customfield_1": "Field is required"}}
        error = requests.HTTPError("required", response=response)
        ledger = Mock()
        with patch.object(sync_service.RUNTIME, "ledger", ledger):
            with patch.object(sync_service.jira_client, "create_jira_issue", side_effect=error) as create:
                with patch.object(sync_service.jira_client, "get_jira_issue_create_field_metadata",
                                  return_value=[{"fieldId": "customfield_1", "name": "Field"}]):
                    with patch("builtins.input", return_value="0"):
                        with redirect_stdout(io.StringIO()):
                            with self.assertRaises(config.WorkflowCancelled):
                                sync_service._create_jira_issue_with_required_fields(
                                    "MBSD", "1", "summary", {}, "label", "token"
                                )
        self.assertEqual(create.call_count, 1)
        ledger.complete_event.assert_not_called()

    def test_required_field_blank_retries(self):
        with patch("builtins.input", side_effect=["", "value"]):
            with redirect_stdout(io.StringIO()):
                result = sync_service._prompt_for_required_jira_field(
                    {"fieldId": "customfield_1", "name": "Field"}, "Field is required"
                )
        self.assertEqual(result, ("customfield_1", "value"))

    def test_required_field_back_returns_to_previous_field_before_retry(self):
        response = Mock()
        response.json.return_value = {"errors": {
            "customfield_1": "First is required", "customfield_2": "Second is required",
        }}
        error = requests.HTTPError("required", response=response)
        metadata = [
            {"fieldId": "customfield_1", "name": "First", "required": True, "schema": {"type": "string"}},
            {"fieldId": "customfield_2", "name": "Second", "required": True, "schema": {"type": "string"}},
        ]
        with patch.object(sync_service.jira_client, "create_jira_issue",
                          side_effect=[error, "MBSD-123"]) as create:
            with patch.object(sync_service.jira_client, "get_jira_issue_create_field_metadata",
                              return_value=metadata):
                with patch("builtins.input", side_effect=["old", "b", "new", "second"]):
                    with redirect_stdout(io.StringIO()):
                        result = sync_service._create_jira_issue_with_required_fields(
                            "MBSD", "1", "summary", {}, "label", "token"
                        )
        self.assertEqual(result, "MBSD-123")
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args.kwargs["additional_fields"], {
            "customfield_1": "new", "customfield_2": "second",
        })

    def test_confirmation_retries_invalid_answer(self):
        with patch("builtins.input", side_effect=["perhaps", "yes"]):
            with redirect_stdout(io.StringIO()) as output:
                self.assertTrue(sync_service._confirm_jira_issue_creation())
        self.assertIn("Enter yes or no", output.getvalue())

    def test_back_in_bulk_individual_selection_returns_to_previous_item(self):
        answers = ["I", "yes", "b", "no", "no"]
        with patch.object(sync_service, "_run_sync_once", return_value={"preview": True}) as run:
            with patch.object(sync_service, "update_run_state"):
                with patch.object(sync_service.RUNTIME, "config", self.runtime_config):
                    with patch.object(sync_service.RUNTIME, "ledger", Mock()):
                        with patch("builtins.input", side_effect=answers):
                            with redirect_stdout(io.StringIO()):
                                sync_service._run_bulk_sync("MBSD", ["510626", "510627"])
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.kwargs["preview_only"] for call in run.call_args_list))

    def test_cancel_queue_review_never_starts_bulk(self):
        self.runtime_config.queue_monitor = {
            "enabled": True,
            "rules": [{"organization_prefix": "MBSD"}],
        }
        candidate = {
            "organization_prefix": "MBSD", "project": "Support", "work_item_id": 510626,
            "title": "Title", "state": "Active", "assigned_user": "", "tags": [],
            "last_modified": "", "discovery_reason": [],
            "classification": "NEW_CANDIDATE", "reason_details": ["matching_tag:i3v"],
        }
        with patch.object(sync_service.RUNTIME, "config", self.runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", Mock()), patch.dict(os.environ, {"AZDO_MBSD_PAT": "test-token"}):
                with patch.object(sync_service, "QueueMonitor") as monitor:
                    monitor.return_value.discover.return_value = {
                        "candidates": [candidate], "errors": [], "summary": {},
                    }
                    with patch.object(sync_service, "_run_bulk_sync") as bulk:
                        with patch("builtins.input", return_value="q"):
                            with redirect_stdout(io.StringIO()):
                                with self.assertRaises(config.WorkflowCancelled):
                                    sync_service._run_queue_review()
        bulk.assert_not_called()

    def test_cancel_existing_ticket_at_preflight_does_not_post_or_complete(self):
        ledger = Mock()
        ledger.get_comment_events_with_missing_targets.return_value = []
        ledger.get_field_revisions_to_check.return_value = []
        ledger.get_issue_group_history.return_value = ([], [])
        ledger.get_work_item_sync_events.return_value = []
        item = Mock()
        item.rev = 0
        item.fields = {}
        self.runtime_config.update_grouping = {"enabled": False}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", self.runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.dict(os.environ, {
                "JIRA_API_TOKEN": "test-token", "AZDO_MBSD_PAT": "test-token"
            }))
            stack.enter_context(patch.object(sync_service, "ensure_setup"))
            stack.enter_context(patch.object(sync_service, "ensure_environment_variables"))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data",
                return_value=("Work item 510626", [], []),
            ))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(
                sync_service.ado_client, "get_work_item_comments",
                return_value=[{"id": 1, "text": "Not yet synchronized"}],
            ))
            stack.enter_context(patch.object(
                sync_service.ado_client, "get_work_item_attachments", return_value=[],
            ))
            post = stack.enter_context(patch.object(sync_service, "_post_or_reconcile_comment"))
            upload = stack.enter_context(patch.object(sync_service.jira_client, "upload_jira_attachment"))
            stack.enter_context(patch("builtins.input", return_value="q"))
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(config.WorkflowCancelled):
                    sync_service._run_sync_once(
                        target_override={"mode": "sync", "jira_issue_key": "MBSD-123"}
                    )
        post.assert_not_called()
        upload.assert_not_called()
        ledger.complete_event.assert_not_called()

    def test_ctrl_c_cancels_workflow_without_traceback(self):
        run_sync = Mock()
        with patch.object(menu.RUNTIME, "config", self.runtime_config):
            with patch("builtins.input", side_effect=["2", KeyboardInterrupt, "0"]):
                with redirect_stdout(io.StringIO()) as output:
                    menu.run_main_menu(run_sync)
        self.assertIn("Operation cancelled", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())
        run_sync.assert_not_called()

    def test_ctrl_c_at_main_menu_returns_interrupt_exit_code(self):
        ledger = Mock()
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli.RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(cli.RUNTIME, "ledger", None))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "configure_logging"))
            state = stack.enter_context(patch.object(cli, "update_run_state"))
            stack.enter_context(patch.object(cli, "ensure_setup"))
            stack.enter_context(patch.object(cli, "run_main_menu", side_effect=KeyboardInterrupt))
            stack.enter_context(patch("sys.stderr", new_callable=io.StringIO))
            with redirect_stdout(io.StringIO()):
                code = cli.main([])
        self.assertEqual(code, 130)
        self.assertTrue(any(call.args[0] == "interrupted" for call in state.call_args_list))

    def test_organization_back_does_not_save_cancelled_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = json.dumps({"ado_configs": {}, "jira": {}})
            path.write_text(original, encoding="utf-8")
            with patch.object(config, "CONFIG_PATH", path):
                with patch.object(config.RUNTIME, "config", self.runtime_config):
                    with patch("builtins.input", side_effect=["NEW", "b", "q"]):
                        with redirect_stdout(io.StringIO()):
                            with self.assertRaises(config.WorkflowCancelled):
                                config.add_organization_configuration()
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_cancel_first_run_does_not_create_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            with patch.object(config, "CONFIG_PATH", path):
                with patch.object(config, "read_console_input_or_function_key", return_value="q"):
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaises(config.WorkflowCancelled):
                            config.prompt_for_configuration()
            self.assertFalse(path.exists())


class UnattendedNavigationTests(unittest.TestCase):
    def test_missing_issue_type_mapping_never_prompts(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {"MBSD": {"organization_url": "https://example.invalid"}}
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.jira_client, "get_jira_project_issue_types",
                              return_value=[{"id": "1", "name": "Task"}]):
                with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                    with self.assertRaisesRegex(RuntimeError, "jira_issue_type_mappings"):
                        sync_service._resolve_jira_issue_type("MBSD", "Bug", "token", unattended=True)

    def test_unattended_required_field_error_never_prompts_or_retries(self):
        response = Mock()
        response.json.return_value = {"errors": {"customfield_1": "Field is required"}}
        error = requests.HTTPError("required", response=response)
        with patch.object(sync_service.jira_client, "create_jira_issue", side_effect=error) as create:
            with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                with self.assertRaisesRegex(RuntimeError, "customfield_1"):
                    sync_service._create_jira_issue_with_required_fields(
                        "MBSD", "1", "summary", {}, "label", "token", unattended=True
                    )
        self.assertEqual(create.call_count, 1)

    def test_unattended_requires_explicit_target_without_prompting(self):
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            with self.assertRaisesRegex(RuntimeError, "explicit target"):
                sync_service._run_sync_once(unattended=True)

    def test_unattended_without_approval_never_prompts_or_writes(self):
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            with patch.object(sync_service.jira_client, "create_jira_issue") as create:
                with self.assertRaisesRegex(RuntimeError, "prior approval"):
                    sync_service._run_sync_once(
                        target_override={"mode": "sync", "jira_issue_key": "MBSD-123"},
                        unattended=True,
                    )
                with self.assertRaisesRegex(RuntimeError, "prior approval"):
                    sync_service._create_or_reuse_jira_issue(
                        "MBSD", "510626", "token", unattended=True
                    )
        create.assert_not_called()

    def test_unattended_failed_items_are_reported_as_failure(self):
        runtime_config = Mock()
        runtime_config.unattended = {"allow_jira_writes": True}
        args = cli.build_parser().parse_args(["--automated", "--allow-jira-writes"])
        with patch.object(cli.RUNTIME, "config", runtime_config):
            with patch.object(cli.RUNTIME, "session", Mock()):
                with patch.object(cli, "load_configuration"):
                    with patch.object(cli, "run_unattended_monitor", return_value={"failed": 1}):
                        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                            with self.assertRaisesRegex(RuntimeError, "failed for 1"):
                                cli._run_unattended(args)


if __name__ == "__main__":
    unittest.main()
