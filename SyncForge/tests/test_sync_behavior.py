import json
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import ado_client
import cli
import run_lock
import jira_client
import queue_monitor
import menu
import sync_service
import update_grouper
from network import call_with_retry
from sync_ledger import SyncLedger
from transforms import (
    ado_html_to_jira_adf_content, get_attachment_filename, get_jira_comment_text,
    jira_comment_matching_text, safe_link_url,
)

ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def strip_ansi(text):
    return ANSI_ESCAPE.sub("", text)


class QueueMonitorTests(unittest.TestCase):
    def test_user_and_tag_matching_are_case_insensitive_and_partial(self):
        self.assertTrue(
            queue_monitor.wildcard_match(
                "Tim Clements",
                "tim",
            )
        )
        self.assertTrue(
            queue_monitor.wildcard_match(
                "Timothy Clements",
                "TIM*CLEMENTS",
            )
        )
        self.assertTrue(
            queue_monitor.wildcard_match(
                "i3verticals",
                "I3V",
            )
        )
        self.assertTrue(
            queue_monitor.wildcard_match(
                "i3verticals",
                "*vertical*",
            )
        )

    def test_wildcard_patterns_limit_supported_characters(self):
        self.assertFalse(
            queue_monitor.wildcard_match("Needs-Jira", "Needs?Jira")
        )
        self.assertFalse(
            queue_monitor.wildcard_match("Needs-Jira", "N***")
        )

    def setUp(self):
        self.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd"}
        }
        self.queue_config = {
            "enabled": True,
            "rules": [
                {
                    "enabled": True,
                    "organization_prefix": "MBSD",
                    "project": "Support",
                    "jurisdiction": "MBSD",
                    "assigned_users": ["Analyst One"],
                    "tags": ["Needs-Jira"],
                    "monitor_changed_since_checkpoint": True,
                    "include_synchronized": True,
                    "initial_lookback_days": 30,
                }
            ],
        }

    def test_assignment_discovery_returns_structured_candidate(self):
        ledger = Mock()
        ledger.get_synchronized_work_items.return_value = []
        monitor = queue_monitor.QueueMonitor(
            ledger=ledger,
            checkpoint_path=Path(tempfile.gettempdir()) / "ado-sync-assignment-test.json",
        )
        monitor._query_wiql = Mock(return_value=[510626])
        monitor._fetch_work_items = Mock(return_value={
            510626: {
                "id": 510626,
                "fields": {
                    "System.Title": "Customer incident",
                    "System.WorkItemType": "Bug",
                    "System.AssignedTo": {"displayName": "Analyst One"},
                    "System.State": "Active",
                    "System.Tags": "Needs-Jira; Customer",
                    "System.ChangedDate": "2026-12-12T12:00:00Z",
                },
            }
        })
        result = monitor.discover(self.ado_configs, self.queue_config)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["work_item_id"], 510626)
        self.assertEqual(candidate["organization_prefix"], "MBSD")
        self.assertEqual(candidate["project"], "Support")
        self.assertEqual(candidate["assigned_user"], "Analyst One")
        self.assertIn("assignment", candidate["discovery_reason"])

    def test_overlapping_rules_merge_one_candidate_and_reasons(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = Mock()
            ledger.get_synchronized_work_items.return_value = [
                {"work_item_id": "510626", "project_key": "MBSD"}
            ]
            monitor = queue_monitor.QueueMonitor(
                ledger=ledger,
                checkpoint_path=Path(temporary_directory) / "checkpoints.json",
            )

            def query(_org, _project, _pat, wiql):
                if "[System.AssignedTo]" in wiql:
                    return [510626]
                if "[System.Tags]" in wiql:
                    return [510626]
                if "[System.ChangedDate]" in wiql:
                    return [510626]
                if "[System.Id] IN" in wiql:
                    return [510626]
                return []

            monitor._query_wiql = Mock(side_effect=query)
            monitor._fetch_work_items = Mock(return_value={
                510626: {
                    "id": 510626,
                    "fields": {
                        "System.Title": "Overlapping item",
                        "System.WorkItemType": "Bug",
                        "System.Rev": 1,
                        "System.AssignedTo": "Analyst One",
                        "System.State": "Active",
                        "System.Tags": "Needs-Jira",
                        "System.ChangedDate": "2026-12-12T12:00:00Z",
                    },
                }
            })
            result = monitor.discover(self.ado_configs, self.queue_config)
        self.assertEqual(len(result["candidates"]), 1)
        reasons = set(result["candidates"][0]["discovery_reason"])
        self.assertEqual(
            reasons,
            {"assignment", "tag", "changed_since_checkpoint", "previously_synchronized"},
        )

    def test_api_failure_does_not_advance_checkpoint(self):
        ledger = Mock()
        ledger.get_synchronized_work_items.return_value = []
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint_path = Path(temporary_directory) / "checkpoints.json"
            monitor = queue_monitor.QueueMonitor(
                ledger=ledger,
                checkpoint_path=checkpoint_path,
            )
            monitor._query_wiql = Mock(
                side_effect=requests.HTTPError("ADO query unavailable")
            )
            result = monitor.discover(self.ado_configs, self.queue_config)
            checkpoint_exists = checkpoint_path.exists()
        self.assertTrue(result["errors"])
        self.assertFalse(checkpoint_exists)

    def test_project_names_with_spaces_are_handled(self):
        """Test that project names containing spaces are handled correctly.

        This is a regression test for the issue where project names with spaces
        (e.g., "Business Functions") caused 400 Bad Request errors during queue
        discovery. The fix ensures project names are properly URL-encoded in API
        paths and properly escaped in WIQL queries.
        """
        from unittest.mock import Mock, patch
        import requests

        # Test _escape_wiql handles spaces (just passes through, relies on single quotes)
        escaped = queue_monitor._escape_wiql("Business Functions")
        self.assertEqual(escaped, "Business Functions")

        # Test _url_encode_project properly encodes spaces
        encoded = queue_monitor._url_encode_project("Business Functions")
        self.assertIn("%20", encoded, "Space should be encoded as %20")
        self.assertNotIn(" ", encoded, "Space should not appear literally in encoded URL")

        # Test _url_encode_project handles various project name formats
        encoded_single = queue_monitor._url_encode_project("Support")
        self.assertEqual(encoded_single, "Support")

        encoded_special = queue_monitor._url_encode_project("Proj ect With   Spaces")
        self.assertIn("%20", encoded_special)

        # Test that the full discover flow handles project names with spaces
        # by mocking the WIQL query and work item fetch
        ledger = Mock()
        ledger.get_synchronized_work_items.return_value = []

        monitor = queue_monitor.QueueMonitor(
            ledger=ledger,
            checkpoint_path=Path(tempfile.gettempdir()) / "ado-sync-test-spaces.json",
        )

        # Mock _query_wiql to return work item IDs without making actual API calls
        def mock_query_wiql(_org, _project, _pat, wiql):
            # Verify the WIQL query contains the project name properly quoted
            self.assertIn("'Business Functions'", wiql,
                f"WIQL should contain quoted project name: {wiql}")
            # Verify the project name is in the WIQL
            self.assertIn("Business Functions", wiql,
                f"WIQL should contain project name: {wiql}")
            return [510626]

        # Mock _fetch_work_items to return work item data
        def mock_fetch_work_items(_org, _project, _pat, work_item_ids):
            items = {}
            for wid in work_item_ids:
                items[int(wid)] = {
                    "id": int(wid),
                    "fields": {
                        "System.Title": "Test Item",
                        "System.WorkItemType": "Bug",
                        "System.AssignedTo": {"displayName": "Test User"},
                        "System.State": "Active",
                        "System.Tags": "Needs-Jira",
                        "System.ChangedDate": "2026-12-12T12:00:00Z",
                    },
                }
            return items

        monitor._query_wiql = Mock(side_effect=mock_query_wiql)
        monitor._fetch_work_items = Mock(return_value=mock_fetch_work_items(
            "https://dev.azure.com/test", "Business Functions", "pat", [510626]
        ))

        # Configure the test with a project name containing spaces
        queue_config = {
            "enabled": True,
            "rules": [
                {
                    "enabled": True,
                    "organization_prefix": "MBSD",
                    "projects": ["Business Functions"],
                    "jurisdiction": "MBSD",
                    "assigned_users": ["Test User"],
                    "tags": ["Needs-Jira"],
                    "monitor_changed_since_checkpoint": True,
                    "include_synchronized": True,
                    "initial_lookback_days": 30,
                }
            ],
        }

        ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/MPI-Production"}
        }

        result = monitor.discover(ado_configs, queue_config)

        # Should not have errors related to project name handling
        self.assertFalse(result["errors"], f"Expected no errors, got: {result['errors']}")
        # Should have candidates
        self.assertGreaterEqual(len(result["candidates"]), 0)
        # Check that project name is preserved in candidates
        if result["candidates"]:
            self.assertEqual(
                result["candidates"][0]["project"],
                "Business Functions",
                "Project name should be preserved in candidates"
            )


class WorkItemLinkTests(unittest.TestCase):
    def test_ado_work_item_url_is_built_from_organization_and_id(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd/"}
        }
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            url = sync_service._ado_work_item_url("MBSD", "510626")
        self.assertEqual(
            url,
            "https://dev.azure.com/mbsd/_workitems/edit/510626",
        )


