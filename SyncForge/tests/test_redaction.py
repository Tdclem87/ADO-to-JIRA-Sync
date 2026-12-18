import json
import io
import logging
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import jira_client
import sync_service
from models import RUNTIME
from redaction import redact_content, redact_text, redact_value
from sync_ledger import SyncLedger


class RedactionTests(unittest.TestCase):
    def test_text_redacts_sensitive_values_but_keeps_transaction_reference(self):
        source = (
            "Transaction TX-278394 failed; card 4111 1111 1111 1111; "
            "account number: 987654321; password: swordfish; "
            "contact person@example.test; SSN 123-45-6789; GB82WEST12345698765432."
        )
        result = redact_text(source)
        for secret in ("4111 1111 1111 1111", "987654321", "swordfish",
                       "person@example.test", "123-45-6789", "GB82WEST12345698765432"):
            self.assertNotIn(secret, result)
        self.assertIn("TX-278394", result)

    def test_html_split_values_and_sensitive_field_names(self):
        result = redact_content(
            "<p>Trace TX-42; card 4111 <b>1111</b> 1111 1111</p>"
        )
        self.assertNotIn("4111", result)
        self.assertIn("TX-42", result)
        fields = redact_value({
            "fields": {"Custom.BankAccountNumber": {"old_value": "1234567", "new_value": "7654321"}},
            "note": "API key: abc123; request TX-42",
        })
        rendered = json.dumps(fields)
        for secret in ("1234567", "7654321", "abc123"):
            self.assertNotIn(secret, rendered)
        self.assertIn("TX-42", rendered)

    def test_encoded_labels_and_personal_information_are_redacted(self):
        examples = (
            ("password&#58; swordfish; TX-42", "swordfish"),
            ("api%20key%3Dabcdef; TX-42", "abcdef"),
            ("date of birth: 01/02/1980; TX-42", "01/02/1980"),
            ("home address: 12 Example Street; TX-42", "12 Example Street"),
            ("customer name: Synthetic Person; TX-42", "Synthetic Person"),
            ("account: 987654321; TX-42", "987654321"),
            ("password is swordfish; TX-42", "swordfish"),
        )
        for value, secret in examples:
            with self.subTest(value=value):
                result = redact_content(value)
                self.assertNotIn(secret, result)
                self.assertIn("TX-42", result)

    def test_known_token_shapes_and_whitespace_delimited_values_are_redacted(self):
        examples = (
            ("password swordfish; TX-42", "swordfish"),
            ("bank account number 987654321; TX-42", "987654321"),
            ("key ghp_" + "A" * 36 + "; TX-42", "ghp_" + "A" * 36),
            ("AKIA" + "A" * 16 + "; TX-42", "AKIA" + "A" * 16),
            ("eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.signature; TX-42",
             "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.signature"),
        )
        for value, secret in examples:
            with self.subTest(value=value):
                result = redact_text(value)
                self.assertNotIn(secret, result)
                self.assertIn("TX-42", result)

    def test_account_pin_and_passphrase_formats_preserve_context(self):
        examples = (
            ("Payment account 987654321 failed; TX-42", "987654321"),
            ("Payment PIN: 5731; TX-42", "5731"),
            ("PIN: 5731 transaction TX-42 failed", "5731"),
            ("PIN 5731; TX-42", "5731"),
            ("passphrase: examplephrase; TX-42", "examplephrase"),
            ("passphrase examplephrase; TX-42", "examplephrase"),
        )
        for value, secret in examples:
            with self.subTest(value=value):
                result = redact_content(value)
                self.assertNotIn(secret, result)
                self.assertIn("TX-42", result)
        fields = redact_value({"PaymentPin": "5731", "Passphrase": "examplephrase"})
        self.assertNotIn("5731", json.dumps(fields))
        self.assertNotIn("examplephrase", json.dumps(fields))
        self.assertEqual(redact_text("PIN entry failed; transaction TX-42"),
                         "PIN entry failed; transaction TX-42")

    def test_jira_adf_redacts_values_split_across_nodes(self):
        body = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [
                {"type": "text", "text": "Trace TX-42 card 4111 "},
                {"type": "text", "text": "1111 1111 1111"},
            ]}
        ]}
        rendered = json.dumps(redact_value(body))
        self.assertNotIn("4111", rendered)
        self.assertIn("TX-42", rendered)

    def test_description_sanitized_before_preview_and_adf(self):
        configuration = SimpleNamespace(ado_configs={
            "TEST": {
                "organization_url": "https://dev.azure.com/example",
                "jira_description_fields": [
                    {"field_reference_name": "Custom.BankAccountNumber", "label": "Account"}
                ],
            }
        })
        with patch.object(RUNTIME, "config", configuration):
            description, preview = sync_service._build_jira_issue_description(
                "TEST", 123, {
                    "System.Description": "<p>Trace TX-42; password: swordfish</p>",
                    "Custom.BankAccountNumber": "7654321",
                }
            )
        self.assertNotIn("swordfish", json.dumps(description) + preview)
        self.assertNotIn("7654321", json.dumps(description) + preview)
        self.assertIn("TX-42", preview)

    def test_jira_creation_sanitizes_split_adf_before_post(self):
        configuration = SimpleNamespace(jira_base_url="https://jira.invalid", jira_email="user@example.invalid")
        session = Mock()
        session.post.return_value.json.return_value = {"key": "TEST-1"}
        description = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [
                {"type": "text", "text": "Trace TX-42 account "},
                {"type": "text", "text": "987654321; PIN: 5731; passphrase: examplephrase"},
            ]}
        ]}
        with patch.object(RUNTIME, "config", configuration), patch.object(RUNTIME, "session", session):
            jira_client.create_jira_issue(
                "TEST", "1", "password: swordfish", description, "sync-label", "token"
            )
        payload = json.dumps(session.post.call_args.kwargs["json"])
        self.assertNotIn("swordfish", payload)
        for secret in ("987654321", "5731", "examplephrase"):
            self.assertNotIn(secret, payload)
        self.assertIn("TX-42", payload)

    def test_attachments_blocked_before_download_or_upload(self):
        session = Mock()
        with patch.object(RUNTIME, "session", session):
            with self.assertRaisesRegex(RuntimeError, "manual review"):
                jira_client.upload_jira_attachment(
                    "TEST-1", {"name": "password-swordfish.png", "url": "https://example.test/a"},
                    "pat", "token", set(),
                )
        session.get.assert_not_called()
        session.post.assert_not_called()

    def test_ledger_redacts_new_and_replayed_snapshots_without_rewriting_history(self):
        with tempfile.TemporaryDirectory() as directory:
            with closing(SyncLedger(Path(directory) / "ledger.sqlite3", Path(directory) / "audit")) as ledger:
                ledger.complete_event(
                    "https://example.test", "123", "comment", "7", "TEST-1", "posted",
                    details={"source": {"CommentText": "password: swordfish; TX-42"}},
                )
                row = ledger.connection.execute(
                    "SELECT details_json FROM sync_events WHERE source_id = '7'"
                ).fetchone()
                self.assertNotIn("swordfish", row["details_json"])
                historical = json.dumps({"source": {"CommentText":
                    "password: oldsecret; account 987654321; PIN: 5731; "
                    "passphrase: examplephrase; TX-42"}})
                ledger.connection.execute(
                    "UPDATE sync_events SET details_json = ? WHERE source_id = '7'", (historical,)
                )
                ledger.connection.commit()
                replay = ledger.get_event("https://example.test", "123", "comment", "7", "TEST-1")
                for secret in ("oldsecret", "987654321", "5731", "examplephrase"):
                    self.assertNotIn(secret, json.dumps(replay))
                stored = ledger.connection.execute(
                    "SELECT details_json FROM sync_events WHERE source_id = '7'"
                ).fetchone()
                self.assertEqual(stored["details_json"], historical)
                ledger.record_decision("run", "TEST-1", "comment", "posted")
                ledger.connection.execute(
                    "UPDATE sync_decisions SET details_json = ? WHERE run_id = 'run'", (historical,)
                )
                ledger.connection.commit()
                audit = ledger.export_run("run").read_text(encoding="utf-8")
                for secret in ("oldsecret", "987654321", "5731", "examplephrase"):
                    self.assertNotIn(secret, audit)
                stored = ledger.connection.execute(
                    "SELECT details_json FROM sync_decisions WHERE run_id = 'run'"
                ).fetchone()
                self.assertEqual(stored["details_json"], historical)

    def test_run_state_is_redacted_before_temporary_file_is_written(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with patch.object(config, "STATE_PATH", path), patch.object(RUNTIME, "run_state", {}):
                config.update_run_state("failed", error="password: swordfish; TX-42")
            data = path.read_text(encoding="utf-8")
            self.assertNotIn("swordfish", data)
            self.assertIn("TX-42", data)
            self.assertFalse(path.with_suffix(".tmp").exists())

    def test_log_formatter_omits_exception_message_and_redacts_values(self):
        formatter = config.SafeLogFormatter("%(message)s")
        try:
            raise ValueError("unlabeled-private-value")
        except ValueError:
            record = logging.LogRecord(
                "syncforge", logging.ERROR, __file__, 1,
                "Card 4111 1111 1111 1111; %s", (ValueError("private-value"),),
                sys.exc_info(),
            )
            result = formatter.format(record)
        self.assertNotIn("4111", result)
        self.assertNotIn("private-value", result)
        self.assertIn("ValueError", result)

    def test_offline_sync_redacts_comments_fields_csv_and_ledger_and_reports_attachment(self):
        organization = "https://example.invalid/org"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(SyncLedger(root / "ledger.sqlite3", root / "audit")) as ledger, ExitStack() as stack:
                configuration = SimpleNamespace(
                    ado_configs={"SUP": {"organization_url": organization}},
                    update_grouping={}, failure_mode="continue",
                    jira_base_url="https://jira.invalid", max_attachment_bytes=1000,
                )
                item = Mock(rev=2, fields={"System.ChangedDate": "2026-01-01T00:00:00Z"})
                item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
                stack.enter_context(patch.object(RUNTIME, "config", configuration))
                stack.enter_context(patch.object(RUNTIME, "ledger", ledger))
                stack.enter_context(patch.object(RUNTIME, "run_state", {}))
                stack.enter_context(patch.object(sync_service, "BASE_DIR", root))
                stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "synthetic", "AZDO_SUP_PAT": "synthetic"}))
                stack.enter_context(patch.object(sync_service, "update_run_state"))
                stack.enter_context(patch.object(jira_client, "get_jira_issue_data", return_value=("Item 123", [], [])))
                connection = stack.enter_context(patch.object(sync_service, "Connection"))
                connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
                stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=[
                    {"id": 7, "text": "<p>Trace TX-42; account 987654321; "
                     "PIN: 5731; passphrase: examplephrase</p>",
                     "createdDate": "2026-01-01T00:00:00Z"}
                ]))
                stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[
                    {"url": organization + "/_apis/wit/attachments/123", "name": "swordfish.png", "work_item_id": 123}
                ]))
                stack.enter_context(patch.object(ledger, "get_field_revisions_to_check", return_value=[2]))
                stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_field_update", return_value={
                    "work_item_id": 123, "revision": 2, "changed_by": "Analyst",
                    "changed_date": "2026-01-01T00:00:00Z",
                    "fields": {"Custom.BankAccountNumber": {"old_value": "1234567", "new_value": "7654321"}},
                }))
                post = stack.enter_context(patch.object(
                    sync_service, "_post_or_reconcile_comment", return_value=({"id": "91"}, "posted")
                ))
                upload = stack.enter_context(patch.object(jira_client, "upload_jira_attachment"))
                stack.enter_context(redirect_stdout(io.StringIO()))
                result = sync_service._run_sync_once(
                    {"mode": "sync", "jira_issue_key": "SUP-1", "work_item_ids": ["123"]},
                    approved=True, unattended=True,
                )
                self.assertGreater(result["summary"]["failure_count"], 0)
                self.assertTrue(any("manual review" in item for item in result["summary"]["failures"]))
                self.assertGreaterEqual(post.call_count, 1)
                upload.assert_not_called()
                rendered = (
                    str(post.call_args_list) + (root / "work_item_comments.csv").read_text(encoding="utf-8-sig")
                    + "\n".join(ledger.connection.iterdump())
                )
                for secret in ("987654321", "5731", "examplephrase", "1234567", "7654321"):
                    self.assertNotIn(secret, rendered)
                self.assertIn("TX-42", rendered)


if __name__ == "__main__":
    unittest.main()
