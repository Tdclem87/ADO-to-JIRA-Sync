import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jira_client
import sync_service
from sync_ledger import SyncLedger
from transforms import get_comment_attachment_urls, get_description_image_attachments


ORG = "https://dev.azure.com/example"
IMAGE_1 = ORG + "/project/_apis/wit/attachments/11111111-1111-1111-1111-111111111111?fileName=image.png"
IMAGE_2 = ORG + "/project/_apis/wit/attachments/22222222-2222-2222-2222-222222222222?fileName=image.png"


class DescriptionImageTests(unittest.TestCase):
    def test_comment_images_reject_sibling_credential_and_unsafe_urls(self):
        html = (
            '<p><img src="https://dev.azure.com/other/project/_apis/wit/attachments/'
            '11111111-1111-1111-1111-111111111111">'
            '<img src="https://user:secret@dev.azure.com/example/project/_apis/wit/attachments/'
            '22222222-2222-2222-2222-222222222222">'
            '<img src="https://dev.azure.com/example/project/_apis/wit/attachments/'
            '33333333-3333-3333-3333-333333333333?access_token=secret"></p>'
        )
        self.assertEqual(get_comment_attachment_urls(html, ORG), [])

    def test_comment_images_keep_valid_same_org_urls_and_deduplicate(self):
        html = (
            f'<p><img src="{IMAGE_1}" alt="first">'
            f'<img src="{IMAGE_1}" alt="second"></p>'
            f'![third]({IMAGE_2})'
        )
        self.assertEqual(
            get_comment_attachment_urls(html, ORG),
            [
                {"url": IMAGE_1, "name": "first"},
                {"url": IMAGE_2, "name": "third"},
            ],
        )

    def test_extracts_only_same_organization_ado_images_in_order(self):
        html = (
            f'<p>before<img src="{IMAGE_1}" alt="first">middle'
            f'<img src="{IMAGE_2}" alt="second"><img src="{IMAGE_1}"></p>'
            '<img src="https://evil.example/_apis/wit/attachments/11111111-1111-1111-1111-111111111111">'
            '<img src="data:image/png;base64,AAAA"><img>'
        )
        images, unsupported = get_description_image_attachments(html, ORG)
        self.assertEqual([image["url"] for image in images],
                         [IMAGE_1.split("?")[0], IMAGE_2.split("?")[0]])
        self.assertEqual([image["name"] for image in images], ["image.png", "image.png"])
        self.assertEqual(unsupported, 3)

    def test_refuses_sibling_organization_and_credential_url(self):
        html = (
            '<img src="https://dev.azure.com/other/_apis/wit/attachments/11111111-1111-1111-1111-111111111111">'
            '<img src="https://user:secret@dev.azure.com/example/_apis/wit/attachments/11111111-1111-1111-1111-111111111111">'
        )
        images, unsupported = get_description_image_attachments(html, ORG)
        self.assertEqual(images, [])
        self.assertEqual(unsupported, 2)

    def test_refuses_unsafe_query_and_redirect_encodings(self):
        html = (
            f'<img src="{IMAGE_1}&amp;access_token=secret">'
            '<img src="https://dev.azure.com/example%2Fproject/_apis/wit/attachments/'
            '11111111-1111-1111-1111-111111111111">'
        )
        images, unsupported = get_description_image_attachments(html, ORG)
        self.assertEqual(images, [])
        self.assertEqual(unsupported, 2)

    def test_description_marks_images_as_blocked_without_linking_sources(self):
        config = SimpleNamespace(ado_configs={"ONSD": {"organization_url": ORG}})
        html = (f'<p>before <strong>first <img src="{IMAGE_1}"></strong> between '
                f'<a href="https://example.invalid/outer"><img src="{IMAGE_2}"></a> after</p>')
        with patch.object(sync_service.RUNTIME, "config", config):
            doc, preview = sync_service._build_jira_issue_description(
                "ONSD", 208108, {"System.Description": html}
            )
        self.assertEqual(preview.count("[Attachment blocked: manual review required]"), 2)
        self.assertIn("before first", preview)
        self.assertIn("between", preview)
        self.assertNotIn(IMAGE_1, json.dumps(doc))
        self.assertNotIn(IMAGE_2, json.dumps(doc))
        self.assertNotIn('"type": "media"', json.dumps(doc))

    def test_image_only_description_and_unsupported_source_are_visible(self):
        config = SimpleNamespace(ado_configs={"ONSD": {"organization_url": ORG}})
        with patch.object(sync_service.RUNTIME, "config", config):
            doc, preview = sync_service._build_jira_issue_description(
                "ONSD", 208108, {"System.Description":
                    f'<img src="{IMAGE_1}"><img src="data:image/png;base64,secret">'}
            )
        rendered = json.dumps(doc)
        self.assertEqual(rendered.count("[Attachment blocked: manual review required]"), 2)
        self.assertNotIn("base64", rendered)
        self.assertIn("[Attachment blocked: manual review required]", preview)

    def test_repeated_source_is_blocked_in_each_position_but_discovered_once(self):
        config = SimpleNamespace(ado_configs={"ONSD": {"organization_url": ORG}})
        html = (f'<ul><li>before<img src="{IMAGE_1}">between'
                f'<img src="{IMAGE_1}">after</li></ul>')
        with patch.object(sync_service.RUNTIME, "config", config):
            doc, _ = sync_service._build_jira_issue_description(
                "ONSD", 208108, {"System.Description": html}
            )
        self.assertEqual(json.dumps(doc).count("[Attachment blocked: manual review required]"), 2)
        self.assertEqual(len(get_description_image_attachments(html, ORG)[0]), 1)