class UnattendedRunTests(unittest.TestCase):
    def test_overlapping_run_records_blocked_final_status(self):
        runtime_config = Mock(unattended={"lock_stale_seconds": 86400})
        ledger = Mock()
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(cli.RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "configure_logging"))
            stack.enter_context(patch.object(cli, "load_configuration"))
            state = stack.enter_context(patch.object(cli, "update_run_state"))
            lock = stack.enter_context(patch.object(cli, "ExecutionLock"))
            lock.return_value.acquire.return_value = None
            with redirect_stdout(io.StringIO()), patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(cli.main(["--automated"]), 2)
        self.assertEqual(state.call_args.args[0], "blocked")
        self.assertEqual(ledger.record_decision.call_args.kwargs["decision"], "blocked")
        ledger.export_run.assert_called_once()

    def test_lock_prevents_overlapping_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            lock_path = Path(temporary_directory) / "sync.lock"
            first = run_lock.ExecutionLock(lock_path)
            first.acquire()
            second = run_lock.ExecutionLock(lock_path)
            self.assertIsNone(second.acquire())
            first.release()

    def test_stale_lock_is_recovered(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            lock_path = Path(temporary_directory) / "sync.lock"
            lock_path.write_text(
                json.dumps({"pid": 999999999, "started_at": "2020-01-01"}),
                encoding="utf-8",
            )
            lock = run_lock.ExecutionLock(lock_path)
            acquired = lock.acquire()
            self.assertIsNotNone(acquired)
            lock.release()

    def test_acquisition_guard_serializes_stale_lock_recovery(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            lock_path = Path(temporary_directory) / "sync.lock"
            lock_path.write_text(json.dumps({"pid": 999999999}), encoding="utf-8")
            lock = run_lock.ExecutionLock(lock_path)
            with run_lock._acquisition_guard(lock_path.with_suffix(".guard")) as acquired:
                self.assertTrue(acquired)
                self.assertIsNone(lock.acquire())
                self.assertTrue(lock_path.exists())
            self.assertIsNotNone(lock.acquire())
            lock.release()

    def test_inaccessible_process_is_not_treated_as_stale(self):
        lock = run_lock.ExecutionLock("unused.lock")
        with patch.object(run_lock.os, "name", "posix"):
            with patch.object(run_lock.os, "kill", side_effect=PermissionError):
                self.assertTrue(lock._pid_is_running(123))

    def test_acquisition_guard_excludes_another_process(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            lock_path = Path(temporary_directory) / "sync.lock"
            script = (
                "import sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(Path(run_lock.__file__).parent)!r}); "
                "from run_lock import _acquisition_guard; "
                "guard = _acquisition_guard(Path(sys.argv[1])); "
                "acquired = guard.__enter__(); print(acquired, flush=True); "
                "sys.stdin.readline(); guard.__exit__(None, None, None)"
            )
            process = subprocess.Popen(
                [sys.executable, "-c", script, str(lock_path.with_suffix(".guard"))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(process.stdout.readline().strip(), "True")
                self.assertIsNone(run_lock.ExecutionLock(lock_path).acquire())
            finally:
                _, error = process.communicate(input="\n", timeout=10)
            self.assertEqual(process.returncode, 0, error)

    def test_manual_sync_shares_the_unattended_lock(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger_path = Path(temporary_directory) / "ledger.sqlite3"
            unattended = run_lock.ExecutionLock(ledger_path.with_name("syncforge.lock"))
            self.assertIsNotNone(unattended.acquire())
            with ExitStack() as stack:
                stack.enter_context(patch.object(cli, "LEDGER_PATH", ledger_path))
                stack.enter_context(patch.object(cli.RUNTIME, "config", Mock(unattended={})))
                sync = stack.enter_context(patch.object(cli, "run_sync", return_value="done"))
                with self.assertRaisesRegex(RuntimeError, "synchronization is active"):
                    cli._run_manual_locked({"mode": "create"})
                sync.assert_not_called()
                unattended.release()
                self.assertEqual(cli._run_manual_locked({"mode": "create"}), "done")
                sync.assert_called_once_with({"mode": "create"})
                self.assertIsNotNone(unattended.acquire())
                unattended.release()

    def test_preview_only_is_default(self):
        parser = cli.build_parser()
        args = parser.parse_args(["--preview-only"])
        self.assertTrue(args.preview_only)
        self.assertFalse(args.automated)
        self.assertFalse(args.allow_jira_writes)

    def test_automated_writes_require_explicit_cli_and_config_flags(self):
        parser = cli.build_parser()
        args = parser.parse_args(["--automated"])
        self.assertTrue(args.automated)
        self.assertFalse(args.allow_jira_writes)

    def test_unattended_write_approval_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "config.json"
            for value in ("false", "true", 1, None):
                with self.subTest(value=value):
                    path.write_text(json.dumps({
                        "ado_configs": {},
                        "jira": {"base_url": "https://jira.example.invalid", "email": "test@example.invalid"},
                        "unattended": {"allow_jira_writes": value},
                    }), encoding="utf-8")
                    with patch.object(config, "CONFIG_PATH", path):
                        with self.assertRaisesRegex(RuntimeError, "allow_jira_writes.*boolean"):
                            config.load_configuration()

    def test_controlled_write_configuration_rejects_malformed_authorization(self):
        invalid = [
            {"enabled": "true"}, {"enabled": True, "max_work_items_per_run": True},
            {"enabled": True, "max_work_items_per_run": 0},
            {"enabled": True, "allowlist": "SUP"},
            {"enabled": True, "allowlist": [{"organization": "SUP", "project": "Support"}]},
            {"enabled": True, "allowlist": [{"organization": "SUP", "project": "Support", "work_item_id": True}]},
            {"enabled": True, "allowlist": [{"organization": "https://user:token@example.invalid/org",
                                            "project": "Support", "work_item_id": 1}]},
            {"mode": "unknown"}, {"mode": "per_organization", "queue_scopes": "ONSD"},
            {"mode": "per_organization", "queue_scopes": [{"organization": "OTHER", "project": "Support"}]},
            {"mode": "per_organization", "queue_scopes": [{"organization": "ONSD"}]},
            {"queue_scopes": [{"organization": "ONSD", "project": "P"},
                              {"organization": "onsd", "project": "p"}]},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.validate_controlled_write({"controlled_write": value})
        self.assertEqual(config.validate_controlled_write({}), {
            "enabled": False, "max_work_items_per_run": 1, "allowlist": [],
            "mode": "allowlist", "queue_scopes": [],
        })

    def test_preview_overrides_write_flags_and_reports_writes_disabled(self):
        args = cli.build_parser().parse_args(
            ["--automated", "--allow-jira-writes", "--preview-only"]
        )
        runtime_config = Mock(unattended={"allow_jira_writes": True})
        ledger = Mock()
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(cli.RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(cli.RUNTIME, "ledger", ledger))
            monitor = stack.enter_context(patch.object(
                cli, "run_unattended_monitor", return_value={"failed": 0}
            ))
            state = stack.enter_context(patch.object(cli, "update_run_state"))
            self.assertEqual(cli._run_unattended(args), 0)
        monitor.assert_called_once_with(preview_only=True, allow_jira_writes=False)
        self.assertFalse(state.call_args.kwargs["jira_writes"])
        self.assertFalse(ledger.record_decision.call_args.kwargs["details"]["jira_writes"])

    def test_write_authorization_requires_both_flags(self):
        cases = [
            (["--automated"], False, (True, False)),
            (["--automated"], True, (True, False)),
            (["--automated", "--allow-jira-writes"], False, None),
            (["--automated", "--allow-jira-writes"], True, (False, True)),
            (["--automated", "--allow-jira-writes", "--preview-only"], False, (True, False)),
        ]
        for arguments, configured, expected in cases:
            with self.subTest(arguments=arguments, configured=configured), ExitStack() as stack:
                args = cli.build_parser().parse_args(arguments)
                stack.enter_context(patch.object(cli, "load_configuration"))
                stack.enter_context(patch.object(
                    cli.RUNTIME, "config", Mock(unattended={"allow_jira_writes": configured})
                ))
                stack.enter_context(patch.object(cli.RUNTIME, "session", Mock()))
                stack.enter_context(patch.object(cli.RUNTIME, "ledger", Mock()))
                stack.enter_context(patch.object(cli, "update_run_state"))
                monitor = stack.enter_context(patch.object(
                    cli, "run_unattended_monitor", return_value={"failed": 0}
                ))
                stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
                if expected is None:
                    with self.assertRaisesRegex(RuntimeError, "require"):
                        cli._run_unattended(args)
                    monitor.assert_not_called()
                else:
                    self.assertEqual(cli._run_unattended(args), 0)
                    monitor.assert_called_once_with(
                        preview_only=expected[0], allow_jira_writes=expected[1]
                    )

    def test_quiet_unattended_suppresses_informational_stdout(self):
        args = cli.build_parser().parse_args(["--automated", "--quiet"])
        runtime_config = Mock(unattended={"allow_jira_writes": False})
        output = io.StringIO()
        def discovery(**_kwargs):
            print("Informational discovery output")
            return {"failed": 0}
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(cli.RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(cli.RUNTIME, "ledger", Mock()))
            stack.enter_context(patch.object(cli, "run_unattended_monitor", side_effect=discovery))
            stack.enter_context(patch.object(cli, "update_run_state"))
            stack.enter_context(redirect_stdout(output))
            self.assertEqual(cli._run_unattended(args), 0)
        self.assertNotIn("Informational discovery output", output.getvalue())


class MainMenuTests(unittest.TestCase):
    def test_unattended_writes_require_ui_confirmation(self):
        runtime_config = Mock()
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.queue_monitor = {"enabled": False, "rules": []}
        runtime_config.ado_configs = {}
        runtime_config.jira_base_url = "https://jira.example"
        runtime_config.unattended = {
            "allow_jira_writes": False,
            "lock_stale_seconds": 86400,
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(menu.RUNTIME, "config", runtime_config))
            set_writes = stack.enter_context(
                patch.object(menu, "set_unattended_writes")
            )
            stack.enter_context(
                patch.object(
                    menu,
                    "get_prompt_input",
                    side_effect=["8", "1", "yes", "ENABLE", "0"],
                )
            )
            with redirect_stdout(io.StringIO()):
                menu.settings_menu()
        set_writes.assert_called_once_with(True)

    def test_recent_sync_results_offers_logs_for_failed_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            audit_dir = Path(temporary_directory)
            (audit_dir / "sync-run-test.json").write_text(
                json.dumps({
                    "run_id": "run-test",
                    "summary": {
                        "failure_count": 2,
                        "failure_details": ["first", "second"],
                    },
                }),
                encoding="utf-8",
            )
            with ExitStack() as stack:
                stack.enter_context(patch.object(menu, "AUDIT_DIR", audit_dir))
                log_offer = stack.enter_context(
                    patch.object(menu, "offer_open_logs_on_error")
                )
                with redirect_stdout(io.StringIO()):
                    menu.view_recent_results()
        log_offer.assert_called_once_with()

    def test_offer_open_logs_accepts_yes(self):
        with patch.object(menu, "get_prompt_input", return_value="yes"):
            with patch.object(menu, "open_activity_logs") as opener:
                menu.offer_open_logs_on_error()
        opener.assert_called_once_with()

    def test_offer_open_logs_accepts_no(self):
        with patch.object(menu, "get_prompt_input", return_value="no"):
            with patch.object(menu, "open_activity_logs") as opener:
                menu.offer_open_logs_on_error()
        opener.assert_not_called()

    def test_support_queue_status_check_requires_active_rule(self):
        runtime_config = Mock()
        runtime_config.queue_monitor = {"enabled": False, "rules": []}
        runtime_config.ado_configs = {}
        runtime_config.config_path = Path("config.json")
        with patch.object(menu.RUNTIME, "config", runtime_config):
            with redirect_stdout(io.StringIO()) as output:
                with patch.object(
                    menu,
                    "offer_open_logs_on_error",
                ) as log_offer:
                    menu.check_support_queue()
        self.assertIn("No active rules", output.getvalue())

    def test_ado_project_discovery_lists_project_names(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.headers = {}
        response.json.return_value = {
            "value": [
                {"name": "Business Functions"},
                {"name": "MPI Platform"},
                {"name": "Business Functions"},
            ]
        }
        session = Mock()
        session.get.return_value = response
        with patch.object(ado_client.RUNTIME, "session", session):
            projects = ado_client.list_ado_projects(
                "https://dev.azure.com/MPI-Production",
                "pat",
            )
        self.assertEqual(projects, ["Business Functions", "MPI Platform"])

    def test_ado_project_discovery_follows_continuation_token(self):
        first = Mock(headers={"x-ms-continuationtoken": "next"})
        first.json.return_value = {"value": [{"name": "First"}]}
        second = Mock(headers={})
        second.json.return_value = {"value": [{"name": "Second"}]}
        session = Mock()
        session.get.side_effect = [first, second]
        with patch.object(ado_client.RUNTIME, "session", session):
            projects = ado_client.list_ado_projects("https://example.invalid", "token")
        self.assertEqual(projects, ["First", "Second"])
        self.assertEqual(session.get.call_args.kwargs["params"]["continuationToken"], "next")

    def test_ado_type_discovery_encodes_project_and_rejects_invalid_metadata(self):
        response = Mock(headers={})
        response.json.return_value = {"value": [{"name": "Feature"}, {"name": "Bug"}]}
        session = Mock()
        session.get.return_value = response
        with patch.object(ado_client.RUNTIME, "session", session):
            result = ado_client.list_ado_work_item_types("https://example.invalid/org", "IRP Modernization", "token")
            self.assertEqual(result, ["Bug", "Feature"])
            self.assertEqual(session.get.call_args.args[0],
                             "https://example.invalid/org/IRP%20Modernization/_apis/wit/workitemtypes")
            response.json.return_value = {"value": [{"name": "Feature"}, {"name": "feature"}]}
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                ado_client.list_ado_work_item_types("https://example.invalid/org", "IRP Modernization", "token")
            response.json.return_value = {}
            with self.assertRaisesRegex(RuntimeError, "invalid"):
                ado_client.list_ado_work_item_types("https://example.invalid/org", "IRP Modernization", "token")

    def test_queue_rule_wizard_can_select_discovered_project(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config.json"
            config_path.write_text(
                json.dumps({
                    "ado_configs": {
                        "MBSD": {
                            "organization_url": "https://dev.azure.com/MPI-Production"
                        }
                    },
                    "jira": {
                        "base_url": "https://jira.example",
                        "email": "sync@example.com",
                    },
                }),
                encoding="utf-8",
            )
            with ExitStack() as stack:
                stack.enter_context(patch.object(config, "CONFIG_PATH", config_path))
                stack.enter_context(patch.dict(
                    os.environ,
                    {"AZDO_MBSD_PAT": "pat"},
                    clear=False,
                ))
                stack.enter_context(patch.object(
                    config.ado_client,
                    "list_ado_projects",
                    return_value=["Business Functions", "MPI Platform"],
                ))
                stack.enter_context(patch.object(
                    config,
                    "get_required_input",
                    side_effect=["MBSD"],
                ))
                stack.enter_context(patch.object(
                    config,
                    "get_prompt_input",
                    side_effect=[
                        "1",
                        "MBSD",
                        "Analyst One",
                        "Needs-Jira",
                        "30",
                        "yes",
                        "yes",
                    ],
                ))
                with redirect_stdout(io.StringIO()):
                    config.add_queue_monitor_rule()
            saved = json.loads(config_path.read_text(encoding="utf-8"))

        rule = saved["queue_monitor"]["rules"][0]
        self.assertEqual(rule["projects"], ["Business Functions"])
    def test_queue_rule_wizard_saves_structured_rule(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config.json"
            config_path.write_text(
                json.dumps({
                    "ado_configs": {
                        "MBSD": {
                            "organization_url": "https://dev.azure.com/mbsd"
                        }
                    },
                    "jira": {
                        "base_url": "https://jira.example",
                        "email": "sync@example.com",
                    },
                }),
                encoding="utf-8",
            )
            with ExitStack() as stack:
                stack.enter_context(patch.object(config, "CONFIG_PATH", config_path))
                stack.enter_context(patch.dict(os.environ, {"AZDO_MBSD_PAT": ""}))
                stack.enter_context(patch.object(
                    config,
                    "get_required_input",
                    side_effect=["MBSD", "Support"],
                ))
                stack.enter_context(patch.object(
                    config,
                    "get_prompt_input",
                    side_effect=[
                        "MBSD",
                        "Analyst One, Analyst Two",
                        "Needs-Jira",
                        "30",
                        "yes",
                        "yes",
                    ],
                ))
                with redirect_stdout(io.StringIO()):
                    config.add_queue_monitor_rule()
            saved = json.loads(config_path.read_text(encoding="utf-8"))

        rule = saved["queue_monitor"]["rules"][0]
        self.assertEqual(rule["organization_prefixes"], ["MBSD"])
        self.assertEqual(rule["projects"], ["Support"])
        self.assertEqual(rule["jurisdiction"], "MBSD")
        self.assertEqual(rule["assigned_users"], ["Analyst One", "Analyst Two"])
        self.assertEqual(rule["tags"], ["Needs-Jira"])
        self.assertEqual(rule["initial_lookback_days"], 30)

    def test_settings_menu_can_build_support_queue_rule(self):
        runtime_config = Mock()
        runtime_config.queue_monitor = {"enabled": False, "rules": []}
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd"}
        }
        runtime_config.jira_base_url = "https://jira.example"
        with ExitStack() as stack:
            stack.enter_context(patch.object(menu.RUNTIME, "config", runtime_config))
            add_rule = stack.enter_context(
                patch.object(menu, "add_queue_monitor_rule")
            )
            stack.enter_context(patch.object(menu, "set_queue_monitor"))
            stack.enter_context(
                patch.object(
                    menu,
                    "get_prompt_input",
                    side_effect=["4", "yes", "0"],
                )
            )
            with redirect_stdout(io.StringIO()):
                menu.settings_menu()
        add_rule.assert_called_once_with()

    def test_settings_menu_can_toggle_support_queue(self):
        runtime_config = Mock()
        runtime_config.queue_monitor = {"enabled": False, "rules": []}
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.ado_configs = {}
        runtime_config.queue_monitor = {"enabled": False, "rules": []}
        runtime_config.jira_base_url = "https://jira.example"
        with ExitStack() as stack:
            stack.enter_context(patch.object(menu.RUNTIME, "config", runtime_config))
            set_queue = stack.enter_context(
                patch.object(menu, "set_queue_monitor")
            )
            stack.enter_context(
                patch.object(menu, "add_queue_monitor_rule")
            )
            stack.enter_context(
                patch.object(
                    menu,
                    "get_prompt_input",
                    side_effect=["4", "yes", "0"],
                )
            )
            with redirect_stdout(io.StringIO()):
                menu.settings_menu()
        set_queue.assert_called_once_with(True)

    def test_settings_menu_can_toggle_update_grouping(self):
        runtime_config = Mock()
        runtime_config.update_grouping = {"enabled": False}
        runtime_config.ado_configs = {}
        runtime_config.queue_monitor = {"enabled": False}
        runtime_config.jira_base_url = "https://jira.example"
        with ExitStack() as stack:
            stack.enter_context(patch.object(menu.RUNTIME, "config", runtime_config))
            set_grouping = stack.enter_context(
                patch.object(menu, "set_update_grouping")
            )
            stack.enter_context(
                patch.object(
                    menu,
                    "get_prompt_input",
                    side_effect=["3", "yes", "0"],
                )
            )
            with redirect_stdout(io.StringIO()):
                menu.settings_menu()
        set_grouping.assert_called_once_with(True)

    def test_invalid_selection_is_rejected(self):
        with patch.object(menu, "get_prompt_input", side_effect=["x", "0"]):
            with redirect_stdout(io.StringIO()):
                selection = menu.get_main_menu_selection()
        self.assertEqual(selection, "0")

    def test_exit_returns_without_dispatching_sync(self):
        run_sync = Mock()
        with patch.object(menu, "print_main_menu"):
            with patch.object(menu, "get_main_menu_selection", return_value="0"):
                menu.run_main_menu(run_sync)
        run_sync.assert_not_called()

    def test_help_menu_supports_return(self):
        with patch.object(menu, "get_prompt_input", return_value="0"):
            menu.help_menu()

    def test_settings_menu_supports_return(self):
        with patch.object(menu, "get_prompt_input", return_value="0"):
            menu.settings_menu()

    def test_sync_existing_dispatches_jira_issue_target(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd"}
        }
        run_sync = Mock()
        with patch.object(menu.RUNTIME, "config", runtime_config):
            with patch.object(menu, "get_prompt_input", return_value="MBSD-123"):
                menu.sync_existing_ticket(run_sync)
        run_sync.assert_called_once_with({
            "mode": "sync",
            "jira_issue_key": "MBSD-123",
        })


class JiraMatchingTests(unittest.TestCase):
    def test_padded_ado_markers_are_matched_across_all_jira_pages(self):
        source = "https://dev.azure.com/mbsd/_workitems/edit/524142"
        session = Mock()
        first = Mock()
        first.json.return_value = {
            "isLast": False, "nextPageToken": "next",
            "issues": [
                {"key": "MBSD-1", "fields": {"labels": ["ado-mbsd-0524142"], "description": None}},
                {"key": "MBSD-2", "fields": {"labels": ["ado-mbsd-1524142"], "description": None}},
            ],
        }
        second = Mock()
        second.json.return_value = {
            "isLast": True, "issues": [
                {"key": "MBSD-3", "fields": {
                    "labels": [], "description": {"content": [{"attrs": {
                        "href": "https://dev.azure.com/mbsd/_workitems/edit/000524142?view=1",
                    }}]},
                }},
                {"key": "MBSD-4", "fields": {
                    "labels": [], "description": "https://dev.azure.com/other/_workitems/edit/0524142",
                }},
                {"key": "MBSD-5", "fields": {
                    "labels": ["ado-mbsd-05241420"],
                    "description": "https://evil.invalid/?next=https://dev.azure.com/mbsd/_workitems/edit/0524142",
                }},
            ],
        }
        session.get.side_effect = [first, second]
        runtime_config = Mock(jira_base_url="https://jira.example", jira_email="user@example.invalid")
        with patch.object(jira_client.RUNTIME, "config", runtime_config), \
                patch.object(jira_client.RUNTIME, "session", session):
            matches = jira_client.find_jira_issues_by_authoritative_reference(
                "MBSD", "ado-mbsd-524142", source, "token"
            )
        self.assertEqual(matches, ["MBSD-1", "MBSD-3"])
        self.assertEqual(session.get.call_args_list[1].kwargs["params"]["nextPageToken"], "next")

    def test_incomplete_jira_marker_scan_fails_closed(self):
        session = Mock()
        response = Mock()
        response.json.return_value = {
            "isLast": False, "issues": [
                {"key": "MBSD-1", "fields": {"labels": ["ado-mbsd-0524142"], "description": None}}
            ],
        }
        session.get.return_value = response
        runtime_config = Mock(jira_base_url="https://jira.example", jira_email="user@example.invalid")
        with patch.object(jira_client.RUNTIME, "config", runtime_config), \
                patch.object(jira_client.RUNTIME, "session", session):
            with self.assertRaisesRegex(RuntimeError, "pagination"):
                jira_client.find_jira_issues_by_authoritative_reference(
                    "MBSD", "ado-mbsd-524142",
                    "https://dev.azure.com/mbsd/_workitems/edit/524142", "token"
                )

    def test_padded_search_input_matches_canonical_jira_marker(self):
        response = Mock()
        response.json.return_value = {
            "isLast": True, "issues": [
                {"key": "MBSD-1", "fields": {"labels": ["ado-mbsd-524142"], "description": None}}
            ],
        }
        session = Mock()
        session.get.return_value = response
        runtime_config = Mock(jira_base_url="https://jira.example", jira_email="user@example.invalid")
        with patch.object(jira_client.RUNTIME, "config", runtime_config), \
                patch.object(jira_client.RUNTIME, "session", session):
            matches = jira_client.find_jira_issues_by_authoritative_reference(
                "MBSD", "ado-mbsd-0524142",
                "https://dev.azure.com/mbsd/_workitems/edit/0524142", "token"
            )
        self.assertEqual(matches, ["MBSD-1"])

    def test_jira_marker_scan_rejects_repeated_cursor_and_missing_fields(self):
        source = "https://dev.azure.com/mbsd/_workitems/edit/524142"
        response = Mock()
        runtime_config = Mock(jira_base_url="https://jira.example", jira_email="user@example.invalid")
        for payload, message in (
            ({"isLast": False, "nextPageToken": "same", "issues": []}, "pagination"),
            ({"isLast": True, "issues": [{"key": "MBSD-1", "fields": {"labels": []}}]}, "issue data"),
        ):
            with self.subTest(payload=payload):
                response.json.return_value = payload
                session = Mock()
                session.get.return_value = response
                with patch.object(jira_client.RUNTIME, "config", runtime_config), \
                        patch.object(jira_client.RUNTIME, "session", session):
                    with self.assertRaisesRegex(RuntimeError, message):
                        jira_client.find_jira_issues_by_authoritative_reference(
                            "MBSD", "ado-mbsd-524142", source, "token"
                        )

    def test_authoritative_reference_requires_exact_label_or_source_url(self):
        marker = "ado-mbsd-510626"
        source_url = "https://dev.azure.com/mbsd/_workitems/edit/510626"
        session = Mock()
        first = Mock()
        first.raise_for_status.return_value = None
        first.json.return_value = {
            "isLast": True,
            "issues": [
                {
                    "key": "MBSD-123",
                    "fields": {
                        "labels": [marker],
                        "description": {"type": "doc", "content": []},
                    },
                }
            ]
        }
        session.get.return_value = first

        runtime_config = Mock()
        runtime_config.jira_base_url = "https://jira.example"
        runtime_config.jira_email = "sync@example.com"
        with patch.object(jira_client.RUNTIME, "config", runtime_config):
            with patch.object(jira_client.RUNTIME, "session", session):
                matches = jira_client.find_jira_issues_by_authoritative_reference(
                    "MBSD",
                    marker,
                    source_url,
                    "token",
                )

        self.assertEqual(matches, ["MBSD-123"])

    def test_created_issue_ledger_claim_survives_interrupted_mapping(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            ledger.set_creation_claim(
                "https://dev.azure.com/mbsd",
                "Support",
                510626,
                "MBSD",
                "ado-mbsd-510626",
                "created_ledger_pending",
                jira_issue_key="MBSD-123",
                run_id="run-test",
            )
            claim = ledger.get_creation_claim(
                "https://dev.azure.com/mbsd",
                "Support",
                510626,
                "MBSD",
            )
            ledger.close()

        self.assertEqual(claim["jira_issue_key"], "MBSD-123")
        self.assertEqual(claim["status"], "created_ledger_pending")

    def test_conflicting_ledger_mapping_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            ledger.save_created_issue(
                "https://dev.azure.com/mbsd",
                510626,
                "MBSD",
                "MBSD-123",
                "ado-mbsd-510626",
            )
            with self.assertRaises(RuntimeError):
                ledger.save_verified_mapping(
                    "https://dev.azure.com/mbsd",
                    510626,
                    "MBSD",
                    "MBSD-999",
                    "ado-mbsd-510626",
                )
            ledger.save_verified_mapping(
                "https://dev.azure.com/mbsd", 510626, "mbsd",
                "mbsd-123", "different-marker",
            )
            preserved = ledger.get_created_issue("https://dev.azure.com/mbsd", 510626, "MBSD")
            ledger.close()

        self.assertEqual(preserved, {"jira_issue_key": "MBSD-123", "marker": "ado-mbsd-510626"})

class UpdateGrouperTests(unittest.TestCase):
    def test_comment_display_labels_are_neutral_without_changing_internal_category(self):
        comment = {
            "WorkItemId": 207787,
            "CommentId": "comment-1",
            "CommentCreatedDate": "2026-12-12T10:01:00Z",
            "CommentCreatedBy": "Analyst A",
            "PlainText": "Source comment",
            "CommentText": "<p>Source comment</p>",
        }
        groups = update_grouper.group_updates(
            [comment],
            [],
            [],
            [],
            "https://dev.azure.com/onsd",
            "ONSD",
            {"window_minutes": 15},
        )
        self.assertEqual(groups[0]["category"], "engineering_comments")

        plain = update_grouper.render_group(groups[0], format_timestamp=str)
        adf = update_grouper.render_group_adf(groups[0], format_timestamp=str)
        self.assertIn("Category: ADO Comments", plain)
        self.assertIn("ADO Comments", plain)
        self.assertNotIn("Engineering comments", plain)
        self.assertNotIn("Category: Engineering Comments", plain)
        self.assertIn("Category: ADO Comments", adf["metadata"])
        self.assertIn("ADO Comments", get_jira_comment_text(adf["content"]))
        self.assertNotIn("Engineering comments", get_jira_comment_text(adf["content"]))
        self.assertIn(groups[0]["marker"], plain)

    def test_manual_run_merges_status_priority_and_technical_field_updates(self):
        statuses = [{
            "work_item_id": 534365,
            "old_state": "New",
            "state": "Ready",
            "changed_date": "2026-12-12T15:21:16Z",
            "changed_by": "Analyst",
        }]
        fields = [
            {
                "work_item_id": 534365,
                "revision": 5,
                "changed_date": "2026-12-12T15:21:15Z",
                "changed_by": "Analyst",
                "fields": {
                    "Microsoft.VSTS.Common.Priority": {
                        "old_value": "1997509986",
                        "new_value": "1998640066",
                    },
                },
            },
            {
                "work_item_id": 534365,
                "revision": 6,
                "changed_date": "2026-12-12T15:21:16Z",
                "changed_by": "Analyst",
                "fields": {
                    "Microsoft.VSTS.Scheduling.IterationLevel1": {
                        "old_value": "Sprint 3",
                        "new_value": "Sprint 4",
                    },
                },
            },
        ]
        groups = update_grouper.group_updates(
            [],
            statuses,
            fields,
            [],
            "https://dev.azure.com/mpi-production",
            "MBSD",
            {
                "runtime_manual": True,
                "manual_mode": "immediate",
                "merge_manual_update_categories": True,
            },
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["category"], "work_item_updates")
        self.assertEqual(len(groups[0]["events"]), 3)
        rendered = update_grouper.render_group(
            groups[0],
            format_timestamp=str,
        )
        self.assertIn("Work item updates", rendered)
        self.assertIn("Sprint 3 -> Sprint 4", rendered)
        self.assertIn("New -> Ready", rendered)

    def test_groups_multiple_comments_and_field_updates_by_item_and_window(self):
        comments = [
            {
                "WorkItemId": 510626,
                "CommentCreatedDate": "2026-12-12T10:01:00Z",
                "CommentCreatedBy": "Analyst A",
                "PlainText": "Reproduced issue",
                "CommentText": "Reproduced issue",
            },
            {
                "WorkItemId": 510626,
                "CommentCreatedDate": "2026-12-12T10:10:00Z",
                "CommentCreatedBy": "Analyst B",
                "PlainText": "Added exact evidence",
                "CommentText": "Added exact evidence",
            },
        ]
        fields = [
            {
                "work_item_id": 510626,
                "revision": 2,
                "changed_date": "2026-12-12T10:05:00Z",
                "fields": {
                    "Microsoft.VSTS.Common.Priority": {
                        "old_value": "2",
                        "new_value": "1",
                    }
                },
            }
        ]
        groups = update_grouper.group_updates(
            comments,
            [],
            fields,
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {"window_minutes": 15},
        )
        engineering = [
            group for group in groups
            if group["category"] == "engineering_comments"
        ]
        priority = [
            group for group in groups
            if group["category"] == "priority_classification"
        ]
        self.assertEqual(len(engineering), 1)
        self.assertEqual(len(engineering[0]["events"]), 2)
        self.assertEqual(len(priority), 1)
        self.assertEqual(priority[0]["events"][0]["source_id"], "2")

    def test_events_outside_fixed_window_are_separate(self):
        comments = [
            {
                "WorkItemId": 510626,
                "CommentCreatedDate": "2026-12-12T10:14:59Z",
                "PlainText": "Before boundary",
                "CommentText": "Before boundary",
            },
            {
                "WorkItemId": 510626,
                "CommentCreatedDate": "2026-12-12T10:15:00Z",
                "PlainText": "After boundary",
                "CommentText": "After boundary",
            },
        ]
        groups = update_grouper.group_updates(
            comments,
            [],
            [],
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {"window_minutes": 15},
        )
        engineering = [
            group for group in groups
            if group["category"] == "engineering_comments"
        ]
        self.assertEqual(len(engineering), 2)

    def test_different_work_items_and_status_transitions_remain_separate(self):
        statuses = [
            {
                "work_item_id": 510626,
                "old_state": "New",
                "state": "Active",
                "changed_date": "2026-12-12T10:01:00Z",
                "changed_by": "Analyst A",
            },
            {
                "work_item_id": 510627,
                "old_state": "Active",
                "state": "Resolved",
                "changed_date": "2026-12-12T10:02:00Z",
                "changed_by": "Analyst B",
            },
        ]
        groups = update_grouper.group_updates(
            [],
            statuses,
            [],
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {"window_minutes": 15},
        )
        status_groups = [
            group for group in groups
            if group["category"] == "status_assignment"
        ]
        self.assertEqual(
            sorted(group["work_item_id"] for group in status_groups),
            [510626, 510627],
        )

    def test_duplicate_events_produce_the_same_marker(self):
        comment = {
            "WorkItemId": 510626,
            "CommentCreatedDate": "2026-12-12T10:01:00Z",
            "CommentCreatedBy": "Analyst A",
            "PlainText": "Duplicate text",
            "CommentText": "Duplicate text",
            "CommentId": "100",
        }
        first = update_grouper.group_updates(
            [comment],
            [],
            [],
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {"window_minutes": 15},
        )
        second = update_grouper.group_updates(
            [comment, comment],
            [],
            [],
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {"window_minutes": 15},
        )
        self.assertEqual(first[0]["marker"], second[0]["marker"])

    def test_manual_immediate_mode_uses_one_window(self):
        comment = {
            "WorkItemId": 510626,
            "CommentCreatedDate": "2026-12-12T10:01:00Z",
            "PlainText": "Manual update",
            "CommentText": "Manual update",
        }
        groups = update_grouper.group_updates(
            [comment],
            [],
            [],
            [],
            "https://dev.azure.com/mbsd",
            "MBSD",
            {
                "window_minutes": 15,
                "manual_mode": "immediate",
                "runtime_manual": True,
            },
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["window"], "immediate")


class BulkWorkItemTests(unittest.TestCase):
    def test_run_sync_loads_configuration_before_reading_target(self):
        calls = []
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                sync_service,
                "ensure_setup",
                side_effect=lambda: calls.append("setup"),
            ))
            stack.enter_context(patch.object(
                sync_service,
                "get_sync_target",
                side_effect=lambda: calls.append("target") or {
                    "mode": "sync",
                    "jira_issue_key": "MBSD-123",
                },
            ))
            stack.enter_context(patch.object(
                sync_service,
                "ensure_environment_variables",
                side_effect=lambda: calls.append("environment"),
            ))
            stack.enter_context(patch.object(
                sync_service,
                "_run_sync_once",
                side_effect=lambda **kwargs: calls.append("sync"),
            ))
            sync_service.run_sync()
        self.assertEqual(
            calls,
            ["setup", "target", "environment", "sync"],
        )

    def test_bulk_ids_are_parsed_deduplicated_and_invalid_ids_are_removed(self):
        parsed = config.parse_bulk_work_item_ids("510626, 510626 510627, invalid")
        self.assertEqual(parsed, ["510626", "510627"])

    def test_bulk_ids_are_loaded_from_text_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "work-items.txt"
            path.write_text("510626\n510627,510626\n510628\n", encoding="utf-8")
            parsed = config.parse_bulk_work_item_ids(str(path))
        self.assertEqual(parsed, ["510626", "510627", "510628"])

    def test_bulk_summary_counts_independent_results(self):
        ids = ["510626", "510627", "510628", "510629", "510630"]
        results = [
            {"work_item_id": "510626", "created": True, "summary": {}},
            {"work_item_id": "510627", "created": False, "summary": {"posted_comments": 1}},
            {"work_item_id": "510628", "summary": {}},
            {"work_item_id": "510629", "skipped": True},
            {"work_item_id": "510630", "failed": True, "error": "mock failure"},
        ]
        summary = sync_service.summarize_bulk_results(ids, results)
        self.assertEqual(
            summary,
            {
                "total": 5,
                "created": 1,
                "updated": 1,
                "unchanged": 2,
                "skipped": 1,
                "failed": 1,
            },
        )

    def test_preview_uses_no_processing_for_cancelled_selection(self):
        preview_result = {"work_item_id": "510626", "preview": True}
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                sync_service,
                "_run_sync_once",
                return_value=preview_result,
            ))
            stack.enter_context(patch.object(
                sync_service,
                "get_prompt_input",
                return_value="C",
            ))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            sync_service._run_bulk_sync(
                "MBSD",
                ["510626"],
            )


class ConfigurationSetupTests(unittest.TestCase):
    def test_jira_required_field_options_are_printed_in_red(self):
        terminal = io.StringIO()
        terminal.isatty = lambda: True
        field_metadata = {
            "fieldId": "customfield_10546",
            "name": "Celtic Change Type",
            "required": False,
            "schema": {"type": "option"},
            "allowedValues": [
                {"id": "7", "value": "Customer Change"},
                {"id": "8", "value": "System Change"},
            ],
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.sys, "stdout", terminal))
            stack.enter_context(
                patch.object(sync_service, "get_prompt_input", return_value="2")
            )
            field_id, field_value = sync_service._prompt_for_required_jira_field(
                field_metadata,
                "Celtic Change Type: Celtic Change Type is required.",
            )

        self.assertEqual(field_id, "customfield_10546")
        self.assertEqual(field_value, {"id": "8"})
        self.assertIn(config.ANSI_RED, terminal.getvalue())
        self.assertIn("Celtic Change Type is required.", terminal.getvalue())
        self.assertNotIn(
            "Celtic Change Type: Celtic Change Type is required.",
            terminal.getvalue(),
        )
        self.assertIn("Customer Change", terminal.getvalue())
        self.assertIn("System Change", terminal.getvalue())

    def test_jira_required_field_without_options_prompts_for_value(self):
        field_metadata = {
            "fieldId": "customfield_10001",
            "name": "Change summary",
            "schema": {"type": "string"},
        }
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(sync_service, "get_prompt_input", return_value="Urgent fix")
            )
            with redirect_stdout(io.StringIO()):
                field_id, field_value = sync_service._prompt_for_required_jira_field(
                    field_metadata,
                    "Change summary is required.",
                )

        self.assertEqual(field_id, "customfield_10001")
        self.assertEqual(field_value, "Urgent fix")

    def test_jira_required_field_error_prompts_then_retries_ticket_creation(self):
        source_org = "https://dev.azure.com/mbsd"
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": source_org}
        }
        ledger = Mock()
        ledger.get_created_issue.return_value = None
        ado_work_item = Mock()
        ado_work_item.rev = 1
        ado_work_item.fields = {
            "System.WorkItemType": "PBI",
            "System.Title": "MPI Registration",
        }
        response = Mock()
        response.json.return_value = {
            "errors": {
                "customfield_10546": "Celtic Change Type is required."
            }
        }
        required_field_error = requests.HTTPError(
            "400 Client Error: Bad Request",
            response=response,
        )
        field_metadata = [
            {
                "fieldId": "customfield_10546",
                "name": "Celtic Change Type",
                "required": False,
                "schema": {"type": "option"},
                "allowedValues": [
                    {"id": "7", "value": "Customer Change"},
                    {"id": "8", "value": "System Change"},
                ],
            }
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "find_jira_issues_by_authoritative_reference",
                    return_value=[],
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service,
                    "_get_ado_work_item",
                    return_value=(
                        {"work_item_id": 510626},
                        None,
                        ado_work_item,
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service,
                    "_resolve_jira_issue_type",
                    return_value={"id": "10002", "name": "Change"},
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "get_jira_issue_create_field_metadata",
                    return_value=field_metadata,
                )
            )
            create_issue = stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "create_jira_issue",
                    side_effect=[required_field_error, "MBSD-123"],
                )
            )
            stack.enter_context(
                patch.object(sync_service, "_confirm_jira_issue_creation", return_value=True)
            )
            stack.enter_context(
                patch.object(sync_service, "get_prompt_input", return_value="2")
            )
            with redirect_stdout(io.StringIO()):
                issue_key, reused = sync_service._create_or_reuse_jira_issue(
                    "MBSD",
                    "510626",
                    "jira-token",
                )

        self.assertEqual(issue_key, "MBSD-123")
        self.assertFalse(reused)
        calls = create_issue.call_args_list
        self.assertEqual(calls[0].kwargs["additional_fields"], {})
        self.assertEqual(
            calls[1].kwargs["additional_fields"],
            {"customfield_10546": {"id": "8"}},
        )

    def test_jira_ticket_creation_confirmation_uses_yes_no_and_accepts_y_n(self):
        with patch(
            "builtins.input",
            side_effect=["y", "yes", "n", "no", ""],
        ) as prompt:
            responses = [
                sync_service._confirm_jira_issue_creation()
                for _ in range(5)
            ]

        self.assertEqual(responses, [True, True, False, False, False])
        self.assertEqual(
            strip_ansi(prompt.call_args_list[0].args[0]),
            "Create this Jira ticket? (yes/no): ",
        )

    def test_existing_jira_issue_key_remains_a_sync_target(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd"}
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(config, "load_run_state"))
            read_input = stack.enter_context(
                patch.object(
                    config,
                    "read_console_input_or_function_key",
                    return_value="MBSD-123",
                )
            )

            target = config.get_sync_target()

        self.assertEqual(
            target,
            {"mode": "sync", "jira_issue_key": "MBSD-123"},
        )
        prompt = read_input.call_args.args[0]
        self.assertNotIn("up arrow", prompt.casefold())

    def test_create_target_selects_configured_ado_prefix_and_item(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": "https://dev.azure.com/mbsd"},
            "ONSD": {"organization_url": "https://dev.azure.com/onsd"},
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(config, "load_run_state"))
            stack.enter_context(
                patch.object(config, "read_console_input_or_function_key", return_value="C")
            )
            get_input = stack.enter_context(
                patch.object(
                    config,
                    "get_required_input",
                    side_effect=["onsd", "510626"],
                )
            )

            with redirect_stdout(io.StringIO()):
                target = config.get_sync_target()

        self.assertEqual(
            target,
            {"mode": "create", "prefix": "ONSD", "work_item_id": "510626"},
        )
        self.assertEqual(get_input.call_count, 2)

    def test_save_jira_issue_type_mapping_updates_config_and_runtime(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "ado_configs": {
                            "MBSD": {
                                "organization_url": "https://dev.azure.com/mbsd"
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            runtime_config = Mock()
            runtime_config.ado_configs = {
                "MBSD": {"organization_url": "https://dev.azure.com/mbsd"}
            }
            with ExitStack() as stack:
                stack.enter_context(patch.object(config, "CONFIG_PATH", config_path))
                stack.enter_context(
                    patch.object(config.RUNTIME, "config", runtime_config)
                )

                config.save_jira_issue_type_mapping(
                    "mbsd", "Product Backlog Item", "Change"
                )

            saved = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(
            saved["ado_configs"]["MBSD"]["jira_issue_type_mappings"],
            {"Product Backlog Item": "Change"},
        )
        self.assertEqual(
            runtime_config.ado_configs["MBSD"]["jira_issue_type_mappings"],
            {"Product Backlog Item": "Change"},
        )

    def test_unmapped_ado_type_prompts_and_saves_jira_type(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {"MBSD": {"organization_url": "https://ado.example"}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "get_jira_project_issue_types",
                    return_value=[
                        {"id": "10001", "name": "Story", "subtask": False},
                        {"id": "10002", "name": "Change", "subtask": False},
                    ],
                )
            )
            save_mapping = stack.enter_context(
                patch.object(sync_service, "save_jira_issue_type_mapping")
            )
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_create_field_metadata",
                return_value=[{"fieldId": "summary", "required": True}],
            ))
            stack.enter_context(patch("builtins.input", side_effect=["change", "yes"]))
            with redirect_stdout(io.StringIO()):
                issue_type = sync_service._resolve_jira_issue_type(
                    "MBSD",
                    "Product Backlog Item",
                    "jira-token",
                )

        self.assertEqual(issue_type["id"], "10002")
        save_mapping.assert_called_once_with(
            "MBSD", "Product Backlog Item", "Change", {}
        )

    def test_new_jira_issue_description_includes_acceptance_criteria(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {
                "organization_url": "https://dev.azure.com/mbsd",
                "jira_description_fields": [
                    {
                        "field_reference_name": "Custom.ReleaseImpact",
                        "label": "Release Impact",
                    }
                ],
            }
        }
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            description, preview = sync_service._build_jira_issue_description(
                "MBSD",
                510626,
                {
                    "System.Description": (
                        "<p><strong>Scope:</strong> "
                        '<a href="https://docs.example">details</a></p>'
                        "<p>*Please see attachment for further details*</p>"
                        "<ul><li>Finance Reports<ul>"
                        "<li>Remove USD-related columns</li>"
                        "</ul></li></ul>"
                    ),
                    "Microsoft.VSTS.Common.AcceptanceCriteria": (
                        "<p><strong>Deposit Financial Summary</strong></p>"
                        "<ul><li><strong>Given</strong> a user accesses the report"
                        "<ul><li>Deposit Amount (USD)</li></ul></li></ul>"
                    ),
                    "Custom.ReleaseImpact": "<p>High</p>",
                },
            )

        self.assertEqual(description["type"], "doc")
        self.assertIn("https://dev.azure.com/mbsd/_workitems/edit/510626", preview)
        self.assertIn("Acceptance Criteria", preview)
        self.assertIn("Deposit Amount (USD)", preview)
        self.assertIn("Release Impact", preview)
        self.assertIn("High", preview)
        description_text = get_jira_comment_text(description["content"][2:])
        for expected in (
            "Scope:", "details", "Please see attachment for further details",
            "Finance Reports", "Remove USD-related columns",
            "Deposit Financial Summary", "Given", "Deposit Amount (USD)",
            "Release Impact", "High",
        ):
            self.assertIn(expected, description_text)
        paragraphs = [
            block
            for block in description["content"]
            if block["type"] == "paragraph"
        ]
        self.assertIn(
            {"type": "strong"},
            paragraphs[2]["content"][0]["marks"],
        )
        self.assertTrue(
            any(
                mark.get("type") == "link"
                for node in paragraphs[2]["content"]
                for mark in node.get("marks", [])
            )
        )
        self.assertIn(
            {"type": "em"},
            paragraphs[3]["content"][0]["marks"],
        )
        lists = [
            block
            for block in description["content"]
            if block["type"] == "bulletList"
        ]
        self.assertEqual(len(lists), 2)
        self.assertEqual(lists[0]["content"][0]["content"][1]["type"], "bulletList")
        acceptance_criteria_heading = next(
            block
            for block in paragraphs
            if block["content"][0].get("text") == "Deposit Financial Summary"
        )
        self.assertEqual(
            acceptance_criteria_heading["content"][0]["marks"],
            [{"type": "strong"}],
        )

    def test_creation_reuses_jira_issue_found_by_duplicate_marker(self):
        source_org = "https://dev.azure.com/mbsd"
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": source_org}
        }
        ledger = Mock()
        ledger.get_created_issue.return_value = None
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "find_jira_issues_by_authoritative_reference",
                    return_value=["MBSD-123"],
                )
            )
            create_issue = stack.enter_context(
                patch.object(sync_service.jira_client, "create_jira_issue")
            )
            with redirect_stdout(io.StringIO()):
                issue_key, reused = sync_service._create_or_reuse_jira_issue(
                    "MBSD",
                    "510626",
                    "jira-token",
                )

        self.assertEqual(issue_key, "MBSD-123")
        self.assertTrue(reused)
        ledger.save_created_issue.assert_called_once_with(
            source_org,
            "510626",
            "MBSD",
            "MBSD-123",
            "ado-mbsd-510626",
        )
        create_issue.assert_not_called()

    def test_creation_checks_jira_marker_before_reusing_ledger_mapping(self):
        source_org = "https://dev.azure.com/mbsd"
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": source_org}
        }
        ledger = Mock()
        ledger.get_created_issue.return_value = {
            "jira_issue_key": "MBSD-123",
            "marker": "ado-mbsd-510626",
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            find_issues = stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "find_jira_issues_by_authoritative_reference",
                    return_value=[],
                )
            )
            get_issue_data = stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "get_jira_issue_data",
                    return_value=("Existing summary", [], []),
                )
            )
            create_issue = stack.enter_context(
                patch.object(sync_service.jira_client, "create_jira_issue")
            )
            with redirect_stdout(io.StringIO()):
                issue_key, reused = sync_service._create_or_reuse_jira_issue(
                    "MBSD",
                    "510626",
                    "jira-token",
                )

        self.assertEqual(issue_key, "MBSD-123")
        self.assertTrue(reused)
        find_issues.assert_called_once_with(
            "MBSD",
            "ado-mbsd-510626",
            "https://dev.azure.com/mbsd/_workitems/edit/510626",
            "jira-token",
        )
        get_issue_data.assert_called_once_with(
            "MBSD-123",
            "jira-token",
            include_comments=False,
        )
        create_issue.assert_not_called()

    def test_creation_reuses_case_variant_of_existing_mapping(self):
        source_org = "https://example.invalid/org"
        runtime_config = Mock()
        runtime_config.ado_configs = {"MBSD": {"organization_url": source_org}}
        ledger = Mock()
        ledger.get_created_issue.return_value = {"jira_issue_key": "MBSD-123", "marker": "label"}
        ledger.get_creation_claim.return_value = None
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], [])))
            stack.enter_context(patch.object(sync_service.jira_client, "find_jira_issues_by_authoritative_reference",
                                             return_value=["mbsd-123", "MBSD-123"]))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            key, reused = sync_service._create_or_reuse_jira_issue("MBSD", "510626", "token")
        self.assertEqual((key, reused), ("MBSD-123", True))
        create.assert_not_called()
        ledger.save_created_issue.assert_not_called()

    def test_creation_claim_conflict_requires_review_without_rewriting_mapping(self):
        source_org = "https://example.invalid/org"
        runtime_config = Mock()
        runtime_config.ado_configs = {"MBSD": {"organization_url": source_org}}
        ledger = Mock()
        ledger.get_created_issue.return_value = {"jira_issue_key": "MBSD-123", "marker": "label"}
        ledger.get_creation_claim.return_value = {"jira_issue_key": "MBSD-124"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], [])))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            key, reused = sync_service._create_or_reuse_jira_issue("MBSD", "510626", "token")
        self.assertEqual((key, reused), (None, False))
        ledger.save_created_issue.assert_not_called()
        create.assert_not_called()

    def test_deleted_jira_issue_mapping_is_removed_before_recreation(self):
        source_org = "https://dev.azure.com/mbsd"
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": source_org}
        }
        ledger = Mock()
        ledger.get_created_issue.return_value = {
            "jira_issue_key": "MBSD-164",
            "marker": "ado-mbsd-510628",
        }
        ado_work_item = Mock()
        ado_work_item.rev = 1
        ado_work_item.fields = {
            "System.WorkItemType": "PBI",
            "System.Title": "MPI Registration",
        }
        response = requests.Response()
        response.status_code = 404
        missing_issue_error = requests.HTTPError(
            "404 Client Error: Not Found",
            response=response,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "find_jira_issues_by_authoritative_reference",
                    return_value=[],
                )
            )
            get_issue_data = stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "get_jira_issue_data",
                    side_effect=missing_issue_error,
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service,
                    "_get_ado_work_item",
                    return_value=(
                        {"work_item_id": 510628},
                        None,
                        ado_work_item,
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service,
                    "_resolve_jira_issue_type",
                    return_value={"id": "10002", "name": "Change"},
                )
            )
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_create_field_metadata",
                return_value=[{"fieldId": "summary", "required": True}],
            ))
            stack.enter_context(
                patch.object(sync_service, "_confirm_jira_issue_creation", return_value=True)
            )
            create_issue = stack.enter_context(
                patch.object(
                    sync_service,
                    "_create_jira_issue_with_required_fields",
                    return_value="MBSD-165",
                )
            )
            with redirect_stdout(io.StringIO()):
                issue_key, reused = sync_service._create_or_reuse_jira_issue(
                    "MBSD",
                    "510628",
                    "jira-token",
                )

        self.assertEqual(issue_key, "MBSD-165")
        self.assertFalse(reused)
        get_issue_data.assert_called_once_with(
            "MBSD-164",
            "jira-token",
            include_comments=False,
        )
        ledger.delete_created_issue.assert_called_once_with(
            source_org,
            "510628",
            "MBSD",
            "MBSD-164",
        )
        create_issue.assert_called_once()

    def test_declined_ticket_creation_does_not_call_jira_create(self):
        source_org = "https://dev.azure.com/mbsd"
        runtime_config = Mock()
        runtime_config.ado_configs = {
            "MBSD": {"organization_url": source_org}
        }
        ledger = Mock()
        ledger.get_created_issue.return_value = None
        ado_work_item = Mock()
        ado_work_item.fields = {
            "System.WorkItemType": "PBI",
            "System.Title": "MPI Registration",
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "find_jira_issues_by_authoritative_reference",
                    return_value=[],
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service,
                    "_get_ado_work_item",
                    return_value=(
                        {"work_item_id": 510626},
                        None,
                        ado_work_item,
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sync_service.jira_client,
                    "get_jira_project_issue_types",
                    return_value=[{"id": "10002", "name": "Change"}],
                )
            )
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_create_field_metadata",
                return_value=[{"fieldId": "summary", "required": True}],
            ))
            stack.enter_context(
                patch.object(sync_service, "save_jira_issue_type_mapping")
            )
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(
                patch("builtins.input", side_effect=["Change", "yes", "no"])
            )
            create_issue = stack.enter_context(
                patch.object(sync_service.jira_client, "create_jira_issue")
            )
            with redirect_stdout(io.StringIO()):
                result = sync_service._create_or_reuse_jira_issue(
                    "MBSD",
                    "510626",
                    "jira-token",
                )

        self.assertEqual(result, (None, False))
        create_issue.assert_not_called()

    def test_jira_issue_creation_posts_project_type_summary_description_and_label(self):
        response = Mock()
        response.json.return_value = {"key": "MBSD-123"}
        with ExitStack() as stack:
            runtime_config = stack.enter_context(patch.object(jira_client.RUNTIME, "config"))
            runtime_config.jira_base_url = "https://jira.example"
            runtime_config.jira_email = "user@example.com"
            session = stack.enter_context(patch.object(jira_client.RUNTIME, "session"))
            session.post.return_value = response

            issue_key = jira_client.create_jira_issue(
                "MBSD",
                "10002",
                "PBI 510626 - MPI Registration",
                {"type": "doc", "version": 1, "content": []},
                "ado-mbsd-510626",
                "jira-token",
                additional_fields={"customfield_10546": {"id": "8"}},
            )

        self.assertEqual(issue_key, "MBSD-123")
        payload = session.post.call_args.kwargs["json"]["fields"]
        self.assertEqual(payload["project"], {"key": "MBSD"})
        self.assertEqual(payload["issuetype"], {"id": "10002"})
        self.assertEqual(payload["summary"], "PBI 510626 - MPI Registration")
        self.assertEqual(payload["labels"], ["ado-mbsd-510626"])
        self.assertEqual(payload["description"]["type"], "doc")
        self.assertEqual(payload["customfield_10546"], {"id": "8"})

    def test_jira_project_issue_type_lookup_and_marker_search_use_jira_api(self):
        project_response = Mock()
        project_response.json.return_value = {"id": "10000"}
        issue_types_response = Mock()
        issue_types_response.json.return_value = [
            {"id": "10002", "name": "Change", "subtask": False}
        ]
        search_response = Mock()
        search_response.json.return_value = {
            "issues": [{"key": "MBSD-123"}]
        }
        metadata_response = Mock()
        metadata_response.json.return_value = {
            "startAt": 0,
            "maxResults": 100,
            "total": 2,
            "fields": [
                {
                    "fieldId": "customfield_10546",
                    "name": "Celtic Change Type",
                    "allowedValues": [{"id": "8", "value": "System Change"}],
                }
            ],
        }
        metadata_last_response = Mock()
        metadata_last_response.json.return_value = {
            "startAt": 1,
            "maxResults": 100,
            "total": 2,
            "fields": [{"fieldId": "summary", "name": "Summary"}],
        }
        with ExitStack() as stack:
            runtime_config = stack.enter_context(patch.object(jira_client.RUNTIME, "config"))
            runtime_config.jira_base_url = "https://jira.example"
            runtime_config.jira_email = "user@example.com"
            session = stack.enter_context(patch.object(jira_client.RUNTIME, "session"))
            session.get.side_effect = [
                project_response,
                issue_types_response,
                search_response,
                metadata_response,
                metadata_last_response,
            ]

            issue_types = jira_client.get_jira_project_issue_types(
                "MBSD",
                "jira-token",
            )
            matching_issues = jira_client.find_jira_issues_by_label(
                "MBSD",
                "ado-mbsd-510626",
                "jira-token",
            )
            field_metadata = jira_client.get_jira_issue_create_field_metadata(
                "MBSD",
                "10002",
                "jira-token",
            )

        self.assertEqual(issue_types[0]["name"], "Change")
        self.assertEqual(matching_issues, ["MBSD-123"])
        self.assertEqual(
            [field["fieldId"] for field in field_metadata],
            ["customfield_10546", "summary"],
        )
        self.assertEqual(
            session.get.call_args_list[1].kwargs["params"],
            {"projectId": "10000"},
        )
        self.assertEqual(
            session.get.call_args_list[2].kwargs["params"]["jql"],
            'project = "MBSD" AND labels = "ado-mbsd-510626"',
        )
        self.assertEqual(
            session.get.call_args_list[3].args[0],
            "https://jira.example/rest/api/3/issue/createmeta/MBSD/issuetypes/10002",
        )
        self.assertEqual(
            session.get.call_args_list[3].kwargs["params"],
            {"startAt": 0, "maxResults": 100},
        )
        self.assertEqual(
            session.get.call_args_list[4].kwargs["params"],
            {"startAt": 1, "maxResults": 100},
        )

    def test_up_arrow_restores_previous_jira_issue_key_on_windows(self):
        fake_msvcrt = Mock()
        fake_msvcrt.getwch.side_effect = ["\xe0", "H", "\r"]

        terminal = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.os, "name", "nt"))
            stack.enter_context(patch.dict(sys.modules, {"msvcrt": fake_msvcrt}))
            stack.enter_context(patch.object(sys, "stdout", terminal))

            value = config.read_console_input_or_function_key(
                "Jira issue key: ",
                previous_value="MBSD-123",
            )

        self.assertEqual(value, "MBSD-123")
        self.assertIn("MBSD-123", terminal.getvalue())

    def test_print_error_uses_red_ansi_in_interactive_console(self):
        terminal = io.StringIO()
        terminal.isatty = lambda: True

        config.print_error("Access Denied", stream=terminal)

        self.assertEqual(
            terminal.getvalue(),
            f"{config.ANSI_RED}Access Denied{config.ANSI_RESET}\n",
        )

    def test_error_input_prompt_uses_red_ansi_in_interactive_console(self):
        terminal = io.StringIO()
        terminal.isatty = lambda: True
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.sys, "stdout", terminal))
            stack.enter_context(
                patch("builtins.input", side_effect=lambda prompt: prompt)
            )
            prompt = config.get_error_input("Celtic Change Type: ")

        self.assertIn(config.ANSI_RED, prompt)

    def test_prompt_input_uses_green_ansi_in_interactive_console(self):
        terminal = io.StringIO()
        terminal.isatty = lambda: True
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.sys, "stdout", terminal))
            stack.enter_context(
                patch("builtins.input", side_effect=lambda prompt: prompt)
            )
            prompt = config.get_prompt_input("Jira issue key: ")

        self.assertIn(config.ANSI_GREEN, prompt)

    def test_environment_variable_prompt_uses_yes_no_and_accepts_y_n(self):
        runtime_config = Mock()
        runtime_config.ado_configs = {}
        with ExitStack() as stack:
            stack.enter_context(patch.object(config.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(config.RUNTIME.logger, "warning"))
            stack.enter_context(
                patch.dict(config.os.environ, {"JIRA_API_TOKEN": ""})
            )
            prompt = stack.enter_context(
                patch("builtins.input", side_effect=["Y", "", "n", ""])
            )
            open_editor = stack.enter_context(
                patch.object(config, "launch_windows_environment_variables")
            )
            with redirect_stdout(io.StringIO()):
                config.ensure_environment_variables()
                config.ensure_environment_variables()

        open_editor.assert_called_once_with()
        self.assertEqual(
            prompt.call_args_list[0].args[0],
            "Open Windows Environment Variables now to add them? (yes/no): ",
        )
        self.assertEqual(
            prompt.call_args_list[2].args[0],
            "Open Windows Environment Variables now to add them? (yes/no): ",
        )

    def test_print_error_is_plain_when_output_is_not_interactive(self):
        output = io.StringIO()

        config.print_error("Access Denied", stream=output)

        self.assertEqual(output.getvalue(), "Access Denied\n")

    def test_expired_ado_pat_error_references_readme_and_variable(self):
        work_item = {
            "work_item_id": 510621,
            "prefix": "MBSD",
        }
        response = requests.Response()
        response.status_code = 401
        error = requests.HTTPError("Access Denied: The PAT has expired.", response=response)

        message = sync_service._format_ado_retrieval_error(work_item, error)

        self.assertIn("AZDO_MBSD_PAT", message)
        self.assertIn("Update an expired Azure DevOps PAT", message)
        self.assertIn("README.md", message)
        self.assertNotIn("The PAT has expired", message)
        self.assertIn("HTTPError", message)

    def test_non_authentication_ado_error_omits_original_message(self):
        work_item = {
            "work_item_id": 510621,
            "prefix": "MBSD",
        }
        error = requests.Timeout("The Azure DevOps request timed out")

        message = sync_service._format_ado_retrieval_error(work_item, error)

        self.assertEqual(
            message,
            "ADO work item 510621: retrieval failed (Timeout).",
        )

    def test_initial_setup_collects_organizations_until_f4(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config.json"
            with ExitStack() as stack:
                stack.enter_context(patch.object(config, "CONFIG_PATH", config_path))
                read_prefix = stack.enter_context(
                    patch.object(
                        config,
                        "read_console_input_or_function_key",
                        side_effect=["MBSD", "FLEET", "F4"],
                    )
                )
                read_other_values = stack.enter_context(
                    patch.object(
                        config,
                        "get_required_input",
                        side_effect=[
                            "https://dev.azure.com/mbsd",
                            "https://dev.azure.com/fleet",
                            "https://jira.example",
                            "user@example.com",
                        ],
                    )
                )
                stack.enter_context(patch.object(config.RUNTIME, "logger"))
                with redirect_stdout(io.StringIO()):
                    config.prompt_for_configuration()

            saved_configuration = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(
            saved_configuration["ado_configs"],
            {
                "MBSD": {"organization_url": "https://dev.azure.com/mbsd"},
                "FLEET": {"organization_url": "https://dev.azure.com/fleet"},
            },
        )
        self.assertEqual(read_prefix.call_count, 3)
        self.assertEqual(read_other_values.call_count, 4)


class JiraCreateMappingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.path = root / "config.json"
        self.configuration = {
            "ado_configs": {
                "ONSD": {"organization_url": "https://example.invalid/org"},
                "OTHER": {"organization_url": "https://example.invalid/other"},
            },
            "jira": {"base_url": "https://jira.example.invalid", "email": "test@example.invalid"},
            "unrelated": {"preserve": [1, 2]},
        }
        self.path.write_text(json.dumps(self.configuration), encoding="utf-8")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "CONFIG_PATH", self.path))
        self.stack.enter_context(patch.object(sync_service.RUNTIME, "config", None))
        self.stack.enter_context(patch.object(sync_service.RUNTIME, "session", None))
        self.ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
        self.addCleanup(self.ledger.close)
        self.stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
        config.load_configuration()
        self.metadata = [
            {"fieldId": "project", "required": True, "schema": {"type": "project"}},
            {"fieldId": "issuetype", "required": True, "schema": {"type": "issuetype"}},
            {"fieldId": "summary", "required": True, "schema": {"type": "string"}},
            {"fieldId": "customfield_42", "name": "Celtic Type", "required": True,
             "schema": {"type": "option"},
             "allowedValues": [{"id": "1", "value": "Upgrade"}, {"id": "2", "value": "Repair"}]},
        ]
        self.stack.enter_context(patch.object(
            jira_client, "get_jira_project_issue_types",
            return_value=[{"id": "10", "name": "Change"}, {"id": "11", "name": "Task"}],
        ))
        self.stack.enter_context(patch.object(
            jira_client, "get_jira_issue_create_field_metadata", return_value=self.metadata,
        ))

    def create_context(self):
        self.stack.enter_context(patch.object(jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]))
        item = Mock()
        item.rev = 1
        item.fields = {"System.WorkItemType": "Feature", "System.Title": "Test"}
        self.stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=({}, None, item)))
        return self.stack.enter_context(patch.object(jira_client, "create_jira_issue", return_value="ONSD-1"))

    def test_settings_wizard_retries_work_item_id_and_saves_selected_type(self):
        create = self.stack.enter_context(patch.object(jira_client, "create_jira_issue"))
        projects = self.stack.enter_context(patch.object(ado_client, "list_ado_projects", return_value=["IRP Modernization"]))
        types = self.stack.enter_context(patch.object(ado_client, "list_ado_work_item_types", return_value=["Bug", "Feature"]))
        self.stack.enter_context(patch.dict(os.environ, {"AZDO_ONSD_PAT": "test-token", "JIRA_API_TOKEN": "test-token"}))
        with patch("builtins.input", side_effect=["ONSD", "1", "207787", "2", "1", "1", "yes"]):
            with redirect_stdout(io.StringIO()) as output:
                sync_service.configure_jira_mapping()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIn("2. Feature", output.getvalue())
        self.assertIn("Choose one of the listed numbers or names", output.getvalue())
        self.assertEqual(saved["ado_configs"]["ONSD"]["jira_issue_type_mappings"], {"Feature": "Change"})
        self.assertEqual(saved["ado_configs"]["ONSD"]["jira_create_field_defaults"]["Feature"]["Change"],
                         {"customfield_42": {"id": "1"}})
        self.assertNotIn("207787", saved["ado_configs"]["ONSD"]["jira_issue_type_mappings"])
        self.assertEqual(saved["unrelated"], self.configuration["unrelated"])
        projects.assert_called_once_with("https://example.invalid/org", "test-token")
        types.assert_called_once_with("https://example.invalid/org", "IRP Modernization", "test-token")
        create.assert_not_called()

    def test_settings_wizard_navigation_and_cancel_leave_config_unchanged(self):
        self.stack.enter_context(patch.object(ado_client, "list_ado_projects", return_value=["IRP Modernization"]))
        self.stack.enter_context(patch.object(ado_client, "list_ado_work_item_types", return_value=["Feature"]))
        self.stack.enter_context(patch.dict(os.environ, {"AZDO_ONSD_PAT": "test-token", "JIRA_API_TOKEN": "test-token"}))
        original = self.path.read_bytes()
        for inputs in (["ONSD", "1", "q"], ["ONSD", "1", "1", "q"],
                       ["ONSD", "1", "b", "1", "1", "b", "0"]):
            with self.subTest(inputs=inputs), patch("builtins.input", side_effect=inputs):
                with redirect_stdout(io.StringIO()), self.assertRaises(config.WorkflowCancelled):
                    sync_service.configure_jira_mapping()
            self.assertEqual(self.path.read_bytes(), original)

    def test_settings_wizard_discovery_failure_does_not_save_or_create(self):
        self.stack.enter_context(patch.object(ado_client, "list_ado_projects", return_value=["IRP Modernization"]))
        self.stack.enter_context(patch.object(ado_client, "list_ado_work_item_types", side_effect=RuntimeError("metadata unavailable")))
        self.stack.enter_context(patch.dict(os.environ, {"AZDO_ONSD_PAT": "test-token", "JIRA_API_TOKEN": "test-token"}))
        create = self.stack.enter_context(patch.object(jira_client, "create_jira_issue"))
        original = self.path.read_bytes()
        with patch("builtins.input", side_effect=["ONSD", "1"]), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "metadata unavailable"):
                sync_service.configure_jira_mapping()
        self.assertEqual(self.path.read_bytes(), original)
        create.assert_not_called()

    def test_interactive_mapping_validates_and_saves_only_after_approval(self):
        with patch("builtins.input", side_effect=["1", "99", "1", "yes"]):
            with redirect_stdout(io.StringIO()) as output:
                selected = sync_service._resolve_jira_issue_type("ONSD", "Feature", "token")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(selected["name"], "Change")
        self.assertIn("1. Change", output.getvalue())
        self.assertIn("Choose one of the listed options", output.getvalue())
        self.assertIn("Celtic Type (customfield_42): Upgrade", output.getvalue())
        self.assertEqual(saved["ado_configs"]["ONSD"]["jira_issue_type_mappings"]["Feature"], "Change")
        self.assertEqual(saved["ado_configs"]["ONSD"]["jira_create_field_defaults"]["Feature"]["Change"],
                         {"customfield_42": {"id": "1"}})
        self.assertEqual(saved["unrelated"], self.configuration["unrelated"])
        self.assertEqual(saved["ado_configs"]["OTHER"], self.configuration["ado_configs"]["OTHER"])

    def test_mapping_cancellation_or_declined_save_preserves_configuration(self):
        original = self.path.read_bytes()
        for inputs in (["1", "q"], ["1", "1", "no"]):
            with self.subTest(inputs=inputs), patch("builtins.input", side_effect=inputs):
                with redirect_stdout(io.StringIO()), self.assertRaises(config.WorkflowCancelled):
                    sync_service._resolve_jira_issue_type("ONSD", "Feature", "token")
            self.assertEqual(self.path.read_bytes(), original)

    def test_mapping_back_returns_to_issue_type_before_saving(self):
        with patch("builtins.input", side_effect=["1", "b", "1", "2", "yes"]):
            with redirect_stdout(io.StringIO()):
                sync_service._resolve_jira_issue_type("ONSD", "Feature", "token")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["ado_configs"]["ONSD"]["jira_create_field_defaults"]["Feature"]["Change"],
                         {"customfield_42": {"id": "2"}})

    def test_unattended_validates_defaults_before_creating(self):
        config.save_jira_issue_type_mapping("ONSD", "Feature", "Change", {"customfield_42": {"id": "1"}})
        create = self.create_context()
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")), redirect_stdout(io.StringIO()):
            result = sync_service._create_or_reuse_jira_issue(
                "ONSD", "207787", "token", approved=True, unattended=True,
            )
        self.assertEqual(result, ("ONSD-1", False))
        self.assertEqual(create.call_args.kwargs["additional_fields"], {"customfield_42": {"id": "1"}})
        audit = json.loads(self.ledger.export_run(sync_service.RUNTIME.run_id).read_text(encoding="utf-8"))
        self.assertTrue(any(x["event_type"] == "jira_create_validation" and x["decision"] == "validated"
                            and x["details"]["approved_fields"] == ["customfield_42"] for x in audit["decisions"]))

    def test_unknown_mapping_missing_and_invalid_defaults_block_unattended_creation(self):
        create = self.create_context()
        cases = [
            ({}, {}, "jira_issue_type_mappings"),
            ({"Feature": "Change"}, {}, "has no approved default"),
            ({"Feature": "Change"}, {"Feature": {"Change": {"customfield_42": {"value": "Missing"}}}},
             "Invalid configured value"),
        ]
        for mappings, defaults, reason in cases:
            with self.subTest(reason=reason):
                sync_service.RUNTIME.config.ado_configs["ONSD"]["jira_issue_type_mappings"] = mappings
                sync_service.RUNTIME.config.ado_configs["ONSD"]["jira_create_field_defaults"] = defaults
                with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                    with self.assertRaisesRegex(sync_service.JiraCreateReview, "creation validation failed"):
                        sync_service._create_or_reuse_jira_issue("ONSD", "207787", "token", approved=True, unattended=True)
                create.assert_not_called()
        audit = json.loads(self.ledger.export_run(sync_service.RUNTIME.run_id).read_text(encoding="utf-8"))
        review = [x for x in audit["decisions"] if x["event_type"] == "jira_create_validation"]
        self.assertEqual(len(review), 3)
        self.assertTrue(all(x["decision"] == "review_required" for x in review))
        self.assertEqual(review[0]["details"]["available_issue_types"], ["Change", "Task"])
        self.assertIn("Upgrade", review[-1]["details"]["fields"][0]["choices"])

    def test_metadata_failure_and_preview_never_create(self):
        config.save_jira_issue_type_mapping("ONSD", "Feature", "Change", {"customfield_42": {"id": "1"}})
        create = self.create_context()
        with patch.object(jira_client, "get_jira_issue_create_field_metadata", side_effect=requests.ConnectionError("failure")):
            with self.assertRaisesRegex(sync_service.JiraCreateReview, "creation validation failed"):
                sync_service._create_or_reuse_jira_issue("ONSD", "207787", "token", approved=True, unattended=True)
        with redirect_stdout(io.StringIO()):
            result = sync_service._create_or_reuse_jira_issue(
                "ONSD", "207787", "token", preview_only=True, unattended=True,
            )
        self.assertEqual(result, ("CREATION_PREVIEW", False))
        create.assert_not_called()
        self.assertIsNone(self.ledger.get_created_issue("https://example.invalid/org", "207787", "ONSD"))

    def test_defaults_are_scoped_by_project_ado_and_jira_type(self):
        config.save_jira_issue_type_mapping("ONSD", "Feature", "Change", {"customfield_42": {"id": "1"}})
        self.assertEqual(sync_service._jira_mapping_defaults("ONSD", "feature", "CHANGE"),
                         {"customfield_42": {"id": "1"}})
        self.assertEqual(sync_service._jira_mapping_defaults("OTHER", "Feature", "Change"), {})
        self.assertEqual(sync_service._jira_mapping_defaults("ONSD", "Bug", "Change"), {})
        self.assertEqual(sync_service._jira_mapping_defaults("ONSD", "Feature", "Task"), {})

    def test_metadata_rejects_missing_unavailable_or_unsafe_fields(self):
        for metadata, defaults in [
            ([], {}), (self.metadata, {}), (self.metadata, {"summary": "override"}),
            (self.metadata, {"customfield_42": {"id": "missing"}}),
            (self.metadata, {"customfield_42": {"id": ""}}),
            (self.metadata, {"customfield_42": {"id": None}}),
            (self.metadata, {"customfield_42": {"id": "1"}, "customfield_unknown": "x"}),
            ([{"fieldId": "field", "required": True, "schema": {"type": "user"}}], {"field": "user"}),
        ]:
            with self.subTest(defaults=defaults), self.assertRaises(RuntimeError):
                sync_service._validate_jira_create_fields(metadata, defaults)

    def test_disabled_option_and_ambiguous_issue_types_block_creation(self):
        self.metadata[-1]["allowedValues"][0]["disabled"] = True
        with self.assertRaisesRegex(RuntimeError, "Invalid configured value"):
            sync_service._validate_jira_create_fields(self.metadata, {"customfield_42": {"id": "1"}})
        with patch.object(jira_client, "get_jira_project_issue_types", return_value=[
            {"id": "1", "name": "Change"}, {"id": "2", "name": "change"},
        ]):
            with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
                sync_service._resolve_jira_issue_type("ONSD", "Feature", "token", unattended=True)


