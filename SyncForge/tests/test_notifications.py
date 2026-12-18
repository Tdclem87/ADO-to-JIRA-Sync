import os
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from notification import (
    format_failure_message,
    has_delivered_notification,
    mark_notification_delivered,
    redact_sensitive,
    retry_file_notification,
    send_failure_notification,
    send_message,
    smtp_diagnostics,
    validate_notification_config,
)


class MockSMTP:
    def __init__(self, *args, **kwargs):
        self.sent = []

    def ehlo(self):
        return 250

    def starttls(self, context=None):
        return 220

    def auth(self, mechanism, function):
        return 235

    def send_message(self, message):
        self.sent.append(message)

    def quit(self):
        return 221

    def close(self):
        return None


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tempdir.name) / "config.json"
        self.notification = {
            "enabled": True,
            "provider": "microsoft365_smtp",
            "recipient": "tclements@i3verticals.com",
            "sender": "tclements@i3verticals.com",
            "smtp": {
                "host": "smtp.office365.com",
                "port": 587,
                "starttls": True,
                "authentication": "oauth2",
            },
            "failure_only": True,
        }

    def tearDown(self):
        self.tempdir.cleanup()

    def test_success_and_disabled_notifications_are_silent(self):
        disabled = dict(self.notification)
        disabled["enabled"] = False
        result = send_failure_notification(
            disabled,
            "run-1",
            "2026-12-15T00:00:00Z",
            "Success",
            [],
            config_path=self.config_path,
        )
        self.assertEqual("disabled", result["status"])

    def test_duplicate_run_id_is_suppressed(self):
        mark_notification_delivered(self.config_path, "run-2", "smtp_accepted")
        self.assertTrue(has_delivered_notification(self.config_path, "run-2"))
        result = send_failure_notification(
            self.notification,
            "run-2",
            "2026-12-15T00:00:00Z",
            "Failure",
            ["Failure"],
            config_path=self.config_path,
            smtp_factory=MockSMTP,
            environment={},
        )
        self.assertEqual("duplicate_suppressed", result["status"])

    def test_successful_delivery_is_recorded(self):
        with patch(
            "notification.acquire_oauth_token",
            return_value=("token", None),
        ):
            result = send_failure_notification(
                self.notification,
                "run-3",
                "2026-12-15T00:00:00Z",
                "Failure",
                ["API failed"],
                work_items=["123"],
                jira_keys=["ONSD-123"],
                audit_path="C:\\temp\\audit.json",
                config_path=self.config_path,
                smtp_factory=MockSMTP,
            )
        self.assertEqual("accepted", result["status"])
        self.assertTrue(has_delivered_notification(self.config_path, "run-3"))

    def test_authentication_rejection_is_not_marked_delivered(self):
        class RejectedSMTP(MockSMTP):
            def auth(self, mechanism, function):
                import smtplib
                raise smtplib.SMTPAuthenticationError(535, b"rejected")

        with patch(
            "notification.acquire_oauth_token",
            return_value=("token", None),
        ):
            result = send_message(
                self.notification,
                format_failure_message(
                    self.notification,
                    "run-4",
                    "2026-12-15T00:00:00Z",
                    "Auth",
                    ["Unauthorized"],
                ),
                retries=0,
                smtp_factory=RejectedSMTP,
            )
        self.assertEqual("authentication_rejected", result["status"])
        self.assertFalse(has_delivered_notification(self.config_path, "run-4"))

    def test_smtp_timeout_is_reported(self):
        class TimeoutSMTP(MockSMTP):
            def ehlo(self):
                raise TimeoutError("timed out")

        result = send_message(
            self.notification,
            format_failure_message(
                self.notification,
                "run-5",
                "2026-12-15T00:00:00Z",
                "Timeout",
                ["SMTP timeout"],
            ),
            retries=1,
            smtp_factory=TimeoutSMTP,
            environment={},
        )
        self.assertEqual("delivery_failed", result["status"])
        self.assertEqual(2, result["attempt"])

    def test_credentials_are_redacted_from_email_body(self):
        message = format_failure_message(
            self.notification,
            "run-6",
            "2026-12-15T00:00:00Z",
            "Failure",
            ["Authorization: Bearer secret-token"],
        )
        body = message.get_content()
        self.assertNotIn("secret-token", body)
        self.assertIn("[REDACTED]", body)

    def test_redaction_removes_bearer_tokens_and_authorization_headers(self):
        redacted = redact_sensitive(
            "Authorization: Bearer abc123; Bearer xyz.123"
        )
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("xyz.123", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_failure_message_groups_items_and_keys(self):
        message = format_failure_message(
            self.notification,
            "0123456789abcdef0123456789abcdef",
            "2026-12-15T00:00:00Z",
            "Incomplete discovery",
            ["First failure", "Second failure"],
            work_items=["101", "102"],
            jira_keys=["MBSD-1", "ONSD-2"],
            audit_path="C:\\audit\\run.json",
        )
        body = message.get_content()
        self.assertIn("Run ID: 0123456789abcdef0123456789abcdef", body)
        self.assertIn("101, 102", body)
        self.assertIn("MBSD-1, ONSD-2", body)
        self.assertIn("2 failure(s)", body)
        self.assertIn("Queue discovery did not complete", body)
        self.assertNotIn("First failure", body)
        self.assertNotIn("Second failure", body)

    def test_failure_message_omits_untrusted_sensitive_content(self):
        secret = "4111 1111 1111 1111"
        with self.assertLogs("syncforge", level="WARNING"):
            message = format_failure_message(
                self.notification,
                f"run-{secret}",
                secret,
                f"failure {secret}",
                [f"Account {secret}; password=synthetic-secret"],
                work_items=["101", f"account {secret}"],
                jira_keys=["PROJ-1", f"token={secret}"],
                audit_path=f"C:\\audit\\{secret}.json",
            )
        serialized = message["Subject"] + "\n" + message.get_content()
        self.assertNotIn(secret, serialized)
        self.assertNotIn("synthetic-secret", serialized)
        self.assertIn("Synchronization failure", serialized)
        self.assertIn("101", serialized)
        self.assertIn("PROJ-1", serialized)


class PowerAutomateNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.output = self.root / "incoming"
        self.output.mkdir()
        self.config_path = self.root / "config.json"
        self.run_id = "0123456789abcdef0123456789abcdef"
        self.config = {
            "enabled": True,
            "provider": "power_automate_file",
            "file": {"output_directory": str(self.output)},
            "failure_only": True,
        }

    def send(self, **kwargs):
        return send_failure_notification(
            self.config, self.run_id, "2026-12-16T12:00:00+00:00",
            "Incomplete discovery", ["Authorization: Bearer sensitive-token"],
            config_path=self.config_path, **kwargs,
        )

    def test_malformed_json_startup_failure_writes_one_alert(self):
        import cli
        import config
        from models import RUNTIME

        self.config_path.write_text(
            json.dumps({"notifications": self.config}, indent=2)[:-1]
            + ', "ado_configs": {',
            encoding="utf-8",
        )
        ledger = Mock()
        ledger.export_run.return_value = None

        with ExitStack() as stack:
            stack.enter_context(patch.object(RUNTIME, "config", None))
            stack.enter_context(patch.object(RUNTIME, "run_id", self.run_id))
            stack.enter_context(patch.object(
                RUNTIME,
                "run_state",
                {"started_at": "2026-12-16T12:00:00+00:00"},
            ))
            stack.enter_context(patch.object(RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(RUNTIME, "ledger", ledger))
            stack.enter_context(patch.object(config, "CONFIG_PATH", self.config_path))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "create_http_session", return_value=Mock()))
            stack.enter_context(patch.object(cli, "configure_logging"))
            stack.enter_context(patch.object(cli, "update_run_state"))
            stack.enter_context(redirect_stderr(StringIO()))
            exit_code = cli.main(["--automated"])

        self.assertEqual(exit_code, 1)
        files = list(self.output.iterdir())
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["run_id"], self.run_id)
        self.assertEqual(payload["failure_category"], "Configuration error")

    def test_fallback_uses_only_top_level_notifications(self):
        import config

        nested = {"enabled": False}
        cases = (
            ({"other": {"notifications": nested}, "notifications": self.config}, self.config),
            ({"other": {"notifications": self.config}, "notifications": nested}, nested),
            ({"other": [{"notifications": self.config}]}, {}),
        )
        for contents, expected in cases:
            with self.subTest(contents=contents):
                self.config_path.write_text(json.dumps(contents) + " invalid", encoding="utf-8")
                with patch.object(config, "CONFIG_PATH", self.config_path):
                    self.assertEqual(config.load_notification_config_fallback(), expected)

        self.config_path.write_text(
            '{"other": {"text": "}, [", "broken": }, '
            '"\\u006eotifications": ' + json.dumps(self.config) + "}",
            encoding="utf-8",
        )
        with patch.object(config, "CONFIG_PATH", self.config_path):
            self.assertEqual(config.load_notification_config_fallback(), self.config)

    def test_non_utf8_startup_failure_preserves_original_error(self):
        import cli
        import config
        from models import RUNTIME

        self.config_path.write_bytes(b"\xff")
        ledger = Mock()
        stderr = StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(RUNTIME, "config", None))
            stack.enter_context(patch.object(RUNTIME, "run_id", self.run_id))
            stack.enter_context(patch.object(RUNTIME, "run_state", {}))
            stack.enter_context(patch.object(RUNTIME, "session", Mock()))
            logger = stack.enter_context(patch.object(RUNTIME, "logger", Mock()))
            stack.enter_context(patch.object(config, "CONFIG_PATH", self.config_path))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "configure_logging"))
            state = stack.enter_context(patch.object(cli, "update_run_state"))
            stack.enter_context(redirect_stderr(stderr))
            self.assertEqual(cli.main(["--automated"]), 1)

        error = state.call_args.kwargs["error"]
        self.assertIn("UnicodeDecodeError", error)
        self.assertNotIn("invalid start byte", error)
        self.assertIn(error, stderr.getvalue())
        self.assertIsInstance(logger.exception.call_args.args[1], UnicodeDecodeError)
        logger.warning.assert_called_once()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_file_provider_writes_safe_versioned_payload_and_suppresses_duplicate(self):
        validate_notification_config(self.config)
        first = self.send(work_items=["208108"], jira_keys=["PROJ-123"])
        self.assertEqual(first["status"], "published")
        files = list(self.output.iterdir())
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(payload, {
            "schema_version": "1.0",
            "run_id": self.run_id,
            "timestamp": "2026-12-16T12:00:00+00:00",
            "status": "failed",
            "failure_category": "Incomplete discovery",
            "summary": "Queue discovery did not complete; review the audit and activity log.",
            "affected_work_items": ["208108"],
            "jira_issues": ["PROJ-123"],
            "recommended_action": "Review the activity log and audit file, correct the failing prerequisite, and rerun only after confirming no duplicate Jira writes occurred.",
            "audit_path": "",
        })
        self.assertNotIn("sensitive-token", json.dumps(payload))
        self.assertEqual(self.send()["status"], "duplicate_suppressed")
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_disabled_provider_creates_no_files(self):
        self.config["enabled"] = False
        self.assertEqual(self.send()["status"], "disabled")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_published_run_stays_suppressed_after_file_is_removed(self):
        self.assertEqual(self.send()["status"], "published")
        next(self.output.iterdir()).unlink()
        self.assertEqual(self.send()["status"], "duplicate_suppressed")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_identifiers_and_audit_have_safe_defaults(self):
        audit = self.root / "audit" / f"sync-{self.run_id}.json"
        with self.assertLogs("syncforge", level="WARNING"):
            result = self.send(
                work_items=["208108", "208108", "token=secret"],
                jira_keys=["PROJ-123", "Bearer secret", "PROJ-123"],
                audit_path=audit,
            )
        self.assertEqual(result["status"], "published")
        payload = json.loads(next(self.output.iterdir()).read_text(encoding="utf-8"))
        self.assertEqual(payload["affected_work_items"], ["208108"])
        self.assertEqual(payload["jira_issues"], ["PROJ-123"])
        self.assertEqual(payload["audit_path"], f"audit\\sync-{self.run_id}.json")
        self.assertNotIn("secret", json.dumps(payload))

    def test_invalid_run_id_or_timestamp_cannot_escape_directory(self):
        with self.assertRaises(ValueError):
            send_failure_notification(
                self.config, "..\\escape", "2026-12-16T12:00:00+00:00",
                "failure", [], config_path=self.config_path,
            )
        with self.assertRaises(ValueError):
            send_failure_notification(
                self.config, self.run_id, "2026-12-16T12:00:00",
                "failure", [], config_path=self.config_path,
            )
        self.assertEqual(list(self.output.iterdir()), [])

    def test_atomic_publication_stages_complete_file_outside_watched_folder(self):
        name = "rename" if os.name == "nt" else "link"
        publish = getattr(os, name)
        def verify_then_publish(source, destination):
            self.assertEqual(Path(source).parent, self.root)
            self.assertEqual(list(self.output.iterdir()), [])
            self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8"))["run_id"], self.run_id)
            return publish(source, destination)
        with patch(f"notification.os.{name}", side_effect=verify_then_publish) as operation:
            self.assertEqual(self.send()["status"], "published")
        operation.assert_called_once()
        self.assertEqual(len(list(self.output.iterdir())), 1)
        self.assertEqual(list(self.root.glob(".syncforge-alert-*.tmp")), [])

    def test_known_staging_failure_can_be_retried_without_sync(self):
        with patch("notification.tempfile.mkstemp", side_effect=PermissionError("sensitive")):
            result = self.send(work_items=["208108"])
        self.assertEqual(result, {"status": "write_failed", "error": "PermissionError"})
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "published")
        payload = json.loads(next(self.output.iterdir()).read_text(encoding="utf-8"))
        self.assertEqual(payload["affected_work_items"], ["208108"])
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "duplicate_suppressed")

    def test_missing_directory_is_retryable_and_new_path_can_be_used(self):
        self.config["file"]["output_directory"] = str(self.root / "missing")
        self.assertEqual(self.send()["error"], "OutputDirectoryUnavailable")
        self.config["file"]["output_directory"] = str(self.output)
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "published")

    def test_interrupted_publication_never_automatically_recreates_consumed_file(self):
        name = "rename" if os.name == "nt" else "link"
        publish = getattr(os, name)
        def publish_then_interrupt(source, destination):
            publish(source, destination)
            raise OSError("simulated interruption")
        with patch(f"notification.os.{name}", side_effect=publish_then_interrupt):
            self.assertEqual(self.send()["status"], "uncertain")
        next(self.output.iterdir()).unlink()
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "uncertain")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_interrupted_publication_with_matching_file_is_reconciled(self):
        name = "rename" if os.name == "nt" else "link"
        publish = getattr(os, name)
        def publish_then_interrupt(source, destination):
            publish(source, destination)
            raise OSError("simulated interruption")
        with patch(f"notification.os.{name}", side_effect=publish_then_interrupt):
            self.assertEqual(self.send()["status"], "uncertain")
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "duplicate_suppressed")

    def test_conflicting_existing_file_is_never_overwritten(self):
        target = self.output / f"syncforge-failure-{self.run_id}.json"
        target.write_text("existing", encoding="utf-8")
        self.assertEqual(self.send()["status"], "conflict")
        self.assertEqual(target.read_text(encoding="utf-8"), "existing")
        self.assertEqual(retry_file_notification(self.config, self.run_id, self.config_path)["status"], "conflict")

    def test_concurrent_claims_only_publish_once(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.send(), range(4)))
        self.assertEqual(sum(result["status"] == "published" for result in results), 1)
        self.assertTrue(all(result["status"] in {"published", "duplicate_suppressed", "uncertain"} for result in results))
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_retry_cli_does_not_run_sync_or_connect(self):
        import cli
        with patch("notification.tempfile.mkstemp", side_effect=PermissionError()):
            self.assertEqual(self.send()["status"], "write_failed")
        runtime = Mock(config=Mock(notifications=self.config, config_path=self.config_path))
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "RUNTIME", runtime))
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli, "configure_logging"))
            session = stack.enter_context(patch.object(cli, "create_http_session"))
            sync = stack.enter_context(patch.object(cli, "run_unattended_monitor"))
            stack.enter_context(redirect_stdout(StringIO()))
            self.assertEqual(cli.main(["--retry-file-notification", self.run_id]), 0)
        session.assert_not_called()
        sync.assert_not_called()
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_success_and_ordinary_review_candidates_do_not_notify(self):
        import cli
        runtime = Mock(
            config=Mock(notifications=self.config, config_path=self.config_path,
                        unattended={"allow_jira_writes": False}),
            run_id=self.run_id, run_state={}, session=Mock(),
        )
        for result in ({"failed": 0}, {"failed": 0, "review_required": 2}):
            with self.subTest(result=result), ExitStack() as stack:
                stack.enter_context(patch.object(cli, "RUNTIME", runtime))
                stack.enter_context(patch.object(cli, "load_configuration"))
                stack.enter_context(patch.object(cli, "configure_logging"))
                stack.enter_context(patch.object(cli, "update_run_state"))
                stack.enter_context(patch.object(cli, "SyncLedger"))
                stack.enter_context(patch.object(cli, "ExecutionLock"))
                stack.enter_context(patch.object(cli, "run_unattended_monitor", return_value=result))
                notify = stack.enter_context(patch.object(cli, "send_failure_notification"))
                self.assertEqual(cli.main(["--preview-only"]), 0)
                notify.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_failed_unattended_run_writes_one_alert_without_smtp(self):
        import cli
        runtime = Mock(
            config=Mock(notifications=self.config, config_path=self.config_path,
                        unattended={"allow_jira_writes": False}),
            run_id=self.run_id,
            run_state={"started_at": "2026-12-16T12:00:00+00:00"},
            session=Mock(),
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "RUNTIME", runtime))
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli, "configure_logging"))
            stack.enter_context(patch.object(cli, "update_run_state"))
            stack.enter_context(patch.object(cli, "SyncLedger"))
            stack.enter_context(patch.object(cli, "ExecutionLock"))
            stack.enter_context(patch.object(cli, "_notification_audit_path", return_value=None))
            stack.enter_context(patch.object(cli, "run_unattended_monitor", return_value={"failed": 1}))
            smtp = stack.enter_context(patch("notification.send_message"))
            stack.enter_context(redirect_stderr(StringIO()))
            self.assertEqual(cli.main(["--automated"]), 1)
            smtp.assert_not_called()
        payload = json.loads(next(self.output.iterdir()).read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["affected_work_items"], [])
        self.assertEqual(payload["jira_issues"], [])

    def test_guard_abort_finalizes_run_and_notifies_without_losing_partial_history(self):
        import cli
        import config
        from models import RUNTIME

        class GuardAbort(BaseException):
            pass

        for partial in (False, True):
            root = self.root / str(partial)
            root.mkdir()
            output = root / "incoming"
            output.mkdir()
            runtime_config = Mock(
                notifications={**self.config, "file": {"output_directory": str(output)}},
                config_path=root / "config.json",
                unattended={"allow_jira_writes": False},
            )
            audit_dir = root / "audit"
            state_path = root / "state.json"
            database_path = root / "ledger.sqlite3"

            def abort_monitor(**_kwargs):
                RUNTIME.ledger.record_decision(
                    run_id=self.run_id, jira_issue_key="UNATTENDED",
                    event_type="controlled_write", decision="started",
                    details={
                        "status": "started", "issues_created": [],
                        "comments_posted_or_reconciled": 0, "attachments_uploaded": 0,
                    },
                )
                if partial:
                    RUNTIME.ledger.complete_grouped_comment(
                        "https://example.invalid/org", "SUP", 101, "SUP-101",
                        "[SYNCFORGE_GROUP:test]", "engineering_comments", "immediate",
                        "posted", target_id="123", run_id=self.run_id,
                    )
                raise GuardAbort("Safety guard stopped the run")

            with self.subTest(partial=partial), ExitStack() as stack:
                stack.enter_context(patch.object(RUNTIME, "config", runtime_config))
                stack.enter_context(patch.object(RUNTIME, "run_id", self.run_id))
                stack.enter_context(patch.object(RUNTIME, "run_state", {}))
                stack.enter_context(patch.object(RUNTIME, "session", Mock()))
                stack.enter_context(patch.object(RUNTIME, "ledger", None))
                stack.enter_context(patch.object(config, "STATE_PATH", state_path))
                stack.enter_context(patch.object(cli, "LEDGER_PATH", database_path))
                stack.enter_context(patch.object(cli, "AUDIT_DIR", audit_dir))
                stack.enter_context(patch.object(cli, "load_configuration"))
                stack.enter_context(patch.object(cli, "configure_logging"))
                lock = stack.enter_context(patch.object(cli, "ExecutionLock"))
                stack.enter_context(patch.object(cli, "run_unattended_monitor", side_effect=abort_monitor))
                stack.enter_context(redirect_stdout(StringIO()))
                stack.enter_context(redirect_stderr(StringIO()))
                with self.assertRaisesRegex(GuardAbort, "Safety guard"):
                    cli.main(["--automated"])
                lock.return_value.release.assert_called_once()

            state = json.loads(state_path.read_text(encoding="utf-8"))
            audit = json.loads((audit_dir / f"sync-{self.run_id}.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "failed")
            self.assertTrue(state["completed_at"])
            self.assertEqual(audit["controlled_write"]["status"], "failed")
            self.assertEqual(audit["controlled_write"]["final_status"], "failed")
            self.assertTrue(audit["controlled_write"]["partial_results_may_be_incomplete"])
            results = audit["controlled_write"]["grouped_comment_results"]
            self.assertEqual([result["target_id"] for result in results], ["123"] if partial else [])
            self.assertEqual(audit["decisions"][0]["details"]["status"], "started")
            self.assertEqual(audit["decisions"][-1]["decision"], "failed")
            notification = json.loads(next(output.iterdir()).read_text(encoding="utf-8"))
            self.assertEqual(notification["status"], "failed")

    def test_notification_database_failure_does_not_mask_run_failure(self):
        import cli
        runtime = Mock(config=Mock(notifications=self.config, config_path=self.config_path),
                       run_id=self.run_id, run_state={"started_at": "2026-12-16T12:00:00+00:00"})
        with patch.object(cli, "RUNTIME", runtime), \
                patch.object(cli, "send_failure_notification", side_effect=sqlite3.OperationalError("locked")):
            cli._notify_run_failure("Incomplete discovery", ["failed"])
        runtime.logger.error.assert_called_once()

    def test_guard_abort_updates_state_when_failure_cannot_be_recorded(self):
        import cli

        class GuardAbort(BaseException):
            pass

        runtime = Mock(
            config=Mock(notifications=self.config, config_path=self.config_path,
                        unattended={"allow_jira_writes": False}),
            run_id=self.run_id, run_state={}, session=Mock(),
        )
        ledger = Mock()
        ledger.record_decision.side_effect = sqlite3.OperationalError("locked")
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "RUNTIME", runtime))
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli, "configure_logging"))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "ExecutionLock"))
            state = stack.enter_context(patch.object(cli, "update_run_state"))
            notify = stack.enter_context(patch.object(cli, "_notify_run_failure"))
            stack.enter_context(patch.object(cli, "run_unattended_monitor", side_effect=GuardAbort("guard")))
            stack.enter_context(redirect_stderr(StringIO()))
            with self.assertRaisesRegex(GuardAbort, "guard"):
                cli.main(["--automated"])
        self.assertEqual(state.call_args.args[0], "failed")
        notify.assert_called_once()
        ledger.export_run.assert_called_once_with(self.run_id)
        ledger.close.assert_called_once()

    def test_guard_abort_notifies_when_state_cannot_be_written(self):
        import cli

        class GuardAbort(BaseException):
            pass

        runtime = Mock(
            config=Mock(notifications=self.config, config_path=self.config_path,
                        unattended={"allow_jira_writes": False}),
            run_id=self.run_id, run_state={}, session=Mock(),
        )
        ledger = Mock()
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "RUNTIME", runtime))
            stack.enter_context(patch.object(cli, "load_configuration"))
            stack.enter_context(patch.object(cli, "configure_logging"))
            stack.enter_context(patch.object(cli, "SyncLedger", return_value=ledger))
            stack.enter_context(patch.object(cli, "ExecutionLock"))
            stack.enter_context(patch.object(cli, "update_run_state", side_effect=[None, OSError("denied")]))
            notify = stack.enter_context(patch.object(cli, "_notify_run_failure"))
            stack.enter_context(patch.object(cli, "run_unattended_monitor", side_effect=GuardAbort("guard")))
            stack.enter_context(redirect_stderr(StringIO()))
            with self.assertRaisesRegex(GuardAbort, "guard"):
                cli.main(["--automated"])
        self.assertEqual(ledger.record_decision.call_args.kwargs["decision"], "failed")
        notify.assert_called_once()
        ledger.export_run.assert_called_once_with(self.run_id)


if __name__ == "__main__":
    unittest.main()