class DescriptionImageUploadTests(unittest.TestCase):
    def test_image_transfer_is_blocked_before_download_or_claim(self):
        session = Mock()
        claim = Mock()
        with patch.object(jira_client.RUNTIME, "session", session):
            with self.assertRaisesRegex(RuntimeError, "manual review"):
                jira_client.upload_jira_attachment(
                    "ONSD-1790", {"url": IMAGE_1, "description_image": True},
                    "pat", "jira-token", set(), before_description_image_upload=claim,
                )
        session.get.assert_not_called()
        session.post.assert_not_called()
        claim.assert_not_called()


class DescriptionImagePreviewTests(unittest.TestCase):
    def test_recovery_links_require_confirmed_ledger_mapping_and_jira_attachment(self):
        source_1, source_2 = IMAGE_1.split("?")[0], IMAGE_2.split("?")[0]
        work_items = [{
            "work_item_id": 208108, "organization_url": ORG,
            "description_images": [
                {"url": source_1, "name": "image.png"},
                {"url": source_2, "name": "image.png"},
            ],
        }]
        attachments = [{
            "url": url, "description_image": True, "work_item_id": 208108,
            "organization_url": ORG,
        } for url in (source_1, source_2)]
        ledger = Mock()
        ledger.get_event.side_effect = [
            {"status": "upload_pending", "target_id": "11"},
            {"status": "uploaded", "target_id": "12"},
        ]
        config = SimpleNamespace(jira_base_url="https://jira.example")
        with patch.object(sync_service.RUNTIME, "config", config), \
             patch.object(sync_service.RUNTIME, "ledger", ledger), \
             redirect_stdout(io.StringIO()) as output:
            sync_service._print_description_image_recovery_links(
                work_items, attachments, [{"id": "12"}, {"id": "13", "filename": "other.msg"}],
                "ONSD-1790",
            )
        text = output.getvalue()
        self.assertIn("image 1 (image.png): Jira attachment not verified", text)
        self.assertIn("image 2 (image.png): https://jira.example/rest/api/3/attachment/content/12", text)
        self.assertNotIn("/content/11", text)
        self.assertNotIn("/content/13", text)

    def test_preview_discovers_images_and_never_uploads_or_writes_jira(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
            cleanup.callback(ledger.close)
            config = SimpleNamespace(
                ado_configs={"ONSD": {
                    "organization_url": ORG, "sync_description_images": True,
                }},
                jira_base_url="https://jira.example", update_grouping={},
                failure_mode="continue", max_attachment_bytes=1024 * 1024,
            )
            work_item = SimpleNamespace(
                fields={"System.Description": f'<p>before<img src="{IMAGE_1}">after'
                                              f'<img src="{IMAGE_2}"></p>'},
                rev=1, _links=None,
            )
            tracker = Mock()
            tracker.get_work_item.return_value = work_item
            connection = Mock()
            connection.clients.get_work_item_tracking_client.return_value = tracker
            with ExitStack() as stack:
                stack.enter_context(patch.object(sync_service.RUNTIME, "config", config))
                stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
                session = stack.enter_context(patch.object(sync_service.RUNTIME, "session"))
                stack.enter_context(patch.dict("os.environ", {
                    "JIRA_API_TOKEN": "jira", "AZDO_ONSD_PAT": "ado",
                }))
                stack.enter_context(patch.object(sync_service, "Connection", return_value=connection))
                stack.enter_context(patch.object(sync_service, "update_run_state"))
                stack.enter_context(patch.object(sync_service, "write_comments_csv"))
                stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments",
                                                  return_value=[]))
                stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments",
                                                  return_value=[{
                                                      "url": IMAGE_1.split("?")[0],
                                                      "name": "image.png", "work_item_id": 208108,
                                                  }]))
                existing_attachments = [{"id": "91", "filename": "existing.msg"}]
                stack.enter_context(patch.object(jira_client, "get_jira_issue_data",
                                                  return_value=("work item 208108", existing_attachments, [])))
                size = stack.enter_context(patch.object(jira_client, "get_attachment_size",
                                                         return_value=100))
                upload = stack.enter_context(patch.object(jira_client, "upload_jira_attachment"))
                output = stack.enter_context(redirect_stdout(io.StringIO()))
                config.ado_configs["ONSD"]["sync_description_images"] = False
                sync_service._run_sync_once(
                    {"mode": "sync", "jira_issue_key": "ONSD-1790",
                     "work_item_ids": ["208108"]},
                    preview_only=True, approved=True, unattended=True,
                )
                size.assert_not_called()
                upload.assert_not_called()
                config.ado_configs["ONSD"]["sync_description_images"] = True
                result = sync_service._run_sync_once(
                    {"mode": "sync", "jira_issue_key": "ONSD-1790",
                     "work_item_ids": ["208108"]},
                    preview_only=True, approved=True, unattended=True,
                )
                self.assertTrue(result["preview"])
                size.assert_not_called()
                upload.assert_not_called()
                self.assertIn("Preview only", output.getvalue())
                target = {"mode": "sync", "jira_issue_key": "ONSD-1790",
                          "work_item_ids": ["208108"]}
                first = sync_service._run_sync_once(target, approved=True, unattended=True)
                self.assertEqual(first["summary"]["uploaded_attachments"], 0)
                self.assertGreater(first["summary"]["failure_count"], 0)
                self.assertEqual(existing_attachments[0], {"id": "91", "filename": "existing.msg"})
                second = sync_service._run_sync_once(target, approved=True, unattended=True)
                self.assertEqual(second["summary"]["uploaded_attachments"], 0)
                self.assertGreater(second["summary"]["failure_count"], 0)
                upload.assert_not_called()
                size.assert_not_called()
                self.assertTrue(any(
                    "attachment" in failure.lower() and "manual review" in failure.lower()
                    for failure in first["summary"]["failures"]
                ))
                session.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