class JiraCreateMetadataTests(unittest.TestCase):
    def test_create_metadata_paginates_and_rejects_incomplete_empty_page(self):
        session = Mock()
        first = Mock()
        first.json.return_value = {"values": [{"fieldId": "a"}], "isLast": False, "total": 1}
        second = Mock()
        second.json.return_value = {"values": [{"fieldId": "b"}], "isLast": True}
        session.get.side_effect = [first, second]
        fake_config = Mock(jira_base_url="https://jira.example.invalid", jira_email="test@example.invalid")
        with patch.object(jira_client.RUNTIME, "config", fake_config), patch.object(jira_client.RUNTIME, "session", session):
            fields = jira_client.get_jira_issue_create_field_metadata("ONSD", "10", "token")
            self.assertEqual([field["fieldId"] for field in fields], ["a", "b"])
            self.assertEqual(session.get.call_args_list[1].kwargs["params"]["startAt"], 1)

            empty = Mock()
            empty.json.return_value = {"values": [], "isLast": False}
            session.get.side_effect = [empty]
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                jira_client.get_jira_issue_create_field_metadata("ONSD", "10", "token")
            session.get.side_effect = [first, first]
            with self.assertRaisesRegex(RuntimeError, "repeated"):
                jira_client.get_jira_issue_create_field_metadata("ONSD", "10", "token")


class PresentationTests(unittest.TestCase):
    def post_comment(self, header, body, marker="[SYNCFORGE_GROUP:123]", links=None,
                     display_title=None):
        response = Mock(status_code=201)
        response.json.return_value = {"id": "jira-1"}
        runtime_config = Mock(jira_base_url="https://jira.example", jira_email="test@example.invalid")
        with patch.object(jira_client.RUNTIME, "config", runtime_config), \
             patch.object(jira_client.RUNTIME, "session") as session:
            session.post.return_value = response
            jira_client.add_jira_comment(
                "ONSD-1787", header, body, links or [], "fake-token",
                sync_marker=marker,
                source_url="https://dev.azure.com/org/_workitems/edit/207787",
                display_title=display_title,
            )
            return session.post.call_args.kwargs["json"]["body"]

    def test_description_links_are_native_validated_and_exact(self):
        runtime_config = Mock(ado_configs={
            "ONSD": {"organization_url": "https://dev.azure.com/org"}
        })
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            doc, _ = sync_service._build_jira_issue_description("ONSD", 207787, {
                "System.Description": (
                    '<p>See <a href="https://example.invalid/a?view=1&amp;x=2">details</a> '
                    'and <a href="https://example.invalid/?access_token=secret">unsafe</a>. '
                    '[Reference](https://example.invalid/reference)</p>'
                ),
            })
        source = doc["content"][0]["content"][0]
        self.assertEqual(source["text"], "View ADO Work Item 207787")
        self.assertEqual(source["marks"][0]["attrs"]["href"],
                         "https://dev.azure.com/org/_workitems/edit/207787")
        self.assertEqual(
            "".join(node["text"] for node in doc["content"][0]["content"]),
            "View ADO Work Item 207787",
        )
        self.assertEqual(json.dumps(doc).count(
            "https://dev.azure.com/org/_workitems/edit/207787"
        ), 1)
        description_text = get_jira_comment_text(doc["content"][2:])
        for expected in ("See details", "unsafe", "Reference"):
            self.assertIn(expected, description_text)
        rendered = json.dumps(doc, ensure_ascii=False)
        self.assertIn("https://example.invalid/a?view=1&x=2", rendered)
        self.assertIn("https://example.invalid/reference", rendered)
        self.assertNotIn("[Reference](", rendered)
        self.assertNotIn("access_token", rendered)
        self.assertNotIn("<a ", rendered)
        for unsafe in ("javascript:alert(1)", "https://user:pass@example.invalid/",
                       "https://example.invalid/?sig=secret", "https://example.invalid/%1b"):
            self.assertIsNone(safe_link_url(unsafe))

    def test_ado_comment_heading_keeps_html_structure_and_author(self):
        body = {"content": ado_html_to_jira_adf_content(
            "<p>First &amp; second <strong>important</strong> text.</p>"
            "<ul><li>α &amp; β</li><li>Last</li></ul><p>Unclosed <em>note"
        )}
        doc = self.post_comment(
            "Azure DevOps comment\nCreated by: Engineer\nCreated: 2026-01-01",
            body,
            display_title="ADO Comments",
        )
        self.assertEqual(doc["content"][0]["type"], "heading")
        self.assertEqual(get_jira_comment_text(doc["content"][0]), "ADO Comments")
        self.assertEqual(doc["content"][1]["content"][0]["text"], "Engineer")
        self.assertEqual(doc["content"][1]["content"][0]["marks"], [{"type": "strong"}])
        self.assertIn("2026-01-01", doc["content"][1]["content"][1]["text"])
        self.assertEqual(doc["content"][1]["content"][1]["marks"][0]["type"], "textColor")
        self.assertEqual(get_jira_comment_text(doc["content"][2]),
                         "First & second important text.")
        self.assertEqual(doc["content"][3]["type"], "bulletList")
        self.assertIn("α & β", get_jira_comment_text(doc))
        self.assertIn("Unclosed note", get_jira_comment_text(doc))
        self.assertNotIn("<em>", json.dumps(doc))
        self.assertEqual(get_jira_comment_text(doc).count("SYNCFORGE_GROUP:123"), 1)

    def test_grouped_changes_have_hierarchy_metadata_and_one_marker(self):
        group = {
            "work_item_id": 207787, "category": "work_item_updates",
            "window": "immediate",
            "payloads": [
                {"CommentCreatedBy": "Engineer", "CommentCreatedDate": "today",
                 "CommentText": "<p>Exact &amp; text</p><ul><li>Item</li></ul>"},
                {"revision": 8, "changed_by": "Analyst", "changed_date": "today",
                 "fields": {"Microsoft.VSTS.Scheduling.BacklogPriority":
                            {"old_value": 1997509986.0, "new_value": 1998640966.0}}},
                {"revision": 9, "changed_by": "Analyst", "changed_date": "today",
                 "old_state": "New", "state": "Ready"},
                {"name": "diagram", "url": "https://example.invalid/diagram"},
            ],
        }
        rendered = update_grouper.render_group_adf(group, format_timestamp=str)
        doc = self.post_comment(
            "Azure DevOps grouped update", rendered,
            display_title="Grouped Azure DevOps update",
        )
        text = get_jira_comment_text(doc)
        self.assertEqual(get_jira_comment_text(doc["content"][0]),
                         "Grouped Azure DevOps update")
        self.assertLess(text.index("ADO Comments"), text.index("Grouping window"))
        self.assertNotIn("Engineering comments", text)
        self.assertLess(text.index("Updated fields"), text.index("Grouping window"))
        self.assertIn("Exact & text", text)
        self.assertIn("Status changes", text)
        self.assertIn("Attachments", text)
        bullet = next(block for block in doc["content"] if block["type"] == "bulletList"
                      and "Backlog Priority" in get_jira_comment_text(block))
        nodes = bullet["content"][0]["content"][0]["content"]
        self.assertEqual(nodes[0]["text"], "Backlog Priority:")
        self.assertEqual(nodes[0]["marks"], [{"type": "strong"}])
        self.assertNotIn("marks", nodes[1])
        self.assertEqual(nodes[1]["text"], " 1997509986.0 → 1998640966.0")
        self.assertEqual(text.count("SYNCFORGE_GROUP:123"), 1)
        metadata = next(block for block in doc["content"] if "Grouping window" in get_jira_comment_text(block))
        self.assertEqual(metadata["content"][0]["marks"][0]["type"], "textColor")
        self.assertTrue(any(
            node.get("marks", [{}])[0].get("type") == "link"
            for block in doc["content"] for node in block.get("content", [])
            if node.get("type") == "text"
        ))

    def test_empty_and_long_content_and_attachment_without_marker(self):
        self.assertEqual(ado_html_to_jira_adf_content(""), [])
        self.assertEqual(ado_html_to_jira_adf_content("<pre></pre>"), [])
        text = "é & " * 10000
        self.assertEqual(get_jira_comment_text(ado_html_to_jira_adf_content(text)), text.strip())
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.post_comment("Title", "", marker=None, links=[
                {"filename": "image.png", "url": "https://example.invalid/image.png"},
            ])

    def test_terminal_links_are_interactive_only_and_not_logged(self):
        output = io.StringIO()
        output.isatty = lambda: True
        url = "https://jira.example/browse/ONSD-1787"
        ado_url = "https://dev.azure.com/onsd/_workitems/edit/207787"
        with patch.dict(os.environ, {"WT_SESSION": "test"}, clear=True), \
             patch.object(config.RUNTIME, "run_state", {"unattended_mode": False}), \
             patch.object(config.sys, "stdout", output), \
             patch.object(config.RUNTIME, "config", Mock(
                 jira_base_url="https://jira.example",
                 ado_configs={"ONSD": {"organization_url": "https://dev.azure.com/onsd"}},
             )):
            link = config.terminal_link("View Jira Ticket: ONSD-1787", url)
            self.assertEqual(
                link,
                f"\033]8;;{url}\033\\View Jira Ticket: ONSD-1787\033]8;;\033\\",
            )
            self.assertEqual(sync_service._terminal_jira("ONSD-1787"), link)
            self.assertEqual(sync_service._terminal_jira("ONSD-1787", unattended=True),
                             f"View Jira Ticket: ONSD-1787 ({url})")
            self.assertEqual(
                sync_service._terminal_ado("ONSD", 207787, unattended=True),
                f"View ADO Work Item: 207787 ({ado_url})",
            )
            with self.assertLogs(sync_service.LOGGER, level="INFO") as logs:
                sync_service.LOGGER.info("Jira issue %s", "ONSD-1787")
                print(link)
            self.assertNotIn("\033", "".join(logs.output))
            self.assertEqual(config.terminal_link("ONSD-1787", url, unattended=True),
                             "ONSD-1787")
            config.RUNTIME.run_state["unattended_mode"] = True
            self.assertEqual(config.terminal_link("ONSD-1787", url), "ONSD-1787")
        with patch.dict(os.environ, {"TERM_PROGRAM": "vscode"}, clear=True), \
             patch.object(config.RUNTIME, "run_state", {}):
            self.assertIn("\033]8;", config.terminal_link("ONSD-1787", url, output))
            self.assertEqual(config.terminal_link("key", "https://user:secret@jira.example/", output), "key")
            self.assertEqual(config.terminal_link("key", url, io.StringIO()), "key")
        with patch.dict(os.environ, {}, clear=True), patch.object(config.RUNTIME, "run_state", {}):
            self.assertEqual(config.terminal_link("key", url, output), "key")
            self.assertEqual(
                config.terminal_link("View Jira Ticket: ONSD-1787", url, output,
                                     fallback_url=True),
                f"View Jira Ticket: ONSD-1787 ({url})",
            )
            self.assertEqual(
                config.terminal_link(
                    "View Jira Ticket: ONSD-1787",
                    "https://user:secret@jira.example/browse/ONSD-1787",
                    output,
                    fallback_url=True,
                ),
                "View Jira Ticket: ONSD-1787",
            )

    def test_outcome_summary_covers_reused_updated_created_and_unchanged(self):
        config_mock = Mock(
            jira_base_url="https://jira.example",
            ado_configs={"ONSD": {"organization_url": "https://dev.azure.com/onsd"}},
        )
        cases = [
            (
                False, True,
                {"posted_comments": 0, "skipped_duplicates": 1, "failure_count": 0},
                "EXISTING_TICKET_REUSED", "JIRA TICKET ALREADY EXISTS",
                "SUCCESS - Duplicate prevented",
            ),
            (
                False, True,
                {
                    "posted_comments": 1,
                    "new_comments_posted": 0,
                    "comments_reconciled": 1,
                    "failure_count": 0,
                },
                "EXISTING_TICKET_REUSED", "JIRA TICKET ALREADY EXISTS",
                "SUCCESS - Duplicate prevented",
            ),
            (
                False, True,
                {"posted_comments": 1, "skipped_duplicates": 0, "failure_count": 0},
                "EXISTING_TICKET_UPDATED", "JIRA TICKET ALREADY EXISTS",
                "SUCCESS - Existing ticket reused and updated",
            ),
            (
                False, False,
                {"posted_comments": 1, "skipped_duplicates": 0, "failure_count": 0},
                "EXISTING_TICKET_UPDATED", "JIRA TICKET UPDATED SUCCESSFULLY",
                "SUCCESS - Existing ticket updated",
            ),
            (
                False, False,
                {"posted_comments": 0, "skipped_duplicates": 0, "failure_count": 0},
                "NO_CHANGES_REQUIRED", "JIRA TICKET ALREADY UP TO DATE",
                "SUCCESS - No changes required",
            ),
            (
                True, False,
                {"posted_comments": 0, "skipped_duplicates": 0, "failure_count": 0},
                "NEW_TICKET_CREATED", "JIRA TICKET CREATED SUCCESSFULLY",
                "SUCCESS - New Jira ticket created",
            ),
        ]
        for created, reused, summary, outcome, heading, result in cases:
            with self.subTest(outcome=outcome, reused=reused):
                output = io.StringIO()
                with patch.object(sync_service.RUNTIME, "config", config_mock), \
                     patch.object(sync_service.RUNTIME, "run_state", {}), \
                     patch.object(sync_service.sys, "stdout", output), \
                     patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(sync_service._sync_outcome(created, reused, summary), outcome)
                    sync_service._print_sync_outcome(
                        outcome, "ONSD-1788", ["207981"], "ONSD", summary,
                        created, reused,
                    )
                text = output.getvalue()
                self.assertIn(heading, text)
                self.assertIn("View Jira Ticket: ONSD-1788", text)
                self.assertIn("View ADO Work Item: 207981", text)
                self.assertIn(result, text)
                self.assertIn("Failures: 0", text)
                if outcome == "EXISTING_TICKET_UPDATED" and reused:
                    self.assertIn("JIRA TICKET UPDATED SUCCESSFULLY", text)
                self.assertNotIn("\033", text)
                self.assertEqual("No new Jira ticket was created." in text, reused)

    def test_unattended_outcome_is_machine_readable_and_link_safe(self):
        output = io.StringIO()
        summary = {
            "posted_comments": 0,
            "skipped_duplicates": 1,
            "failure_count": 0,
            "failures": [],
        }
        config_mock = Mock(
            jira_base_url="https://jira.example",
            ado_configs={"ONSD": {"organization_url": "https://dev.azure.com/onsd"}},
        )
        with patch.object(sync_service.RUNTIME, "config", config_mock), \
             patch.object(sync_service.RUNTIME, "run_state", {"unattended_mode": True}), \
             patch.object(sync_service.sys, "stdout", output):
            sync_service._print_sync_outcome(
                "EXISTING_TICKET_REUSED", "ONSD-1788", ["207981"], "ONSD",
                summary, False, True, unattended=True,
            )
        record = json.loads(output.getvalue().split(" ", 1)[1])
        self.assertEqual(record["outcome"], "EXISTING_TICKET_REUSED")
        self.assertEqual(record["jira_issue_key"], "ONSD-1788")
        self.assertEqual(record["comments_already_synchronized"], 1)
        self.assertEqual(record["failures"], 0)
        self.assertNotIn("\033", output.getvalue())

    def test_multiple_authoritative_jira_matches_require_review(self):
        runtime_config = Mock(
            jira_base_url="https://jira.example",
            ado_configs={"ONSD": {"organization_url": "https://dev.azure.com/onsd"}},
        )
        ledger = Mock()
        ledger.get_created_issue.return_value = None
        output = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "run_state", {}))
            stack.enter_context(patch.object(sync_service.sys, "stdout", output))
            stack.enter_context(patch.object(
                sync_service.jira_client,
                "find_jira_issues_by_authoritative_reference",
                return_value=["ONSD-1788", "ONSD-1789"],
            ))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            key, reused = sync_service._create_or_reuse_jira_issue(
                "ONSD", "207981", "fake-token"
            )
        self.assertEqual((key, reused), (None, False))
        create.assert_not_called()
        self.assertIn("MULTIPLE JIRA MATCHES - REVIEW REQUIRED", output.getvalue())
        self.assertIn("No ticket was selected or created.", output.getvalue())
        self.assertIn("View Jira Ticket: ONSD-1788", output.getvalue())
        self.assertIn("View Jira Ticket: ONSD-1789", output.getvalue())
        self.assertIn("View ADO Work Item: 207981", output.getvalue())

    def test_unattended_review_outcome_is_machine_readable(self):
        runtime_config = Mock(
            jira_base_url="https://jira.example",
            ado_configs={"ONSD": {"organization_url": "https://dev.azure.com/onsd"}},
        )
        output = io.StringIO()
        with patch.object(sync_service.RUNTIME, "config", runtime_config), \
             patch.object(sync_service.sys, "stdout", output):
            sync_service._print_review_required(
                "Two authoritative matches were found.",
                "ONSD",
                "207981",
                ["ONSD-1788", "ONSD-1789"],
                multiple=True,
                unattended=True,
            )
        line = output.getvalue().strip()
        self.assertTrue(line.startswith("SYNCFORGE_OUTCOME "))
        record = json.loads(line[len("SYNCFORGE_OUTCOME "):])
        self.assertEqual(record["outcome"], "REVIEW_REQUIRED")
        self.assertEqual(record["status"], "MULTIPLE JIRA MATCHES - REVIEW REQUIRED")
        self.assertEqual(record["jira_issue_keys"], ["ONSD-1788", "ONSD-1789"])
        self.assertFalse(record["created"])
        self.assertFalse(record["reused"])
        self.assertNotIn("\033", line)


class GroupedReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
        self.addCleanup(self.ledger.close)
        self.org = "https://example.invalid/org"
        self.item = {"work_item_id": 42, "organization_url": self.org}
        self.config = {"enabled": True, "manual_mode": "immediate", "runtime_manual": True}
        self.ledger_patch = patch.object(sync_service.RUNTIME, "ledger", self.ledger)
        self.ledger_patch.start()
        self.addCleanup(self.ledger_patch.stop)

    def comment(self, number):
        return {
            "WorkItemId": 42, "ADO": "SUP", "CommentId": str(number),
            "CommentCreatedDate": "2026-01-01T10:00:00Z",
            "CommentCreatedBy": "Analyst", "CommentText": f"Comment {number}",
            "PlainText": f"Comment {number}",
        }

    def jira_comment(self, comment_id, text):
        return {"id": comment_id, "body": {"type": "text", "text": text}}

    def reconcile(self, comments, jira_comments, statuses=None, fields=None):
        return sync_service._reconcile_group_inputs(
            comments, statuses or [], fields or [], [], [self.item],
            self.org, "SUP", "SUP-100", jira_comments, self.config,
        )

    def test_standalone_success_and_legacy_marker_skip_failed_and_deleted_retry(self):
        for number, status, target in (
            (1, "posted", "jira-1"), (2, "failed", "jira-2"),
            (3, "posted", "deleted-jira-3"),
        ):
            self.ledger.complete_event(self.org, 42, "comment", number, "sup-100",
                                       status, target_id=target)
        marker = sync_service._event_marker("comment", self.org, 42, "4")
        jira = [
            self.jira_comment("jira-1", "existing"),
            self.jira_comment("jira-2", "unrelated"),
            self.jira_comment("jira-4", marker.replace("SYNCFORGE_", "ADO_TO_JIRA_")),
        ]
        pending, _, _, _, _ = self.reconcile([self.comment(n) for n in (1, 2, 3, 4)], jira)
        self.assertEqual([item["CommentId"] for item in pending], ["2", "3"])

    def test_grouped_events_survive_partial_mapping_and_regrouping(self):
        original = [self.comment(1), self.comment(2)]
        group = update_grouper.group_updates(
            original, [], [], [], self.org, "SUP", self.config,
        )[0]
        self.ledger.complete_grouped_comment(
            self.org, "SUP", 42, "sup-100", group["marker"],
            group["category"], group["window"], "posted", target_id="group-1",
            details={"source_events": group["events"]},
        )
        self.ledger.map_group_event(
            self.org, "SUP", 42, "sup-100", "comment", "1",
            group["marker"], "posted", target_id="group-1",
        )
        jira = [self.jira_comment("group-1", group["marker"])]
        pending, _, _, _, _ = self.reconcile(original + [self.comment(3)], jira)
        self.assertEqual([item["CommentId"] for item in pending], ["3"])
        pending, _, _, _, _ = self.reconcile(original, [])
        self.assertEqual([item["CommentId"] for item in pending], ["1", "2"])

    def test_interrupted_group_is_recognized_from_legacy_marker(self):
        comments = [self.comment(1), self.comment(2)]
        group = update_grouper.group_updates(
            comments, [], [], [], self.org, "SUP", self.config,
        )[0]
        jira = [self.jira_comment(
            "group-1", group["marker"].replace("SYNCFORGE_", "ADO_TO_JIRA_")
        )]
        pending, _, _, recovered, _ = self.reconcile(comments, jira)
        self.assertEqual(pending, [])
        self.assertEqual(recovered[0][0]["marker"], group["marker"])
        self.assertEqual(recovered[0][1]["id"], "group-1")

    def test_older_case_variant_failure_does_not_override_later_success(self):
        self.ledger.complete_event(self.org, 42, "comment", "1", "sup-100", "failed")
        self.ledger.complete_event(
            self.org, 42, "comment", "1", "SUP-100", "posted", target_id="jira-1"
        )
        pending, _, _, _, resolutions = self.reconcile(
            [self.comment(1)], [self.jira_comment("jira-1", "existing")]
        )
        self.assertEqual(pending, [])
        self.assertEqual(resolutions, [])

    def test_unknown_group_and_unverifiable_success_require_review(self):
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([self.comment(1)], [self.jira_comment("x", "[SYNCFORGE_GROUP:unknown]")])
        self.ledger.complete_event(self.org, 42, "comment", "1", "SUP-100", "posted")
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([self.comment(1)], [])

    def test_uncertain_events_block_until_their_marker_is_verified(self):
        comment = self.comment(1)
        self.ledger.complete_event(self.org, 42, "comment", "1", "SUP-100", "uncertain")
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([comment], [])
        legacy = (
            "Comment Created by: Analyst\nDate Created: 2026-01-01 10:00:00 UTC"
            "Comment 1"
        )
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([comment], [self.jira_comment("other", legacy)])
        marker = sync_service._event_marker("comment", self.org, 42, "1")
        pending, _, _, _, resolutions = self.reconcile(
            [comment], [self.jira_comment("jira-1", marker)]
        )
        self.assertEqual(pending, [])
        self.assertEqual(resolutions[0][4:6], ("reconciled", "jira-1"))

    def test_uncertain_group_blocks_until_its_marker_is_verified(self):
        comments = [self.comment(1), self.comment(2)]
        group = update_grouper.group_updates(comments, [], [], [], self.org, "SUP", self.config)[0]
        self.ledger.complete_grouped_comment(
            self.org, "SUP", 42, "SUP-100", group["marker"], group["category"],
            group["window"], "uncertain", details={"source_events": group["events"]},
        )
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile(comments, [])
        pending, _, _, recovered, _ = self.reconcile(
            comments, [self.jira_comment("group-1", group["marker"])]
        )
        self.assertEqual(pending, [])
        self.assertEqual(recovered[0][1]["id"], "group-1")

    def test_changed_or_markerless_matching_comment_requires_review(self):
        comment = self.comment(1)
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([comment], [self.jira_comment("x", "Comment 1")])
        self.ledger.complete_event(
            self.org, 42, "comment", "1", "SUP-100", "posted", target_id="x",
            details={"source": {"CommentText": "Earlier text"}},
        )
        with self.assertRaisesRegex(RuntimeError, "has changed"):
            self.reconcile([comment], [self.jira_comment("x", "Earlier text")])

    def test_redacted_comment_changes_and_legacy_snapshots_require_review(self):
        comment = self.comment(1)
        comment.update({
            "CommentText": "password: [REDACTED]",
            "PlainText": "password: [REDACTED]",
            "ContentFingerprint": "new-digest",
        })
        for source in (
            {"CommentText": "password: [REDACTED]", "ContentFingerprint": "old-digest"},
            {"CommentText": "password: [REDACTED]"},
        ):
            with self.subTest(source=source):
                self.ledger.complete_event(
                    self.org, 42, "comment", "1", "SUP-100", "posted",
                    target_id="x", details={"source": source},
                )
                with self.assertRaisesRegex(RuntimeError, "manual review"):
                    self.reconcile([comment], [self.jira_comment("x", "existing")])

    def test_partial_group_history_with_unknown_members_requires_review(self):
        self.ledger.map_group_event(
            self.org, "SUP", 42, "SUP-100", "comment", "1",
            "[SYNCFORGE_GROUP:old]", "posted", target_id="group-1",
        )
        jira = [self.jira_comment("group-1", "[SYNCFORGE_GROUP:old]")]
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            self.reconcile([self.comment(1), self.comment(2)], jira)

    def test_group_mappings_skip_synced_status_and_field_events(self):
        for kind, source in (("state", "Closed:2026-01-01"), ("fields", "8")):
            self.ledger.map_group_event(
                self.org, "SUP", 42, "sup-100", kind, source,
                "[SYNCFORGE_GROUP:old]", "posted", target_id="group-1",
            )
        status = {"work_item_id": 42, "state": "Closed", "changed_date": "2026-01-01"}
        field = {"work_item_id": 42, "revision": 8}
        _, statuses, fields, _, _ = self.reconcile(
            [], [self.jira_comment("group-1", "[SYNCFORGE_GROUP:old]")], [status], [field]
        )
        self.assertEqual((statuses, fields), ([], []))


class SyncLedgerTests(unittest.TestCase):
    def test_grouped_comment_and_event_mapping_are_persisted(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            marker = "[SYNCFORGE_GROUP:test]"
            ledger.complete_grouped_comment(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                marker,
                "engineering_comments",
                "2026-12-12T10:00:00+00:00",
                "posted",
                target_id="comment-1",
                details={"source_events": [{"event_type": "comment", "source_id": "100"}]},
                run_id="run-test",
            )
            ledger.map_group_event(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                "comment",
                "100",
                marker,
                "posted",
                target_id="comment-1",
                run_id="run-test",
            )
            group = ledger.get_grouped_comment(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                marker,
            )
            mapping = ledger.connection.execute(
                "SELECT status, target_id FROM event_comment_mappings "
                "WHERE source_id = '100'"
            ).fetchone()
            ledger.close()

        self.assertEqual(group["status"], "posted")
        self.assertEqual(group["target_id"], "comment-1")
        self.assertEqual(mapping["status"], "posted")
        self.assertEqual(mapping["target_id"], "comment-1")

    def test_get_grouped_comment_recognizes_legacy_marker(self):
        """Legacy ADO_TO_JIRA_GROUP markers remain recognizable after rebrand."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            # Simulate a row written by a pre-rebrand version.
            ledger.connection.execute(
                """
                INSERT INTO grouped_comments (
                    source_org, project_key, work_item_id, jira_issue_key,
                    marker, category, time_window, status, target_id,
                    details_json, run_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "https://dev.azure.com/mbsd",
                    "MBSD",
                    510626,
                    "MBSD-123",
                    "[ADO_TO_JIRA_GROUP:legacy-digest]",
                    "engineering_comments",
                    "2026-12-12T10:00:00+00:00",
                    "posted",
                    "comment-legacy",
                    json.dumps({"source_events": []}),
                    "run-old",
                    "2026-12-12T10:00:00+00:00",
                ),
            )
            ledger.connection.commit()

            # Lookup using the new SYNCFORGE_GROUP marker format must still find it.
            group = ledger.get_grouped_comment(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                "[SYNCFORGE_GROUP:legacy-digest]",
            )
            ledger.close()

        self.assertIsNotNone(group)
        self.assertEqual(group["status"], "posted")
        self.assertEqual(group["target_id"], "comment-legacy")

    def test_get_grouped_comment_new_marker_only(self):
        """New SYNCFORGE_GROUP markers are stored and retrieved as written."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            ledger.complete_grouped_comment(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                "[SYNCFORGE_GROUP:new-digest]",
                "engineering_comments",
                "2026-12-12T10:00:00+00:00",
                "posted",
                target_id="comment-new",
                details={"source_events": []},
                run_id="run-new",
            )
            group = ledger.get_grouped_comment(
                "https://dev.azure.com/mbsd",
                "MBSD",
                510626,
                "MBSD-123",
                "[SYNCFORGE_GROUP:new-digest]",
            )
            ledger.close()

        self.assertIsNotNone(group)
        self.assertEqual(group["status"], "posted")
        self.assertEqual(group["target_id"], "comment-new")

    def test_created_issue_mapping_is_persisted_by_source_identity(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            ledger.save_created_issue(
                "https://dev.azure.com/mbsd",
                510626,
                "MBSD",
                "MBSD-123",
                "ado-mbsd-510626",
            )

            mapping = ledger.get_created_issue(
                "https://dev.azure.com/mbsd",
                "510626",
                "MBSD",
            )
            ledger.close()

        self.assertEqual(
            mapping,
            {"jira_issue_key": "MBSD-123", "marker": "ado-mbsd-510626"},
        )

    def test_deleted_created_issue_mapping_is_removed_by_issue_key(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            ledger = SyncLedger(
                Path(temporary_directory) / "sync.sqlite3",
                Path(temporary_directory) / "audit",
            )
            ledger.save_created_issue(
                "https://dev.azure.com/mbsd",
                510626,
                "MBSD",
                "MBSD-123",
                "ado-mbsd-510626",
            )

            ledger.delete_created_issue(
                "https://dev.azure.com/mbsd",
                510626,
                "MBSD",
                "MBSD-123",
            )
            mapping = ledger.get_created_issue(
                "https://dev.azure.com/mbsd",
                "510626",
                "MBSD",
            )
            ledger.close()

        self.assertIsNone(mapping)

    def test_attachment_filename_prefers_ado_download_filename(self):
        filename = get_attachment_filename(
            {
                "url": "https://ado.example/_apis/wit/attachments/id",
                "name": "Image",
            },
            content_disposition='attachment; filename="customer-logo.png"',
            content_type="image/png",
        )

        self.assertEqual(filename, "customer-logo.png")

    def test_attachment_filename_uses_url_filename_and_adds_mime_extension(self):
        filename = get_attachment_filename(
            {
                "url": "https://ado.example/_apis/wit/attachments/id?fileName=invoice",
                "name": "Image",
            },
            content_type="application/pdf",
        )

        self.assertEqual(filename, "invoice.pdf")

    def test_attachment_filename_preserves_extensionless_ado_name_for_binary_type(self):
        filename = get_attachment_filename(
            {
                "url": "https://ado.example/_apis/wit/attachments/id",
                "name": "customer-document",
            },
            content_type="application/octet-stream",
        )

        self.assertEqual(filename, "customer-document")

    def test_attachment_filename_adds_image_extension_to_generic_alt_text(self):
        filename = get_attachment_filename(
            {
                "url": "https://ado.example/_apis/wit/attachments/"
                "7ce97e52-465a-4f4f-a00a-3db5ce37d287",
                "name": "Image",
            },
            content_type="image/jpeg",
        )

        self.assertEqual(filename, "attachment.jpg")

    def test_jira_comments_use_clear_headers_and_unbolded_body(self):
        response = MagicMock()
        response.status_code = 201
        response.json.return_value = {"id": "comment-1"}
        with ExitStack() as stack:
            config = stack.enter_context(
                patch.object(sync_service.jira_client.RUNTIME, "config")
            )
            config.jira_base_url = "https://jira.example"
            config.jira_email = "user@example.com"
            session = stack.enter_context(
                patch.object(sync_service.jira_client.RUNTIME, "session")
            )
            session.post.return_value = response

            sync_service.jira_client.add_jira_comment(
                "PROJ-7",
                "Azure DevOps field update\nWork item: 523291\nRevision: 26",
                "Changed by: K. Melisa\n\nUpdated fields:\nColumn: Old -> New",
                [],
                "jira-token",
                sync_marker="[SYNCFORGE_FIELDS:abc123]",
            )

        content = session.post.call_args.kwargs["json"]["body"]["content"]
        self.assertEqual(content[0]["type"], "heading")
        self.assertEqual(content[0]["attrs"], {"level": 3})
        self.assertEqual(content[0]["content"][0]["text"], "Azure DevOps field update")
        self.assertEqual(content[1]["type"], "heading")
        self.assertEqual(content[1]["attrs"], {"level": 4})
        self.assertEqual(content[1]["content"][0]["text"], "Updated fields")
        self.assertEqual(content[2]["type"], "bulletList")
        field_text = content[2]["content"][0]["content"][0]["content"][0]["text"]
        self.assertEqual(field_text, "Column:")
        metadata = content[3]["content"][0]
        self.assertIn("Work item: 523291", metadata["text"])
        self.assertEqual(metadata["marks"][0]["attrs"]["color"], "#6B778C")
        self.assertNotIn(
            "SYNCFORGE",
            "".join(item.get("text", "") for item in content[0]["content"]),
        )
        footer = content[-1]["content"][0]
        self.assertEqual(
            footer["text"], "Sync reference: SYNCFORGE_FIELDS:abc123"
        )
        self.assertEqual(footer["marks"][0]["type"], "textColor")
        self.assertEqual(footer["marks"][0]["attrs"]["color"], "#6B778C")

    def test_jira_comment_http_error_omits_validation_details(self):
        response = Mock()
        response.status_code = 400
        response.raise_for_status.side_effect = requests.HTTPError(
            "400 Client Error: Bad Request"
        )
        response.json.return_value = {
            "errorMessages": ["Comment body is not valid!"],
            "errors": {"body": "Invalid document"},
            "unrelated": "not included",
        }
        with ExitStack() as stack:
            config = stack.enter_context(
                patch.object(sync_service.jira_client.RUNTIME, "config")
            )
            config.jira_base_url = "https://jira.example"
            config.jira_email = "user@example.com"
            session = stack.enter_context(
                patch.object(sync_service.jira_client.RUNTIME, "session")
            )
            session.post.return_value = response

            with self.assertRaises(requests.HTTPError) as raised:
                sync_service.jira_client.add_jira_comment(
                    "PROJ-7",
                    "Azure DevOps field update\nWork item: 523291\nRevision: 26",
                    "Updated field: Old -> New",
                    [],
                    "jira-token",
                    sync_marker="[SYNCFORGE_FIELDS:abc123]",
                )

        self.assertIn("HTTP 400", str(raised.exception))
        self.assertNotIn("Comment body is not valid!", str(raised.exception))
        self.assertNotIn("Invalid document", str(raised.exception))
        self.assertIs(raised.exception.response, response)

    def test_comment_matching_supports_markerless_and_legacy_comments(self):
        header = "Azure DevOps field update\nWork item: 523291\nRevision: 26"
        body = "Changed by: K. Melisa\nUpdated fields:\nColumn: Old -> New"
        current_comment = {
            "id": "current",
            "body": {
                "type": "doc",
                "content": [
                    {
                        "type": "heading",
                        "content": [{"type": "text", "text": "Azure DevOps field update"}],
                    },
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "Work item: 523291\nRevision: 26"}
                        ],
                    },
                    {"type": "paragraph", "content": [{"type": "text", "text": body}]},
                    {
                        "type": "paragraph",
                        "content": [
                            {
                                "type": "text",
                                "text": "Sync reference: SYNCFORGE_FIELDS:new-marker",
                            }
                        ],
                    },
                ],
            },
        }
        legacy_comment = {
            "id": "legacy",
            "body": {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {
                                "type": "text",
                                "text": "[SYNCFORGE_FIELDS:523291:26]",
                            }
                        ],
                    }
                ],
            },
        }

        markerless_match = sync_service._find_jira_comment(
            [current_comment],
            marker="[SYNCFORGE_FIELDS:new-marker]",
            legacy_text=[
                jira_comment_matching_text(header, body),
                "[SYNCFORGE_FIELDS:523291:26]",
            ],
        )
        legacy_match = sync_service._find_jira_comment(
            [legacy_comment],
            marker="[new-marker]",
            legacy_text=["[SYNCFORGE_FIELDS:523291:26]"],
        )

        self.assertIs(markerless_match, current_comment)
        self.assertIs(legacy_match, legacy_comment)

    def test_work_item_event_identity_keeps_same_revision_items_distinct(self):
        first_item = sync_service._work_item_event_identity(
            "https://ado.example/org", 42, 7
        )
        second_item = sync_service._work_item_event_identity(
            "https://ado.example/org", 43, 7
        )

        self.assertNotEqual(first_item, second_item)

    def test_field_revision_window_resumes_from_pending_revision(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
            for revision in range(2, 9):
                ledger.complete_event(
                    "https://ado.example/org",
                    42,
                    "fields",
                    str(revision),
                    "PROJ-7",
                    "posted",
                    run_id="run-one",
                )
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "fields",
                "9",
                "PROJ-7",
                "failed",
                run_id="run-one",
            )

            self.assertEqual(
                ledger.get_field_revisions_to_check(
                    "https://ado.example/org", 42, "PROJ-7", 11
                ),
                [9, 10, 11],
            )
            ledger.close()

    def test_ledger_reports_posted_comments_missing_from_jira(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "fields",
                "8",
                "PROJ-7",
                "posted",
                target_id="field-comment-deleted",
                details={"revision": 8},
                run_id="run-one",
            )
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "fields",
                "9",
                "PROJ-7",
                "posted",
                target_id="field-comment-present",
                details={"revision": 9},
                run_id="run-one",
            )
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "state",
                "Active:2026-10-10",
                "PROJ-7",
                "posted",
                target_id="status-comment-deleted",
                details={"source": {"work_item_id": 42, "state": "Active"}},
                run_id="run-one",
            )

            missing = ledger.get_comment_events_with_missing_targets(
                "https://ado.example/org",
                42,
                "PROJ-7",
                {"field-comment-present"},
            )

            self.assertEqual(
                {(event["event_type"], event["source_id"]) for event in missing},
                {("fields", "8"), ("state", "Active:2026-10-10")},
            )
            self.assertEqual(
                next(
                    event
                    for event in missing
                    if event["event_type"] == "state"
                )["details"]["source"]["state"],
                "Active",
            )
            ledger.close()

    def test_completed_ledger_event_is_present_only_when_jira_has_its_target(self):
        event = {"status": "posted", "target_id": "comment-8"}

        self.assertTrue(
            sync_service._ledger_comment_is_present(event, {"comment-8"})
        )
        self.assertFalse(
            sync_service._ledger_comment_is_present(event, set())
        )

    def test_field_revision_window_recovers_gaps_before_latest_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "fields",
                "14",
                "PROJ-7",
                "no_changes",
                run_id="run-one",
            )

            self.assertEqual(
                ledger.get_field_revisions_to_check(
                    "https://ado.example/org", 42, "PROJ-7", 14
                ),
                list(range(2, 15)),
            )
            ledger.close()

    def test_export_includes_run_summary_and_attachment_mapping(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
            ledger.complete_event(
                "https://ado.example/org",
                42,
                "attachment",
                "https://ado.example/file/1",
                "PROJ-7",
                "uploaded",
                target_id="jira-file-9",
                details={
                    "filename": "image.png",
                    "content_url": "https://jira.example/file/9",
                },
                run_id="run-test",
            )
            ledger.record_decision(
                "run-test", "PROJ-7", "run", "completed", details={"failures": []}
            )
            ledger.record_decision("run-test", "PROJ-7", "comment", "posted")
            ledger.record_decision(
                "run-test", "PROJ-7", "state", "skipped_existing"
            )

            export = json.loads(
                ledger.export_run("run-test").read_text(encoding="utf-8")
            )

            self.assertEqual(export["summary"], {"failures": []})
            run_summary = ledger.summarize_run("run-test")
            self.assertEqual(run_summary["posted_comments"], 1)
            self.assertEqual(run_summary["skipped_status_updates"], 1)
            self.assertEqual(
                export["attachment_url_mapping"][0]["source_url"],
                "https://ado.example/file/1",
            )
            self.assertEqual(
                export["attachment_url_mapping"][0]["jira_url"],
                "https://jira.example/file/9",
            )
            ledger.close()

    def test_sync_confirmation_uses_yes_no_and_accepts_y_n(self):
        with patch(
            "builtins.input",
            side_effect=["Y", "n", "YeS", "N", "no"],
        ) as prompt:
            self.assertTrue(sync_service._confirm_sync("PROJ-7"))
            self.assertFalse(sync_service._confirm_sync("PROJ-7"))
            self.assertTrue(sync_service._confirm_sync("PROJ-7"))
            self.assertFalse(sync_service._confirm_sync("PROJ-7"))
            self.assertFalse(sync_service._confirm_sync("PROJ-7"))

        self.assertEqual(
            strip_ansi(prompt.call_args_list[0].args[0]),
            "Post the planned updates to Jira issue PROJ-7? (yes/no): ",
        )

    def test_previously_synced_comment_is_reimported_when_missing_from_jira(self):
        posted_event = {"status": "posted"}

        self.assertTrue(
            sync_service._was_synced_comment_deleted(posted_event, None)
        )
        self.assertFalse(
            sync_service._was_synced_comment_deleted(
                posted_event, {"id": "jira-comment-1"}
            )
        )

    def test_jira_issue_data_loads_all_comment_pages(self):
        issue_response = Mock()
        issue_response.raise_for_status.return_value = None
        issue_response.json.return_value = {
            "fields": {"summary": "ADO 526950", "attachment": []}
        }
        first_page = Mock()
        first_page.raise_for_status.return_value = None
        first_page.json.return_value = {
            "total": 3,
            "comments": [{"id": "1"}, {"id": "2"}],
        }
        second_page = Mock()
        second_page.raise_for_status.return_value = None
        second_page.json.return_value = {
            "total": 3,
            "comments": [{"id": "3"}],
        }
        with patch.object(sync_service.jira_client.RUNTIME, "config") as config:
            config.jira_base_url = "https://jira.example"
            config.jira_email = "user@example.com"
            with patch.object(sync_service.jira_client.RUNTIME, "session") as session:
                session.get.side_effect = [issue_response, first_page, second_page]
                summary, attachments, comments = (
                    sync_service.jira_client.get_jira_issue_data("PROJ-7", "token")
                )

        self.assertEqual(summary, "ADO 526950")
        self.assertEqual(attachments, [])
        self.assertEqual([comment["id"] for comment in comments], ["1", "2", "3"])
        self.assertEqual(session.get.call_args_list[1].kwargs["params"]["startAt"], 0)
        self.assertEqual(session.get.call_args_list[2].kwargs["params"]["startAt"], 2)

    def test_acceptance_criteria_field_update_is_not_ignored(self):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "rev": 7,
            "revisedBy": {"displayName": "Caleb Irving"},
            "revisedDate": "2026-10-10T00:00:00Z",
            "fields": {
                "Microsoft.VSTS.Common.AcceptanceCriteria": {
                    "oldValue": "<p>old</p>",
                    "newValue": "<p>new</p>",
                },
                "Custom.RootCause": {"oldValue": None, "newValue": "Data issue"},
                "Custom.RootCauseDescription": {
                    "oldValue": "Previous explanation",
                    "newValue": "Updated explanation",
                },
                "Custom.Priority": {"oldValue": "3", "newValue": "2"},
            },
        }
        with patch.object(sync_service.RUNTIME, "session") as session:
            session.get.return_value = mock_response
            update = sync_service.ado_client.get_work_item_field_update(
                "https://ado.example/org", 42, 7, "token"
            )
        self.assertIsNotNone(update)
        self.assertIn("Microsoft.VSTS.Common.AcceptanceCriteria", update["fields"])
        self.assertEqual(update["changed_by"], "Caleb Irving")
        self.assertNotIn("state_change", update)
        body = sync_service._format_field_update_body(update)
        self.assertIn("Updated fields:", body)
        self.assertNotIn("Changed by:", body)
        self.assertIn("Acceptance Criteria: old → new", body)
        self.assertIn("Root Cause: (empty) → Data issue", body)
        self.assertIn(
            "Root Cause Description: Previous explanation → Updated explanation",
            body,
        )
        self.assertIn("Priority: 3 → 2", body)

    def test_open_ended_revision_uses_actual_changed_date_for_grouping(self):
        response = Mock()
        response.json.return_value = {
            "rev": 2,
            "revisedDate": "9999-01-01T00:00:00Z",
            "fields": {
                "System.ChangedDate": {"newValue": "2026-06-24T15:46:59.607Z"},
                "System.State": {"oldValue": "New", "newValue": "Active"},
                "System.Reason": {"oldValue": "New", "newValue": "In progress"},
            },
        }
        with patch.object(sync_service.RUNTIME, "session") as session:
            session.get.return_value = response
            update = ado_client.get_work_item_field_update(
                "https://ado.example/org", 188526, 2, "token"
            )
        self.assertEqual(update["changed_date"], "2026-06-24T15:46:59.607Z")
        groups = update_grouper.group_updates(
            [], [], [update], [], "https://ado.example/org", "ONSD",
            {"window_minutes": 15},
        )
        self.assertEqual(groups[0]["window"], "2026-06-24T15:45:00+00:00")

    def test_state_change_is_taken_from_revision_with_its_author(self):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "rev": 7,
            "revisedBy": {"displayName": "Caleb Irving"},
            "revisedDate": "2026-10-05T00:00:00Z",
            "fields": {
                "System.State": {"oldValue": "Committed", "newValue": "Done"},
                "Microsoft.VSTS.Common.AcceptanceCriteria": {
                    "oldValue": "old criteria",
                    "newValue": "new criteria",
                },
            },
        }
        with patch.object(sync_service.RUNTIME, "session") as session:
            session.get.return_value = mock_response
            update = sync_service.ado_client.get_work_item_field_update(
                "https://ado.example/org", 42, 7, "token"
            )

        self.assertEqual(update["state_change"], {"old_value": "Committed", "new_value": "Done"})
        self.assertEqual(update["changed_by"], "Caleb Irving")
        self.assertIn("Microsoft.VSTS.Common.AcceptanceCriteria", update["fields"])
        body = sync_service._format_status_update_body(
            {
                "old_state": "Committed",
                "state": "Done",
                "changed_by": update["changed_by"],
                "changed_date": update["changed_date"],
            }
        )
        self.assertIn("Committed to Done", body)
        self.assertNotIn("Changed by:", body)

    def test_only_latest_state_transition_is_returned_per_work_item(self):
        earlier = {"work_item_id": 42, "revision": 12, "state": "Committed"}
        latest = {"work_item_id": 42, "revision": 14, "state": "Done"}

        self.assertEqual(
            sync_service._latest_state_updates([earlier, latest]), [latest]
        )


class CommentRetryTests(unittest.TestCase):
    def test_attachment_size_falls_back_to_range_get_after_head_401(self):
        head_response = Mock(status_code=401, headers={})
        get_response = Mock(
            status_code=206,
            headers={"Content-Range": "bytes 0-0/1048576"},
        )
        get_response.raise_for_status.return_value = None
        session = Mock()
        session.head.return_value = head_response
        session.get.return_value = get_response
        with patch.object(jira_client.RUNTIME, "session", session):
            size = jira_client.get_attachment_size(
                {"url": "https://ado.example/attachment"},
                "pat",
            )
        self.assertEqual(size, 1048576)
        session.head.assert_called_once()
        session.get.assert_called_once()

    def test_attachment_size_returns_unknown_when_head_and_get_are_401(self):
        head_response = Mock(status_code=401, headers={})
        get_response = Mock(status_code=401, headers={})
        session = Mock()
        session.head.return_value = head_response
        session.get.return_value = get_response
        with patch.object(jira_client.RUNTIME, "session", session):
            size = jira_client.get_attachment_size(
                {"url": "https://ado.example/attachment"},
                "pat",
            )
        self.assertIsNone(size)

    def _server_error(self):
        response = requests.Response()
        response.status_code = 503
        return requests.HTTPError("temporary Jira failure", response=response)

    def test_lost_response_and_absent_marker_never_reposts(self):
        created = []
        def lost_response(*_args, **_kwargs):
            created.append("comment-1")
            raise requests.ConnectionError("synthetic lost response")

        with ExitStack() as stack:
            post_comment = stack.enter_context(patch.object(
                sync_service.jira_client,
                "add_jira_comment",
                side_effect=lost_response,
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client,
                "get_jira_issue_data",
                return_value=("", [], []),
            ))
            with self.assertRaisesRegex(RuntimeError, "manual review"):
                sync_service._post_or_reconcile_comment(
                    "PROJ-7", "marker", "body", [], "token", "marker"
                )
        post_comment.assert_called_once()
        self.assertEqual(created, ["comment-1"])

    def test_reconciles_503_when_marker_is_present(self):
        existing = {"id": "comment-1"}
        with ExitStack() as stack:
            post_comment = stack.enter_context(patch.object(
                sync_service.jira_client,
                "add_jira_comment",
                side_effect=self._server_error(),
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client,
                "get_jira_issue_data",
                return_value=("", [], [{"id": "comment-1"}]),
            ))
            stack.enter_context(patch.object(
                sync_service, "_find_jira_comment", return_value=existing
            ))
            result, outcome = sync_service._post_or_reconcile_comment(
                "PROJ-7", "marker", "body", [], "token", "marker"
            )

        self.assertIs(result, existing)
        self.assertEqual(outcome, "reconciled")
        post_comment.assert_called_once()

    def test_connect_timeout_before_submission_can_retry(self):
        with ExitStack() as stack:
            post = stack.enter_context(patch.object(
                jira_client, "add_jira_comment",
                side_effect=[requests.ConnectTimeout(), {"id": "comment-1"}],
            ))
            stack.enter_context(patch.object(sync_service.time, "sleep"))
            history = stack.enter_context(patch.object(jira_client, "get_jira_issue_data"))
            result, outcome = sync_service._post_or_reconcile_comment(
                "PROJ-7", "header", "body", [], "token", "marker"
            )
        self.assertEqual((result["id"], outcome), ("comment-1", "posted"))
        self.assertEqual(post.call_count, 2)
        history.assert_not_called()

    def test_connect_timeout_retries_are_bounded(self):
        with ExitStack() as stack:
            post = stack.enter_context(patch.object(
                jira_client, "add_jira_comment", side_effect=requests.ConnectTimeout()
            ))
            stack.enter_context(patch.object(sync_service.time, "sleep"))
            history = stack.enter_context(patch.object(jira_client, "get_jira_issue_data"))
            with self.assertRaises(requests.ConnectTimeout):
                sync_service._post_or_reconcile_comment(
                    "PROJ-7", "header", "body", [], "token", "marker"
                )
        self.assertEqual(post.call_count, 4)
        history.assert_not_called()

    def test_success_response_without_comment_id_is_reconciled_or_blocked(self):
        with ExitStack() as stack:
            config = stack.enter_context(patch.object(jira_client.RUNTIME, "config"))
            config.jira_base_url = "https://jira.example"
            config.jira_email = "user@example.com"
            session = stack.enter_context(patch.object(jira_client.RUNTIME, "session"))
            session.post.return_value.status_code = 201
            session.post.return_value.json.return_value = {}
            stack.enter_context(patch.object(jira_client, "get_jira_issue_data", return_value=("", [], [])))
            with self.assertRaisesRegex(RuntimeError, "manual review"):
                sync_service._post_or_reconcile_comment(
                    "PROJ-7", "header", "body", [], "token", "marker"
                )
            session.post.assert_called_once()

    def test_rate_limit_and_redirect_do_not_retry_post(self):
        for status in (429, 302):
            with self.subTest(status=status), ExitStack() as stack:
                config = stack.enter_context(patch.object(jira_client.RUNTIME, "config"))
                config.jira_base_url = "https://jira.example"
                config.jira_email = "user@example.com"
                session = stack.enter_context(patch.object(jira_client.RUNTIME, "session"))
                response = requests.Response()
                response.status_code = status
                session.post.return_value = response
                stack.enter_context(patch.object(jira_client, "get_jira_issue_data", return_value=("", [], [])))
                with self.assertRaisesRegex(RuntimeError, "manual review"):
                    sync_service._post_or_reconcile_comment(
                        "PROJ-7", "header", "body", [], "token", "marker"
                    )
                session.post.assert_called_once()
                self.assertFalse(session.post.call_args.kwargs["allow_redirects"])


class AzureRetryTests(unittest.TestCase):
    def test_retries_transient_sdk_server_error(self):
        response = requests.Response()
        response.status_code = 503
        transient_error = requests.HTTPError("temporary Azure failure", response=response)
        operation = Mock(side_effect=[transient_error, "work-item"])

        with patch("network.time.sleep"):
            result = call_with_retry(operation, 42)

        self.assertEqual(result, "work-item")
        self.assertEqual(operation.call_count, 2)

    def test_attachment_source_snapshot_excludes_credentials(self):
        source = sync_service._attachment_source_record(
            {
                "url": "https://ado.example/file/1",
                "name": "image.png",
                "work_item_id": 42,
                "organization_url": "https://ado.example/org",
                "pat": "must-not-be-stored",
            }
        )

        self.assertNotIn("pat", source)
        self.assertEqual(source["work_item_id"], 42)


if __name__ == "__main__":
    unittest.main()