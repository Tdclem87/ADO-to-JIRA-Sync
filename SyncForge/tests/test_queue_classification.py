import json
import os
import sys
import tempfile
import threading
import unittest
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ado_client
import cli
import config
import queue_monitor
import sync_service
from sync_ledger import SyncLedger


class QueueClassificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.ledger = SyncLedger(root / "ledger.sqlite3", root / "audit")
        self.addCleanup(self.ledger.close)
        self.monitor = queue_monitor.QueueMonitor(self.ledger, root / "checkpoints.json")
        self.org = "https://example.invalid/org"
        self.configs = {
            "SUP": {
                "organization_url": self.org,
                "jira_issue_type_mappings": {"Bug": "Task"},
            }
        }
        self.rules = {
            "enabled": True,
            "rules": [{
                "organization_prefix": "SUP",
                "project": "Support Team",
                "assigned_users": ["Analyst"],
                "tags": ["i3v"],
                "monitor_changed_since_checkpoint": True,
                "include_synchronized": True,
            }],
        }
        self.env = patch.dict(os.environ, {"AZDO_SUP_PAT": "test-token"})
        self.env.start()
        self.addCleanup(self.env.stop)
        comments_patch = patch.object(
            ado_client, "get_work_item_comments_for_project", return_value=[]
        )
        self.comments = comments_patch.start()
        self.addCleanup(comments_patch.stop)
        reload_patch = patch.object(sync_service, "load_configuration")
        self.reload_config = reload_patch.start()
        self.addCleanup(reload_patch.stop)

    def item(self, work_item_id, state="Active", tags="", assigned="Engineering",
             revision=3, changed="2026-12-13T10:00:00Z", item_type="Bug"):
        return {
            "id": work_item_id,
            "fields": {
                "System.Title": f"Item {work_item_id}",
                "System.State": state,
                "System.AssignedTo": assigned,
                "System.Tags": tags,
                "System.Rev": revision,
                "System.ChangedDate": changed,
                "System.WorkItemType": item_type,
            },
        }

    def mapping(self, item, key=None):
        self.ledger.save_created_issue(self.org, str(item), "SUP", key or f"SUP-{item}", "label")

    def unattended(self, *items, limit=1):
        return {
            "allow_jira_writes": True,
            "controlled_write": {
                "enabled": True, "max_work_items_per_run": limit,
                "allowlist": [
                    {"organization": "SUP", "project": "Support Team", "work_item_id": item}
                    for item in items
                ],
            },
        }

    def watermark(self, item, revision=3, changed="2026-12-13T10:00:00+00:00"):
        self.ledger.record_decision(
            run_id="prior", jira_issue_key=f"SUP-{item}",
            event_type="queue_watermark", decision="completed",
            source_org=self.org, work_item_id=item,
            details={
                "revision": revision, "changed_date": changed,
                "comment_fingerprints": ado_client.comment_fingerprints([]),
            },
        )

    def discover(self, items, tags=None, assigned=None):
        tags = list(items) if tags is None else tags
        assigned = [] if assigned is None else assigned

        def query(_org, _project, _pat, wiql):
            if "[System.AssignedTo]" in wiql:
                return assigned
            if "[System.Tags]" in wiql:
                return tags
            if "[System.ChangedDate]" in wiql:
                return list(items)
            if "[System.Id] IN" in wiql:
                return [int(value) for value in wiql.split(" IN (")[1].split(")")[0].split(",")
                        if int(value) in items]
            raise AssertionError(wiql)

        self.monitor._query_wiql = Mock(side_effect=query)
        self.monitor._fetch_work_items = Mock(return_value=items)
        return self.monitor.discover(self.configs, self.rules)

    def test_assignment_discovers_reversed_display_name_without_checkpoint_query(self):
        self.rules["rules"][0].update({
            "assigned_users": ["Tim Clements"], "tags": [],
            "monitor_changed_since_checkpoint": False,
        })
        item = self.item(
            207787, state="New", item_type="Feature",
            assigned={"displayName": "Clements, Tim (MPBSDP)", "uniqueName": "example@example.invalid"},
        )
        self.configs["SUP"]["jira_issue_type_mappings"]["Feature"] = "Task"
        def query(_org, _project, _pat, wiql):
            if "[System.AssignedTo]" in wiql:
                return [207787] if "'Tim'" in wiql and "'Clements'" in wiql else []
            self.fail(f"Unexpected query: {wiql}")
        self.monitor._query_wiql = Mock(side_effect=query)
        self.monitor._fetch_work_items = Mock(return_value={207787: item})
        result = self.monitor.discover(self.configs, self.rules, advance_checkpoints=False)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["candidates"][0]["classification"], "NEW_CANDIDATE")
        self.assertIn("assigned_user", result["candidates"][0]["reason_details"])

    def test_reversed_assignment_name_matching_does_not_match_other_people(self):
        matches = queue_monitor.assignment_matches
        self.assertTrue(matches({"displayName": "Clements, Tim (MPBSDP)"}, "tIm cLeMeNtS"))
        self.assertTrue(matches({"displayName": "Tim Clements"}, "tim"))
        self.assertTrue(matches({"uniqueName": "example@example.invalid"}, "example@"))
        self.assertFalse(matches({"displayName": "Clements, Timothy (MPBSDP)"}, "Tim Clements"))
        self.assertFalse(matches({"displayName": "Clements, Tim (MPBSDP)"}, "Tom Clements"))
        self.assertFalse(matches({"displayName": "Clements, Tim (MPBSDP)"}, "Tim*Clements"))

    def test_assignment_query_candidates_are_filtered_and_missing_type_requires_review(self):
        self.rules["rules"][0].update({
            "assigned_users": ["Tim Clements"], "tags": [],
            "monitor_changed_since_checkpoint": False,
        })
        items = {
            207787: self.item(207787, state="New", item_type="Feature",
                              assigned={"displayName": "Clements, Tim (MPBSDP)"}),
            207788: self.item(207788, state="New",
                              assigned={"displayName": "Clements, Timothy (MPBSDP)"}),
            207789: self.item(207789, state="Closed",
                              assigned={"displayName": "Clements, Tim (MPBSDP)"}),
        }
        self.monitor._query_wiql = Mock(return_value=list(items))
        self.monitor._fetch_work_items = Mock(return_value=items)
        result = self.monitor.discover(self.configs, self.rules, advance_checkpoints=False)
        classifications = {item["work_item_id"]: item["classification"] for item in result["candidates"]}
        self.assertEqual(classifications, {207787: "REVIEW_REQUIRED", 207789: "EXCLUDED_TERMINAL"})
        self.assertIn("missing_jira_issue_type_mapping", result["candidates"][0]["reason_details"])

    def run_controlled(self, discovery, unattended, *, preview=False, allow=True, refresh=None,
                       sync_result=None, sync_effect=None):
        runtime_config = Mock(
            queue_monitor=self.rules, ado_configs=self.configs,
            config_path=Path(self.temporary.name) / "config.json", unattended=unattended,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.side_effect = [discovery] + [refresh or discovery] * 10
            run = stack.enter_context(patch.object(
                sync_service, "_run_sync_once",
                return_value=sync_result or {"jira_issue_key": "SUP-101", "created": True, "summary": {}},
                side_effect=sync_effect,
            ))
            result = sync_service.run_unattended_monitor(preview_only=preview, allow_jira_writes=allow)
        return result, run, monitor

    def test_controlled_mode_defaults_off_and_empty_list_never_writes(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        for unattended in (
            {"allow_jira_writes": True},
            self.unattended(),
            {"allow_jira_writes": False, "controlled_write": self.unattended(101)["controlled_write"]},
        ):
            with self.subTest(unattended=unattended):
                result, run, _ = self.run_controlled(discovery, unattended)
                self.assertFalse(result["jira_writes_enabled"])
                self.assertEqual(result["processed"], 0)
                run.assert_not_called()

    def test_cli_flags_and_config_are_all_required_for_controlled_write(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        cases = [
            (["--automated"], True, False, False),
            (["--automated", "--allow-jira-writes"], False, False, True),
            (["--preview-only", "--automated", "--allow-jira-writes"], True, False, False),
            (["--automated", "--allow-jira-writes"], True, True, False),
        ]
        for arguments, configured, writes, fails in cases:
            with self.subTest(arguments=arguments, configured=configured), ExitStack() as stack:
                unattended = self.unattended(101)
                unattended["allow_jira_writes"] = configured
                runtime_config = Mock(queue_monitor=self.rules, ado_configs=self.configs,
                                      config_path=Path(self.temporary.name) / "config.json",
                                      unattended=unattended)
                stack.enter_context(patch.object(cli, "load_configuration"))
                stack.enter_context(patch.object(cli, "update_run_state"))
                stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
                stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
                stack.enter_context(patch.object(sync_service.RUNTIME, "session", Mock()))
                stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
                stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
                monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
                monitor.return_value.discover.return_value = discovery
                run = stack.enter_context(patch.object(
                    sync_service, "_run_sync_once",
                    return_value={"jira_issue_key": "SUP-101", "created": True, "summary": {}},
                ))
                args = cli.build_parser().parse_args(arguments)
                if fails:
                    with self.assertRaises(RuntimeError):
                        cli._run_unattended(args)
                else:
                    self.assertEqual(cli._run_unattended(args), 0)
                self.assertEqual(run.call_count, int(writes))

    def test_allowlist_requires_exact_full_scope_with_case_insensitive_names(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        cases = [
            ("sup", "sUpPoRt TeAm", "101", True),
            (self.org.upper() + "/", "Support Team", 101, True),
            ("another-organization", "Support Team", 101, False),
            ("SUP", "Support", 101, False),
            ("SUP", "Support Team", 102, False),
        ]
        for organization, project, item_id, allowed in cases:
            with self.subTest(organization=organization, project=project, item_id=item_id):
                unattended = self.unattended(101)
                unattended["controlled_write"]["allowlist"] = [{
                    "organization": organization, "project": project, "work_item_id": item_id,
                }]
                result, run, monitor = self.run_controlled(discovery, unattended)
                self.assertEqual(run.call_count, int(allowed))
                self.assertEqual(len(result["controlled_write"]["skipped_allowlist"]), int(not allowed))
                if allowed:
                    self.assertFalse(monitor.return_value.discover.call_args.kwargs["advance_checkpoints"])

    def test_organization_name_alias_must_resolve_uniquely(self):
        configs = {
            "SUP": {"organization_url": "https://dev.azure.com/MPI-Production"},
            "OTHER": {"organization_url": "https://dev.azure.com/Other"},
        }
        candidate = {"organization": "https://dev.azure.com/mpi-production/", "organization_prefix": "SUP",
                     "project": "Business Functions", "work_item_id": 123456}
        entry = [{"organization": "mpi-production", "project": "business functions", "work_item_id": "123456"}]
        self.assertTrue(sync_service._controlled_candidate_allowed(candidate, entry, configs))
        configs["OTHER"]["organization_url"] = "https://mpi-production.visualstudio.com"
        self.assertFalse(sync_service._controlled_candidate_allowed(candidate, entry, configs))

    def test_controlled_limit_review_and_closed_tracked_item(self):
        self.mapping(103)
        self.mapping(108)
        self.ledger.complete_event(self.org, 108, "comment", "1", "SUP-999", "posted")
        items = {101: self.item(101, tags="i3v"), 103: self.item(103, state="Closed"),
                 108: self.item(108), 109: self.item(109, state="Closed", tags="i3v")}
        discovery = self.discover(items)
        unattended = self.unattended(101, 103, 108, 109)
        result, run, _ = self.run_controlled(discovery, unattended)
        self.assertEqual(run.call_count, 1)
        self.assertEqual([x["work_item_id"] for x in result["controlled_write"]["skipped_limit"]], [103])
        self.assertEqual([x["work_item_id"] for x in result["controlled_write"]["blocked_review"]], [108])
        result, run, _ = self.run_controlled(discovery, self.unattended(103))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["target_override"]["jira_issue_key"], "SUP-103")

    def test_per_organization_selects_first_eligible_creation_and_update(self):
        self.configs = {
            "ONSD": {"organization_url": "https://example.invalid/onsd"},
            "MBSD": {"organization_url": "https://example.invalid/mbsd"},
        }
        def candidate(prefix, number, classification, *, terminal=False, keys=None):
            return {
                "organization": self.configs[prefix]["organization_url"], "organization_prefix": prefix,
                "project": prefix + " Project", "work_item_id": number,
                "classification": classification, "is_terminal": terminal,
                "jira_issue_key": keys[0] if keys else None, "jira_issue_keys": keys or [],
                "title": "Synthetic", "reason_details": [],
            }
        candidates = [
            candidate("ONSD", 1, "REVIEW_REQUIRED"),
            candidate("ONSD", 2, "TRACKED_UPDATE", terminal=True, keys=["ONSD-2"]),
            candidate("ONSD", 3, "UNCHANGED_TRACKED", keys=["ONSD-3"]),
            candidate("ONSD", 4, "NEW_CANDIDATE"),
            candidate("ONSD", 5, "NEW_CANDIDATE"),
            candidate("MBSD", 6, "TRACKED_UPDATE", keys=["MBSD-6", "MBSD-7"]),
            candidate("MBSD", 7, "TRACKED_UPDATE", keys=["MBSD-7"]),
            candidate("MBSD", 8, "NEW_CANDIDATE"),
        ]
        discovery = {"candidates": candidates, "errors": [], "summary": {}}
        unattended = {
            "allow_jira_writes": True,
            "controlled_write": {
                "enabled": True, "mode": "per_organization", "max_work_items_per_run": 2,
                "queue_scopes": [{"organization": "ONSD", "project": "ONSD Project"},
                                 {"organization": "MBSD", "project": "MBSD Project"}],
            },
        }
        with patch.dict(os.environ, {"AZDO_ONSD_PAT": "test", "AZDO_MBSD_PAT": "test"}):
            result, run, _ = self.run_controlled(
                discovery, unattended,
                sync_effect=[{"jira_issue_key": "ONSD-4", "created": True, "summary": {}},
                             {"jira_issue_key": "MBSD-7", "created": False,
                              "summary": {"grouped_comments_posted": 1}}],
            )
        self.assertEqual(result["processed"], 2)
        self.assertEqual(
            [call.kwargs["target_override"] for call in run.call_args_list],
            [{"mode": "bulk_create", "prefix": "ONSD", "work_item_ids": ["4"]},
             {"mode": "sync", "jira_issue_key": "MBSD-7", "work_item_ids": ["7"]}],
        )
        self.assertEqual(result["controlled_write"]["issues_created"], ["ONSD-4"])
        self.assertEqual(result["controlled_write"]["issues_updated"], ["MBSD-7"])
        self.assertEqual([x["work_item_id"] for x in result["controlled_write"]["skipped_limit"]], [5, 8])

    def test_per_organization_failure_does_not_retry_or_block_other_queue(self):
        self.configs = {prefix: {"organization_url": "https://example.invalid/" + prefix.lower()}
                        for prefix in ("ONSD", "MBSD")}
        def candidate(prefix, number):
            return {"organization": self.configs[prefix]["organization_url"],
                    "organization_prefix": prefix, "project": "Project", "work_item_id": number,
                    "classification": "NEW_CANDIDATE", "is_terminal": False,
                    "jira_issue_key": None, "title": "Synthetic", "reason_details": []}
        discovery = {"candidates": [candidate("ONSD", 1), candidate("ONSD", 2),
                                    candidate("MBSD", 3)], "errors": [], "summary": {}}
        unattended = {"allow_jira_writes": True, "controlled_write": {
            "enabled": True, "mode": "per_organization", "max_work_items_per_run": 2,
            "queue_scopes": [{"organization": "ONSD", "project": "Project"},
                             {"organization": "MBSD", "project": "Project"}],
        }}
        with patch.dict(os.environ, {"AZDO_ONSD_PAT": "test", "AZDO_MBSD_PAT": "test"}):
            result, run, _ = self.run_controlled(
                discovery, unattended,
                sync_effect=[RuntimeError("uncertain"), {"jira_issue_key": "MBSD-3",
                                                        "created": True, "summary": {}}],
            )
        self.assertEqual((result["processed"], result["failed"]), (1, 1))
        self.assertEqual([c.kwargs["target_override"]["work_item_ids"] for c in run.call_args_list],
                         [["1"], ["3"]])
        self.assertEqual([x["work_item_id"] for x in result["controlled_write"]["skipped_limit"]], [2])

    def test_per_organization_empty_scope_and_terminal_revalidation_fail_closed(self):
        self.configs = {"ONSD": {"organization_url": "https://example.invalid/onsd"}}
        candidate = {"organization": self.configs["ONSD"]["organization_url"],
                     "organization_prefix": "ONSD", "project": "Project", "work_item_id": 1,
                     "classification": "NEW_CANDIDATE", "is_terminal": False,
                     "jira_issue_key": None, "title": "Synthetic", "reason_details": []}
        discovery = {"candidates": [candidate], "errors": [], "summary": {}}
        unattended = {"allow_jira_writes": True, "controlled_write": {
            "enabled": True, "mode": "per_organization", "max_work_items_per_run": 2,
            "queue_scopes": [],
        }}
        result, run, _ = self.run_controlled(discovery, unattended)
        self.assertFalse(result["jira_writes_enabled"])
        run.assert_not_called()
        unattended["controlled_write"]["queue_scopes"] = [{"organization": "ONSD", "project": "Project"}]
        refresh = deepcopy(discovery)
        refresh["candidates"][0]["is_terminal"] = True
        with patch.dict(os.environ, {"AZDO_ONSD_PAT": "test"}):
            result, run, _ = self.run_controlled(discovery, unattended, refresh=refresh)
        self.assertEqual(result["processed"], 0)
        run.assert_not_called()

    def test_per_organization_single_queue_and_unverified_terminal_fail_closed(self):
        self.configs = {"MBSD": {"organization_url": "https://example.invalid/mbsd"}}
        base = {"organization": self.configs["MBSD"]["organization_url"],
                "organization_prefix": "MBSD", "project": "Project",
                "classification": "NEW_CANDIDATE", "jira_issue_key": None,
                "title": "Synthetic", "reason_details": []}
        unattended = {"allow_jira_writes": True, "controlled_write": {
            "enabled": True, "mode": "per_organization", "max_work_items_per_run": 2,
            "queue_scopes": [{"organization": "MBSD", "project": "Project"}],
        }}
        discovery = {"candidates": [{**base, "work_item_id": 1},
                                    {**base, "work_item_id": 3, "is_terminal": False,
                                     "classification": "TRACKED_UPDATE", "jira_issue_key": "MBSD-3",
                                     "jira_target_states": {"MBSD-3": "REVIEW_REQUIRED"}},
                                    {**base, "work_item_id": 2, "is_terminal": False}],
                     "errors": [], "summary": {}}
        with patch.dict(os.environ, {"AZDO_MBSD_PAT": "test"}):
            result, run, _ = self.run_controlled(discovery, unattended)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(run.call_args.kwargs["target_override"]["work_item_ids"], ["2"])
        self.assertEqual(result["controlled_write"]["skipped_ineligible"][0]["work_item_id"], 1)
        self.assertEqual(result["controlled_write"]["blocked_review"][0]["work_item_id"], 3)

    def test_discovery_marks_terminal_tracked_items_without_changing_classification(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        candidate = discovery["candidates"][0]
        self.assertEqual(candidate["classification"], "TRACKED_UPDATE")
        self.assertTrue(candidate["is_terminal"])

    def test_changed_eligibility_or_mapping_blocks_before_write(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        for change in ("review", "missing", "different_jira", "different_project", "incomplete"):
            with self.subTest(change=change):
                refresh = deepcopy(discovery)
                if change == "review":
                    refresh["candidates"][0]["classification"] = "REVIEW_REQUIRED"
                elif change == "missing":
                    refresh["candidates"] = []
                elif change == "different_jira":
                    refresh["candidates"][0]["jira_issue_key"] = "SUP-999"
                elif change == "different_project":
                    refresh["candidates"][0]["project"] = "Engineering"
                else:
                    refresh["errors"] = ["incomplete"]
                result, run, _ = self.run_controlled(discovery, self.unattended(103), refresh=refresh)
                self.assertEqual(result["failed"], 0 if change == "review" else 1)
                if change == "review":
                    self.assertEqual(result["controlled_write"]["blocked_review"][0]["work_item_id"], 103)
                run.assert_not_called()

    def test_ambiguous_mbsd_ids_cannot_write_even_when_fully_configured(self):
        candidates = [
            {
                "organization": self.org,
                "organization_prefix": "SUP",
                "project": "Support Team",
                "work_item_id": work_item_id,
                "title": "Ambiguous MBSD association",
                "classification": "REVIEW_REQUIRED",
                "reason_details": ["ambiguous_or_missing_jira_mapping"],
                "jira_issue_key": None,
            }
            for work_item_id in (524142, 527011)
        ]
        discovery = {
            "candidates": candidates,
            "errors": [],
            "summary": {"review_required": 2},
        }
        unattended = {
            "allow_jira_writes": True,
            "controlled_write": {
                "enabled": True,
                "max_work_items_per_run": 2,
                "allowlist": [
                    {"organization": "SUP", "project": "Support Team", "work_item_id": item}
                    for item in (524142, 527011)
                ],
            },
        }
        result, run, _ = self.run_controlled(
            discovery, unattended, preview=False, allow=True,
        )
        run.assert_not_called()
        self.assertTrue(result["jira_writes_enabled"])
        self.assertEqual(result["processed"], 0)
        self.assertEqual(
            {item["work_item_id"] for item in result["controlled_write"]["blocked_review"]},
            {524142, 527011},
        )

    def test_terminal_or_unchanged_on_revalidation_is_skipped(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        for classification in ("UNCHANGED_TRACKED", "EXCLUDED_TERMINAL"):
            with self.subTest(classification=classification):
                refreshed = deepcopy(discovery)
                refreshed["candidates"][0]["classification"] = classification
                result, run, _ = self.run_controlled(discovery, self.unattended(103), refresh=refreshed)
                self.assertEqual(result["failed"], 0)
                self.assertEqual(result["controlled_write"]["skipped_ineligible"][0]["classification"], classification)
                run.assert_not_called()

    def test_real_rediscovery_blocks_new_item_closed_before_write(self):
        self.discover({101: self.item(101, tags="i3v")})
        self.monitor._fetch_work_items.side_effect = [
            {101: self.item(101, tags="i3v")},
            {101: self.item(101, state="Closed", tags="i3v")},
        ]
        runtime_config = Mock(queue_monitor=self.rules, ado_configs=self.configs,
                              config_path=Path(self.temporary.name) / "config.json",
                              unattended=self.unattended(101))
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "QueueMonitor", return_value=self.monitor))
            run = stack.enter_context(patch.object(sync_service, "_run_sync_once"))
            result = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        run.assert_not_called()
        self.assertEqual(result["controlled_write"]["skipped_ineligible"][0]["classification"], "EXCLUDED_TERMINAL")

    def test_revoked_authorization_is_reloaded_before_write(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        def revoke():
            sync_service.RUNTIME.config = Mock(unattended={"allow_jira_writes": False})
        self.reload_config.side_effect = revoke
        result, run, _ = self.run_controlled(discovery, self.unattended(101))
        self.assertEqual(result["failed"], 1)
        run.assert_not_called()

    def test_authorization_revoked_during_revalidation_is_blocked(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        def reloaded():
            if self.reload_config.call_count == 2:
                sync_service.RUNTIME.config = Mock(unattended={"allow_jira_writes": False})
        self.reload_config.side_effect = reloaded
        result, run, _ = self.run_controlled(discovery, self.unattended(101))
        self.assertEqual(result["failed"], 1)
        run.assert_not_called()

    def test_real_configuration_reload_blocks_revocation_during_discovery(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        path = Path(self.temporary.name) / "config.json"
        data = {"ado_configs": self.configs, "queue_monitor": self.rules,
                "jira": {"base_url": "https://jira.example.invalid", "email": "test@example.invalid"},
                "unattended": self.unattended(101)}
        path.write_text(json.dumps(data), encoding="utf-8")
        self.reload_config.side_effect = config.load_configuration
        with ExitStack() as stack:
            stack.enter_context(patch.object(config, "CONFIG_PATH", path))
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", None))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            config.load_configuration()
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            def discover(*_args, **kwargs):
                if not kwargs.get("advance_checkpoints", True):
                    data["unattended"]["controlled_write"]["enabled"] = False
                    path.write_text(json.dumps(data), encoding="utf-8")
                return discovery
            monitor.return_value.discover.side_effect = discover
            run = stack.enter_context(patch.object(sync_service, "_run_sync_once"))
            result = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual(result["failed"], 1)
        run.assert_not_called()

    def test_tracked_jira_mapping_must_match_authorized_prefix(self):
        self.mapping(103, "OTHER-103")
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        result, run, _ = self.run_controlled(discovery, self.unattended(103))
        self.assertEqual(result["failed"], 1)
        run.assert_not_called()

    def test_revalidation_does_not_change_checkpoint(self):
        self.discover({101: self.item(101, tags="i3v")})
        path = self.monitor.checkpoint_store.path
        before = path.read_bytes()
        result = self.monitor.discover(self.configs, self.rules, advance_checkpoints=False)
        self.assertEqual(result["checkpoints_advanced"], [])
        self.assertEqual(path.read_bytes(), before)

    def test_controlled_audit_records_partial_success_and_failure(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        sync_result = {
            "jira_issue_key": "SUP-101", "created": True,
            "summary": {"failure_count": 1, "posted_comments": 2, "uploaded_attachments": 1},
        }
        result, _, _ = self.run_controlled(discovery, self.unattended(101), sync_result=sync_result)
        audit = json.loads(self.ledger.export_run(sync_service.RUNTIME.run_id).read_text(encoding="utf-8"))
        controlled = audit["controlled_write"]
        self.assertEqual(result["failed"], 1)
        self.assertEqual(controlled["issues_created"], ["SUP-101"])
        self.assertEqual(controlled["comments_posted_or_reconciled"], 2)
        self.assertEqual(controlled["attachments_uploaded"], 1)
        self.assertEqual(controlled["final_status"], "completed_with_errors")
        self.assertEqual(controlled["failed_operations"][0]["work_item_id"], 101)

    def test_interrupted_audit_finalizes_without_rewriting_controlled_history(self):
        run_id = "interrupted-run"
        self.ledger.record_decision(
            run_id=run_id, jira_issue_key="UNATTENDED", event_type="controlled_write",
            decision="processing", details={"status": "processing", "issues_created": []},
        )
        self.ledger.record_decision(
            run_id=run_id, jira_issue_key="INTERRUPTED", event_type="run",
            decision="interrupted", details={"reason": "Keyboard interrupt"},
        )
        audit = json.loads(self.ledger.export_run(run_id).read_text(encoding="utf-8"))
        self.assertEqual(audit["controlled_write"]["status"], "interrupted")
        self.assertEqual(audit["controlled_write"]["final_status"], "interrupted")
        self.assertTrue(audit["controlled_write"]["partial_results_may_be_incomplete"])
        self.assertEqual(audit["decisions"][0]["details"]["status"], "processing")

    def test_created_issue_remains_in_audit_when_mapping_save_fails(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        unattended = self.unattended(101)
        runtime_config = Mock(queue_monitor=self.rules, ado_configs=self.configs,
                              config_path=Path(self.temporary.name) / "config.json",
                              unattended=unattended)
        def partial_creation(**_kwargs):
            self.ledger.set_creation_claim(
                self.org, "SUP", 101, "SUP", "ado-sup-101", "created_ledger_pending",
                jira_issue_key="SUP-101", run_id=sync_service.RUNTIME.run_id,
            )
            raise RuntimeError("The Jira issue was created but the ledger save failed.")
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service, "_run_sync_once", side_effect=partial_creation))
            result = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        audit = json.loads(self.ledger.export_run(sync_service.RUNTIME.run_id).read_text(encoding="utf-8"))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(audit["controlled_write"]["issues_created"], ["SUP-101"])
        self.assertEqual(audit["controlled_write"]["final_status"], "completed_with_errors")

    def test_classifies_terminal_tracking_reassignment_and_reopening(self):
        for item in (103, 104, 105, 106, 107, 108):
            self.mapping(item)
        self.watermark(107)
        self.ledger.complete_event(self.org, 108, "comment", "1", "SUP-999", "posted")
        items = {
            101: self.item(101, tags="i3v", assigned="Analyst"),
            102: self.item(102, state="Closed", tags="i3v"),
            103: self.item(103, state="Closed"),
            104: self.item(104, state="Done"),
            105: self.item(105),
            106: self.item(106, state="Active"),
            107: self.item(107, state="Resolved"),
            108: self.item(108, tags="i3v"),
            109: self.item(109, tags="i3verticals"),
            110: self.item(110, tags="i3v", item_type="Unmapped"),
        }
        result = self.discover(items, assigned=[101])
        self.assertEqual(result["errors"], [])
        found = {item["work_item_id"]: item for item in result["candidates"]}
        self.assertEqual({key: value["classification"] for key, value in found.items()}, {
            101: "NEW_CANDIDATE", 102: "EXCLUDED_TERMINAL",
            103: "TRACKED_UPDATE", 104: "TRACKED_UPDATE",
            105: "TRACKED_UPDATE", 106: "TRACKED_UPDATE",
            107: "UNCHANGED_TRACKED", 108: "REVIEW_REQUIRED", 110: "REVIEW_REQUIRED",
        })
        self.assertNotIn(109, found)
        self.assertEqual(result["summary"]["total_evaluated"], 10)
        self.assertEqual(result["summary"]["tracked_updates"], 4)
        self.assertEqual(result["summary"]["review_required"], 2)
        self.assertTrue({"assigned_user", "matching_tag:i3v", "changed_since_checkpoint"}
                        <= set(found[101]["reason_details"]))
        self.assertIn("previously_synchronized", found[105]["reason_details"])
        self.assertIn("missing_jira_issue_type_mapping", found[110]["reason_details"])

    def test_configured_wildcard_can_match_i3verticals(self):
        self.rules["rules"][0]["tags"] = ["i3v*"]
        result = self.discover({101: self.item(101, tags="i3verticals")})
        self.assertEqual(result["candidates"][0]["classification"], "NEW_CANDIDATE")

    def test_overlapping_rules_do_not_duplicate_candidates(self):
        self.rules["rules"].append(dict(self.rules["rules"][0]))
        result = self.discover({101: self.item(101, tags="i3v", assigned="Analyst")}, assigned=[101])
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["summary"]["total_evaluated"], 1)

    def test_partial_fetch_does_not_advance_existing_checkpoint(self):
        scope = "|".join(queue_monitor._identity(self.org, "Support Team", ""))
        original = {scope: "2026-12-01T00:00:00+00:00"}
        self.monitor.checkpoint_store.save_scopes(original)
        self.monitor._query_wiql = Mock(return_value=[101, 102])
        self.monitor._fetch_work_items = Mock(return_value={101: self.item(101, tags="i3v")})
        result = self.monitor.discover(self.configs, self.rules)
        self.assertTrue(result["errors"])
        self.assertEqual(self.monitor.checkpoint_store.load(), original)
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")
        self.assertEqual(result["summary"]["discovery_failures"], 1)
        recovered = self.discover({
            101: self.item(101, tags="i3v"), 102: self.item(102, tags="i3v")
        })
        self.assertFalse(recovered["errors"])
        self.assertNotEqual(self.monitor.checkpoint_store.load(), original)
        wiql = [call.args[3] for call in self.monitor._query_wiql.call_args_list]
        self.assertTrue(any("'2026-12-01'" in query for query in wiql))
        self.assertFalse(any("[System.State] NOT IN" in query for query in wiql))

    def test_corrupt_checkpoint_is_reported_without_replacement(self):
        path = self.monitor.checkpoint_store.path
        path.write_text("{", encoding="utf-8")
        result = self.monitor.discover(self.configs, self.rules)
        self.assertTrue(result["errors"])
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_audit_includes_classification_summary_and_reasons(self):
        result = self.discover({101: self.item(101, tags="i3v")})
        queue_monitor.record_discovery(self.ledger, "queue-test", result)
        export = json.loads(self.ledger.export_run("queue-test").read_text(encoding="utf-8"))
        self.assertEqual(export["queue_discovery"]["summary"]["new_candidates"], 1)
        self.assertIn("matching_tag:i3v", export["queue_discovery"]["candidates"][0]["reasons"])
        self.assertNotIn("test-token", json.dumps(export))

    def test_existing_synced_events_are_recognized_without_created_mapping(self):
        self.ledger.complete_event(self.org, 103, "comment", "1", "SUP-103", "posted")
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "TRACKED_UPDATE")

    def test_prior_ambiguous_match_requires_review_without_a_mapping(self):
        self.ledger.record_matching_decision(
            "prior", self.org, "Support Team", 108, None, "ambiguous_match",
            "source", candidates=["SUP-1", "SUP-2"],
        )
        result = self.discover({108: self.item(108, tags="i3v")})
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")
        self.assertIn("ambiguous_or_missing_jira_mapping", result["candidates"][0]["reason_details"])

    def test_attachment_only_update_groups_are_not_presented_as_jira_comments(self):
        groups = [
            {"category": "attachments", "marker": "[SYNCFORGE_GROUP:attachment]"},
            {"category": "technical_fields", "marker": "[SYNCFORGE_GROUP:field]"},
        ]
        filtered = sync_service._jira_comment_update_groups(groups)
        self.assertEqual(filtered, [groups[1]])

    def test_jira_key_case_and_historical_no_change_mapping_evidence(self):
        self.ledger.save_created_issue(self.org, "510628", "MBSD", "MBSD-165", "label")
        for item, key, status in (
            (510628, "MBSD-164", "no_changes"),
            (521905, "MBSD-100", "posted"),
            (521905, "mbsd-100", "existing"),
            (523155, "MBSD-144", "posted"),
            (523155, "mbsd-144", "existing"),
            (524142, "MBSD-142", "posted"),
            (524142, "MBSD-143", "posted"),
            (527011, "mbsd-124", "posted"),
            (527011, "mbsd-129", "posted"),
            (999999, "MBSD-999", "no_changes"),
        ):
            self.ledger.complete_event(self.org, item, "fields", "1", key, status)
        tracked = {
            entry["work_item_id"]: entry
            for entry in self.ledger.get_synchronized_work_items(self.org, "MBSD")
        }
        self.assertEqual(tracked["510628"]["jira_issue_key"], "MBSD-165")
        self.assertTrue(tracked["510628"]["review_required"])
        for item, key in ((521905, "MBSD-100"), (523155, "MBSD-144")):
            self.assertFalse(tracked[str(item)]["review_required"])
            self.assertEqual(tracked[str(item)]["jira_issue_key"], key)
        for item in (524142, 527011, 999999):
            self.assertTrue(tracked[str(item)]["review_required"])
            self.assertIsNone(tracked[str(item)]["jira_issue_key"])

    def approved_mbsd(self):
        associations = [
            {"project": "Business Functions", "work_item_id": 510628,
             "jira_issue_keys": ["MBSD-165"], "excluded_jira_issue_keys": ["MBSD-164"]},
            {"project": "Business Functions", "work_item_id": 524142,
             "jira_issue_keys": ["MBSD-142", "MBSD-143"]},
            {"project": "Business Functions", "work_item_id": 527011,
             "jira_issue_keys": ["MBSD-124", "MBSD-129"]},
        ]
        self.configs = {"MBSD": {"organization_url": self.org, "jira_associations": associations}}
        self.rules["rules"][0].update({
            "organization_prefix": "MBSD", "project": "Business Functions",
        })
        environment = patch.dict(os.environ, {"AZDO_MBSD_PAT": "test-token"})
        environment.start()
        self.addCleanup(environment.stop)
        return associations

    def test_explicit_associations_resolve_only_approved_evidence(self):
        associations = self.approved_mbsd()
        self.ledger.save_created_issue(self.org, 510628, "MBSD", "MBSD-165", "label")
        for item, key, status in (
            (510628, "MBSD-164", "no_changes"),
            (524142, "MBSD-142", "posted"), (524142, "MBSD-143", "posted"),
            (527011, "MBSD-124", "posted"), (527011, "MBSD-129", "posted"),
        ):
            self.ledger.complete_event(self.org, item, "fields", "1", key, status)
        result = self.discover({item: self.item(item) for item in (510628, 524142, 527011)})
        self.assertEqual(result["errors"], [])
        found = {item["work_item_id"]: item for item in result["candidates"]}
        for approval in associations:
            item = found[approval["work_item_id"]]
            self.assertEqual(item["classification"], "TRACKED_UPDATE")
            self.assertEqual(item["jira_issue_keys"], approval["jira_issue_keys"])
        self.assertNotIn("MBSD-164", found[510628]["jira_issue_keys"])

        self.ledger.complete_event(self.org, 524142, "fields", "2", "MBSD-999", "failed")
        self.ledger.set_creation_claim(self.org, "Business Functions", 527011, "MBSD",
                                       "marker", "creating")
        found = {item["work_item_id"]: item for item in self.discover({
            item: self.item(item) for item in (524142, 527011)
        })["candidates"]}
        self.assertEqual(found[524142]["classification"], "REVIEW_REQUIRED")
        self.assertEqual(found[527011]["classification"], "REVIEW_REQUIRED")
        self.ledger.save_created_issue(self.org, 510628, "MBSD", "MBSD-164", "label")
        candidate = self.discover({510628: self.item(510628)})["candidates"][0]
        self.assertEqual(candidate["classification"], "REVIEW_REQUIRED")

    def test_partial_failure_is_tracked_per_target_and_never_automated(self):
        self.approved_mbsd()
        for key in ("MBSD-142", "MBSD-143"):
            self.ledger.record_decision(
                run_id="prior", jira_issue_key=key, event_type="queue_watermark",
                decision="completed", source_org=self.org, work_item_id=524142,
                details={"revision": 3, "changed_date": "2026-12-13T10:00:00Z",
                         "comment_fingerprints": ado_client.comment_fingerprints([])},
            )
        self.ledger.complete_event(self.org, 524142, "fields", "3", "MBSD-143", "failed")
        discovery = self.discover({524142: self.item(524142)})
        candidate = discovery["candidates"][0]
        self.assertEqual(candidate["jira_target_states"], {
            "MBSD-142": "UNCHANGED_TRACKED", "MBSD-143": "TRACKED_UPDATE",
        })
        unattended = {
            "allow_jira_writes": True,
            "controlled_write": {
                "enabled": True, "max_work_items_per_run": 1,
                "allowlist": [{"organization": "MBSD", "project": "Business Functions",
                               "work_item_id": 524142}],
            },
        }
        result, run, _ = self.run_controlled(discovery, unattended)
        run.assert_not_called()
        self.assertEqual(result["controlled_write"]["skipped_ineligible"][0]["reason"],
                         "manual_multi_target_only")

        runtime_config = Mock(queue_monitor=self.rules, ado_configs=self.configs)
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service, "get_prompt_input", side_effect=["A", "MBSD-143"]))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            run = stack.enter_context(patch.object(sync_service, "_run_sync_once"))
            sync_service._run_queue_review()
        self.assertEqual(run.call_args.kwargs["target_override"]["jira_issue_key"], "MBSD-143")
        self.assertEqual(run.call_count, 1)

        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service, "get_prompt_input", side_effect=["A", "MBSD-143"]))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "_run_sync_once", side_effect=RuntimeError("failed")))
            with self.assertRaisesRegex(RuntimeError, "failed"):
                sync_service._run_queue_review()
        tracked = self.ledger.get_synchronized_work_items(
            self.org, "MBSD", config.validate_jira_associations("MBSD", self.configs["MBSD"]["jira_associations"])
        )
        states = next(item for item in tracked if item["work_item_id"] == "524142")["target_watermarks"]
        self.assertIsNotNone(states["MBSD-142"])
        self.assertIsNone(states["MBSD-143"])

        initially_single = deepcopy(discovery)
        initially_single["candidates"][0]["jira_issue_keys"] = ["MBSD-142"]
        initially_single["candidates"][0]["jira_issue_key"] = "MBSD-142"
        result, run, _ = self.run_controlled(initially_single, unattended, refresh=discovery)
        run.assert_not_called()
        self.assertEqual(result["failed"], 1)

    def test_associations_block_creation_and_validate_input(self):
        approvals = self.approved_mbsd()
        with patch.object(sync_service.RUNTIME, "config", Mock(ado_configs=self.configs)):
            with self.assertRaisesRegex(RuntimeError, "approved Jira associations"):
                sync_service._create_or_reuse_jira_issue("MBSD", 524142, "unused")
        invalid = [
            [{"project": "x", "work_item_id": 1, "jira_issue_keys": ["OTHER-1"]}],
            [{"project": "x", "work_item_id": 1, "jira_issue_keys": ["MBSD-1", "mbsd-1"]}],
            [{"project": "x", "work_item_id": 1, "jira_issue_keys": ["MBSD-1"],
              "excluded_jira_issue_keys": ["mbsd-1"]}],
            [approvals[0], approvals[0]],
        ]
        for entries in invalid:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                config.validate_jira_associations("MBSD", entries)

    def test_confirmed_onsd_association_blocks_duplicate_creation(self):
        self.configs = {"ONSD": {
            "organization_url": self.org,
            "jira_issue_type_mappings": {"Bug": "Incident"},
            "jira_associations": [{
                "project": "IRP Modernization",
                "work_item_id": 195512,
                "jira_issue_keys": ["ONSD-1582"],
            }],
        }}
        self.rules["rules"][0].update({
            "organization_prefix": "ONSD", "project": "IRP Modernization",
        })
        with patch.dict(os.environ, {"AZDO_ONSD_PAT": "test-token"}):
            candidate = self.discover({195512: self.item(195512)})["candidates"][0]
        self.assertEqual(candidate["classification"], "TRACKED_UPDATE")
        self.assertEqual(candidate["jira_issue_keys"], ["ONSD-1582"])
        with patch.object(sync_service.RUNTIME, "config", Mock(ado_configs=self.configs)):
            with patch.object(sync_service.jira_client, "create_jira_issue") as create:
                with self.assertRaisesRegex(RuntimeError, "approved Jira associations"):
                    sync_service._create_or_reuse_jira_issue("ONSD", 195512, "unused")
        create.assert_not_called()

    def test_creation_blocks_unverifiable_open_ended_revision(self):
        runtime_config = Mock(ado_configs=self.configs, update_grouping={"enabled": True})
        item = Mock()
        item.rev = 2
        item.fields = {"System.WorkItemType": "Bug", "System.Title": "Test issue"}
        response = Mock()
        response.json.return_value = {
            "rev": 2, "revisedDate": "9999-01-01T00:00:00Z",
            "fields": {"System.State": {"oldValue": "New", "newValue": "Active"}},
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            session = stack.enter_context(patch.object(sync_service.RUNTIME, "session"))
            session.get.return_value = response
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
            ))
            stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
            stack.enter_context(patch.object(sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_create_field_metadata",
                return_value=[{"fieldId": "summary", "required": True}],
            ))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            for source_date in (None, "2026-06-24", "9999-01-01T00:00:00Z"):
                with self.subTest(source_date=source_date):
                    if source_date is not None:
                        response.json.return_value["fields"]["System.ChangedDate"] = {"newValue": source_date}
                    with self.assertRaisesRegex(RuntimeError, "no valid source changed date"):
                        sync_service._create_or_reuse_jira_issue("SUP", 188526, "token", approved=True)
        create.assert_not_called()
        self.assertIsNone(self.ledger.get_creation_claim(self.org, "SUP", 188526, "SUP"))

    def test_creation_uses_preflight_revision_snapshot_after_ado_advances(self):
        runtime_config = Mock(
            ado_configs=self.configs, update_grouping={"enabled": True},
            failure_mode="continue",
        )
        item = Mock()
        item.rev = 2
        item.fields = {
            "System.WorkItemType": "Bug", "System.Title": "Test issue",
            "System.ChangedDate": "2026-06-24T15:46:59.607Z",
        }
        later_item = Mock()
        later_item.rev = 3
        later_item.fields = dict(item.fields, **{"System.ChangedDate": "2026-06-25T00:00:00Z"})
        later_item._links.additional_properties = {
            "workItemComments": {"href": "https://example.invalid"}
        }
        response = Mock()
        response.json.return_value = {
            "rev": 2, "revisedDate": "9999-01-01T00:00:00Z",
            "fields": {
                "System.ChangedDate": {"newValue": "2026-06-24T15:46:59.607Z"},
                "System.State": {"oldValue": "New", "newValue": "Active"},
                "System.Reason": {"oldValue": "New", "newValue": "In progress"},
            },
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            session = stack.enter_context(patch.object(sync_service.RUNTIME, "session"))
            session.get.return_value = response
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
            ))
            get_issue = stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data", return_value=("Item", [], [])
            ))
            create = stack.enter_context(patch.object(
                sync_service.jira_client, "create_jira_issue", return_value="SUP-188526"
            ))
            stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
            stack.enter_context(patch.object(sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_create_field_metadata",
                return_value=[{"fieldId": "summary", "required": True}],
            ))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = later_item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=[]))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            post = stack.enter_context(patch.object(
                sync_service, "_post_or_reconcile_comment", return_value=({"id": "jira-1"}, "posted"),
            ))
            result = sync_service._run_sync_once(
                {"mode": "bulk_create", "prefix": "SUP", "work_item_ids": ["188526"]},
                approved=True, unattended=True,
            )
            self.assertEqual(result["summary"]["failure_count"], 0)
            create.assert_called_once()
            post.assert_called_once()
            session.get.assert_called_once()
            tracked = self.ledger.get_synchronized_work_items(self.org, "SUP")
            self.assertEqual(tracked[0]["watermark"]["revision"], 2)

            first_body = post.call_args.args[2]
            get_issue.return_value = ("Item", [], [{"id": "jira-1", "body": first_body}])
            revised_response = Mock()
            revised_response.json.return_value = {
                **response.json.return_value,
                "revisedDate": "2026-06-25T00:00:00Z",
            }
            next_response = Mock()
            next_response.json.return_value = {"rev": 3, "fields": {}}
            session.get.side_effect = [revised_response, next_response]
            result = sync_service._run_sync_once(
                {"mode": "sync", "jira_issue_key": "SUP-188526", "work_item_ids": ["188526"]},
                approved=True, unattended=True,
            )
            self.assertEqual(result["summary"]["failure_count"], 0)
            post.assert_called_once()
            tracked = self.ledger.get_synchronized_work_items(self.org, "SUP")
            self.assertEqual(tracked[0]["watermark"]["revision"], 3)

            self.ledger.connection.execute("DELETE FROM event_comment_mappings")
            self.ledger.connection.execute("DELETE FROM grouped_comments")
            self.ledger.connection.execute(
                "DELETE FROM sync_events WHERE event_type IN ('fields', 'state')"
            )
            self.ledger.connection.commit()
            session.get.side_effect = [revised_response, next_response]
            result = sync_service._run_sync_once(
                {"mode": "sync", "jira_issue_key": "SUP-188526", "work_item_ids": ["188526"]},
                approved=True, unattended=True,
            )
            self.assertGreater(result["summary"]["failure_count"], 0)
            post.assert_called_once()
            missing_source_response = Mock()
            missing_source_response.json.return_value = {
                **revised_response.json.return_value,
                "fields": {
                    key: value for key, value in revised_response.json.return_value["fields"].items()
                    if key != "System.ChangedDate"
                },
            }
            session.get.side_effect = [missing_source_response, next_response]
            result = sync_service._run_sync_once(
                {"mode": "sync", "jira_issue_key": "SUP-188526", "work_item_ids": ["188526"]},
                approved=True, unattended=True,
            )
            self.assertGreater(result["summary"]["failure_count"], 0)
            post.assert_called_once()
            session.get.side_effect = [response, next_response]
            result = sync_service._run_sync_once(
                {"mode": "sync", "jira_issue_key": "SUP-188526", "work_item_ids": ["188526"]},
                approved=True, unattended=True,
            )
        self.assertGreater(result["summary"]["failure_count"], 0)
        post.assert_called_once()

    def test_padded_work_item_ids_cannot_bypass_associations_or_ledger(self):
        approvals = self.approved_mbsd()
        self.assertEqual(config.parse_bulk_work_item_ids("0524142,524142"), ["524142"])
        with patch.object(sync_service.RUNTIME, "config", Mock(ado_configs=self.configs)):
            with self.assertRaisesRegex(RuntimeError, "approved Jira associations"):
                sync_service._create_or_reuse_jira_issue("MBSD", "0524142", "unused")
        self.ledger.save_created_issue(self.org, "0524142", "MBSD", "MBSD-142", "label")
        self.assertEqual(self.ledger.get_created_issue(self.org, 524142, "MBSD")["jira_issue_key"], "MBSD-142")
        self.ledger.set_creation_claim(self.org, "Business Functions", "0524142",
                                       "MBSD", "label", "creating")
        self.assertEqual(self.ledger.get_creation_claim(self.org, "Business Functions", 524142, "MBSD")["status"],
                         "creating")
        tracked = self.ledger.get_synchronized_work_items(
            self.org, "MBSD", config.validate_jira_associations("MBSD", approvals)
        )
        item = next(item for item in tracked if item["work_item_id"] == "524142")
        self.assertTrue(item["review_required"])
        self.ledger.save_created_issue(self.org, "524142", "MBSD", "MBSD-143", "label")
        with self.assertRaisesRegex(RuntimeError, "Conflicting Jira mappings"):
            self.ledger.get_created_issue(self.org, "0524142", "MBSD")

    def test_padded_legacy_claim_blocks_duplicate_creation(self):
        self.configs["SUP"]["jira_associations"] = []
        self.ledger.set_creation_claim(self.org, "SUP", "0524142", "SUP", "label", "creating")
        runtime_config = Mock(ado_configs=self.configs)
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", None))
            lookup = stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
            ))
            fetch = stack.enter_context(patch.object(sync_service, "_get_ado_work_item"))
            with self.assertRaisesRegex(RuntimeError, "unresolved Jira creation claim"):
                sync_service._create_or_reuse_jira_issue("SUP", "0524142", "unused")
        self.assertEqual(lookup.call_args.args[1:3], (
            "ado-sup-524142", f"{self.org}/_workitems/edit/524142",
        ))
        fetch.assert_not_called()

    def test_creation_claim_is_exclusive_for_equivalent_ids(self):
        other = SyncLedger(self.ledger.database_path, self.ledger.audit_dir)
        self.addCleanup(other.close)
        self.assertIsNone(self.ledger.get_creation_claim(self.org, "SUP", 524142, "SUP"))
        self.assertIsNone(other.get_creation_claim(self.org, "SUP", 524142, "SUP"))
        self.assertTrue(self.ledger.try_begin_creation(
            self.org, "SUP", "0524142", "SUP", "label", "first"
        ))
        self.assertFalse(other.try_begin_creation(
            self.org, "sup", 524142, "sup", "label", "second"
        ))
        claim = self.ledger.get_creation_claim(self.org, "SUP", 524142, "SUP")
        self.assertEqual((claim["run_id"], claim["status"]), ("first", "creating"))

    def test_simultaneous_equivalent_creation_claims_have_one_winner(self):
        barrier = threading.Barrier(2)

        def claim(project):
            ledger = SyncLedger(self.ledger.database_path, self.ledger.audit_dir)
            try:
                barrier.wait(timeout=10)
                return ledger.try_begin_creation(
                    self.org, project, "0524142", project, "label", project
                )
            finally:
                ledger.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, ("SUP", "sup")))
        self.assertEqual(sorted(results), [False, True])

    def test_verified_stale_claim_replacement_is_compare_and_swap(self):
        self.ledger.set_creation_claim(
            self.org, "SUP", "0524142", "SUP", "label", "created",
            jira_issue_key="SUP-1", run_id="old",
        )
        stale = self.ledger.get_creation_claim(self.org, "SUP", 524142, "SUP")
        changed = dict(stale, run_id="different")
        self.assertFalse(self.ledger.try_begin_creation(
            self.org, "SUP", 524142, "SUP", "label", "new", stale_claim=changed
        ))
        self.assertTrue(self.ledger.try_begin_creation(
            self.org, "SUP", 524142, "SUP", "label", "new", stale_claim=stale
        ))
        self.assertFalse(self.ledger.try_begin_creation(
            self.org, "SUP", 524142, "SUP", "label", "other", stale_claim=stale
        ))
        claim = self.ledger.get_creation_claim(self.org, "SUP", 524142, "SUP")
        self.assertEqual((claim["work_item_id"], claim["run_id"], claim["jira_issue_key"]),
                         ("524142", "new", None))

    def test_concurrent_claim_blocks_manual_and_automatic_jira_creation(self):
        item = Mock()
        item.rev = 1
        item.fields = {"System.WorkItemType": "Bug", "System.Title": "Test"}
        for approved in (False, True):
            with self.subTest(approved=approved), ExitStack() as stack:
                ledger = Mock()
                ledger.get_created_issue.return_value = None
                ledger.get_creation_claim.return_value = None
                ledger.try_begin_creation.return_value = False
                stack.enter_context(patch.object(sync_service.RUNTIME, "config", Mock(ado_configs=self.configs)))
                stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
                stack.enter_context(patch.object(
                    sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
                ))
                stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
                stack.enter_context(patch.object(
                    sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}
                ))
                stack.enter_context(patch.object(
                    sync_service.jira_client, "get_jira_issue_create_field_metadata",
                    return_value=[{"fieldId": "summary", "required": True}],
                ))
                stack.enter_context(patch.object(sync_service, "_confirm_jira_issue_creation", return_value=True))
                create = stack.enter_context(patch.object(sync_service, "_create_jira_issue_with_required_fields"))
                with self.assertRaisesRegex(RuntimeError, "concurrent or changed"):
                    sync_service._create_or_reuse_jira_issue("SUP", 101, "unused", approved=approved)
                create.assert_not_called()

    def test_uncertain_manual_and_automatic_creation_cannot_retry_a_post(self):
        item = Mock()
        item.rev = 1
        item.fields = {"System.WorkItemType": "Bug", "System.Title": "Test"}
        for approved, item_id in ((False, 101), (True, 102)):
            with self.subTest(approved=approved), ExitStack() as stack:
                stack.enter_context(patch.object(sync_service.RUNTIME, "config", Mock(ado_configs=self.configs)))
                stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
                stack.enter_context(patch.object(
                    sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
                ))
                stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
                stack.enter_context(patch.object(
                    sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}
                ))
                stack.enter_context(patch.object(
                    sync_service.jira_client, "get_jira_issue_create_field_metadata",
                    return_value=[{"fieldId": "summary", "required": True}],
                ))
                stack.enter_context(patch.object(sync_service, "_confirm_jira_issue_creation", return_value=True))
                create = stack.enter_context(patch.object(
                    sync_service, "_create_jira_issue_with_required_fields",
                    side_effect=requests.ConnectionError("uncertain response"),
                ))
                with self.assertRaises(requests.ConnectionError):
                    sync_service._create_or_reuse_jira_issue("SUP", item_id, "unused", approved=approved)
                with self.assertRaisesRegex(RuntimeError, "unresolved Jira creation claim"):
                    sync_service._create_or_reuse_jira_issue("SUP", item_id, "unused", approved=approved)
                create.assert_called_once()

    def test_configured_deployed_state_excludes_new_but_not_tracked_items(self):
        self.rules["rules"][0]["terminal_states"] = [
            *queue_monitor.DEFAULT_TERMINAL_STATES, "Deployed",
        ]
        self.mapping(102)
        result = self.discover({
            101: self.item(101, state="Deployed", tags="i3v"),
            102: self.item(102, state="Deployed", tags="i3v"),
            103: self.item(103, state="Active", tags="i3v"),
        })
        classifications = {x["work_item_id"]: x["classification"] for x in result["candidates"]}
        self.assertEqual(classifications, {
            101: "EXCLUDED_TERMINAL", 102: "TRACKED_UPDATE", 103: "NEW_CANDIDATE",
        })

    def test_creation_checks_padded_matches_even_if_exact_marker_exists(self):
        runtime_config = Mock(
            ado_configs=self.configs, jira_base_url="https://jira.example",
            jira_email="user@example.invalid",
        )
        first = Mock()
        first.json.return_value = {
            "isLast": False, "nextPageToken": "second",
            "issues": [{"key": "SUP-1", "fields": {
                "labels": ["ado-sup-524142"], "description": None,
            }}],
        }
        second = Mock()
        second.json.return_value = {
            "isLast": True, "issues": [{"key": "SUP-2", "fields": {
                "labels": ["ado-sup-0524142"], "description": None,
            }}],
        }
        session = Mock()
        session.get.side_effect = [first, second]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", session))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            result = sync_service._create_or_reuse_jira_issue("SUP", "0524142", "unused")
        self.assertEqual(result, (None, False))
        create.assert_not_called()
        self.assertIsNone(self.ledger.get_created_issue(self.org, 524142, "SUP"))

    def test_single_padded_jira_marker_is_reused_without_ledger_mapping(self):
        runtime_config = Mock(
            ado_configs=self.configs, jira_base_url="https://jira.example",
            jira_email="user@example.invalid",
        )
        response = Mock()
        response.json.return_value = {
            "isLast": True, "issues": [{"key": "SUP-2", "fields": {
                "labels": ["ado-sup-0524142"], "description": None,
            }}],
        }
        session = Mock()
        session.get.return_value = response
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", session))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            result = sync_service._create_or_reuse_jira_issue("SUP", 524142, "unused", preview_only=True)
        self.assertEqual(result, ("SUP-2", True))
        create.assert_not_called()
        self.assertIsNone(self.ledger.get_created_issue(self.org, 524142, "SUP"))

    def test_existing_mapping_is_not_reused_when_marker_scan_fails(self):
        self.ledger.save_created_issue(self.org, 524142, "SUP", "SUP-1", "label")
        runtime_config = Mock(ado_configs=self.configs)
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", Mock()))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data", return_value=("Item", [], [])
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_label", return_value=[]
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference",
                side_effect=RuntimeError("pagination incomplete"),
            ))
            with self.assertRaisesRegex(RuntimeError, "verify"):
                sync_service._create_or_reuse_jira_issue("SUP", 524142, "unused")

    def test_creation_claim_is_not_reused_when_marker_scan_fails(self):
        self.ledger.set_creation_claim(
            self.org, "SUP", 524142, "SUP", "label", "created", jira_issue_key="SUP-1"
        )
        runtime_config = Mock(ado_configs=self.configs)
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data", return_value=("Item", [], [])
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference",
                side_effect=RuntimeError("pagination incomplete"),
            ))
            with self.assertRaisesRegex(RuntimeError, "verify"):
                sync_service._create_or_reuse_jira_issue("SUP", 524142, "unused")
        self.assertIsNone(self.ledger.get_created_issue(self.org, 524142, "SUP"))

    def test_stale_mapping_is_preserved_if_marker_scan_fails(self):
        self.ledger.save_created_issue(self.org, 524142, "SUP", "SUP-1", "label")
        response = requests.Response()
        response.status_code = 404
        runtime_config = Mock(ado_configs=self.configs)
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data",
                side_effect=requests.HTTPError("missing", response=response),
            ))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference",
                side_effect=RuntimeError("pagination incomplete"),
            ))
            with self.assertRaisesRegex(RuntimeError, "verify"):
                sync_service._create_or_reuse_jira_issue("SUP", 524142, "unused")
        self.assertEqual(self.ledger.get_created_issue(self.org, 524142, "SUP")["jira_issue_key"], "SUP-1")

    def test_review_on_one_target_preserves_and_limits_other_target(self):
        self.approved_mbsd()
        self.comments.return_value = [{"id": 1, "text": "edited"}]
        self.ledger.record_decision(
            run_id="prior", jira_issue_key="MBSD-142", event_type="queue_watermark",
            decision="completed", source_org=self.org, work_item_id=524142,
            details={"revision": 3, "changed_date": "2026-12-13T10:00:00Z",
                     "comment_fingerprints": ado_client.comment_fingerprints([{"id": 1, "text": "original"}])},
        )
        discovery = self.discover({524142: self.item(524142)})
        candidate = discovery["candidates"][0]
        self.assertEqual(candidate["jira_target_states"], {
            "MBSD-142": "REVIEW_REQUIRED", "MBSD-143": "TRACKED_UPDATE",
        })
        self.rules["rules"].append(deepcopy(self.rules["rules"][0]))
        overlapping = self.discover({524142: self.item(524142)})["candidates"][0]
        self.assertEqual(overlapping["jira_target_states"], candidate["jira_target_states"])
        self.rules["rules"].pop()
        runtime_config = Mock(queue_monitor=self.rules, ado_configs=self.configs)
        for choice, expected in (("MBSD-142", None), ("MBSD-143", "MBSD-143")):
            with self.subTest(choice=choice), ExitStack() as stack:
                stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
                stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
                monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
                monitor.return_value.discover.return_value = discovery
                stack.enter_context(patch.object(sync_service, "get_prompt_input", side_effect=["A", choice]))
                stack.enter_context(patch.object(sync_service, "update_run_state"))
                run = stack.enter_context(patch.object(sync_service, "_run_sync_once"))
                sync_service._run_queue_review()
                if expected is None:
                    run.assert_not_called()
                else:
                    self.assertEqual(run.call_args.kwargs["target_override"]["jira_issue_key"], expected)
        unattended = {
            "allow_jira_writes": True,
            "controlled_write": {
                "enabled": True, "max_work_items_per_run": 1,
                "allowlist": [{"organization": "MBSD", "project": "Business Functions",
                               "work_item_id": 524142}],
            },
        }
        _, run, _ = self.run_controlled(discovery, unattended)
        run.assert_not_called()
        self.ledger.complete_event(self.org, 524142, "fields", "9", "MBSD-999", "failed")
        conflicted = self.discover({524142: self.item(524142)})["candidates"][0]
        self.assertEqual(conflicted["classification"], "REVIEW_REQUIRED")
        self.assertEqual(conflicted["jira_target_states"], {})

    def test_project_mismatch_and_unresolved_matching_failure_require_review(self):
        self.approved_mbsd()
        self.rules["rules"][0]["project"] = "Another Project"
        result = self.discover({524142: self.item(524142)})
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")
        self.rules["rules"][0]["project"] = "Business Functions"
        self.ledger.record_matching_decision(
            "prior", self.org, "Business Functions", 524142, None,
            "matching_failure", "source", candidates=[], details={},
        )
        result = self.discover({524142: self.item(524142)})
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")

    def test_unapproved_foreign_jira_project_requires_review(self):
        self.approved_mbsd()
        self.ledger.complete_event(self.org, 524142, "fields", "1", "OTHER-1", "failed")
        result = self.discover({524142: self.item(524142)})
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")

    def test_watermark_invalidation_uses_case_insensitive_jira_identity(self):
        self.mapping(103)
        self.watermark(103)
        self.ledger.record_decision(
            run_id="failed", jira_issue_key="sup-103", event_type="queue_watermark",
            decision="invalidated", source_org=self.org, work_item_id=103,
        )
        tracked = self.ledger.get_synchronized_work_items(self.org, "sup")
        self.assertEqual(len(tracked), 1)
        self.assertEqual(tracked[0]["jira_issue_key"], "SUP-103")
        self.assertIsNone(tracked[0]["watermark"])

    def test_latest_case_variant_controls_pending_revision_and_watermark(self):
        self.mapping(103)
        self.watermark(103)
        self.ledger.complete_event(self.org, 103, "fields", "2", "sup-103", "failed")
        self.ledger.complete_event(self.org, 103, "fields", "2", "SUP-103", "posted",
                                   target_id="comment-2")
        tracked = self.ledger.get_synchronized_work_items(self.org, "SUP")[0]
        self.assertIsNotNone(tracked["watermark"])
        self.assertEqual(self.ledger.get_field_revisions_to_check(self.org, 103, "SUP-103", 2), [])
        self.ledger.complete_event(self.org, 103, "fields", "2", "sup-103", "failed")
        tracked = self.ledger.get_synchronized_work_items(self.org, "SUP")[0]
        self.assertIsNone(tracked["watermark"])
        self.assertEqual(self.ledger.get_field_revisions_to_check(self.org, 103, "SUP-103", 2), [2])

    def test_missing_revision_is_review_and_does_not_advance_checkpoint(self):
        self.mapping(103)
        item = self.item(103, state="Closed")
        del item["fields"]["System.Rev"]
        result = self.discover({103: item}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")
        self.assertTrue(result["errors"])
        self.assertFalse(self.monitor.checkpoint_store.path.exists())

    def test_pending_ledger_event_prevents_unchanged_classification(self):
        self.mapping(103)
        self.watermark(103)
        self.ledger.complete_event(self.org, 103, "comment", "1", "SUP-103", "failed")
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "TRACKED_UPDATE")
        self.ledger.complete_event(self.org, 103, "comment", "1", "SUP-103", "posted")
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "UNCHANGED_TRACKED")

    def test_comment_change_without_revision_change_requires_update(self):
        self.mapping(103)
        self.watermark(103)
        self.comments.return_value = [{"id": 5, "text": "new comment", "version": 1}]
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "TRACKED_UPDATE")

    def test_edited_or_deleted_comment_requires_review(self):
        self.mapping(103)
        old = [{"commentId": 5, "text": "before", "version": 1}]
        self.ledger.record_decision(
            run_id="prior", jira_issue_key="SUP-103", event_type="queue_watermark",
            decision="completed", source_org=self.org, work_item_id=103,
            details={
                "revision": 3, "changed_date": "2026-12-13T10:00:00Z",
                "comment_fingerprints": ado_client.comment_fingerprints(old),
            },
        )
        for comments in ([{"id": 5, "text": "after", "version": 2}], []):
            with self.subTest(comments=comments):
                self.comments.return_value = comments
                result = self.discover({103: self.item(103, revision=4)}, tags=[])
                self.assertEqual(result["candidates"][0]["classification"], "REVIEW_REQUIRED")
                self.assertIn("edited_or_removed_ado_comment", result["candidates"][0]["reason_details"])

    def test_legacy_watermark_without_comment_fingerprint_requires_update(self):
        self.mapping(103)
        self.ledger.record_decision(
            run_id="prior", jira_issue_key="SUP-103", event_type="queue_watermark",
            decision="completed", source_org=self.org, work_item_id=103,
            details={"revision": 3, "changed_date": "2026-12-13T10:00:00Z"},
        )
        result = self.discover({103: self.item(103)}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "TRACKED_UPDATE")
        self.comments.assert_not_called()

    def test_comment_discovery_failure_does_not_advance_checkpoint(self):
        self.mapping(103)
        self.watermark(103)
        self.comments.side_effect = requests.RequestException("unavailable")
        result = self.discover({103: self.item(103)}, tags=[])
        self.assertTrue(result["errors"])
        self.assertFalse(self.monitor.checkpoint_store.path.exists())

    def test_comment_pagination_and_incomplete_response(self):
        first = Mock(headers={})
        first.json.return_value = {
            "comments": [{"commentId": 1, "text": "one"}],
            "continuationToken": "next", "totalCount": 2,
        }
        second = Mock(headers={})
        second.json.return_value = {
            "comments": [{"id": 2, "text": "two"}], "totalCount": 2,
        }
        session = Mock()
        session.get.side_effect = [first, second]
        with patch.object(ado_client.RUNTIME, "session", session):
            comments = ado_client._load_work_item_comments("https://example.invalid", "test-token")
        self.assertEqual(len(comments), 2)
        self.assertEqual(session.get.call_args_list[1].kwargs["params"]["continuationToken"], "next")
        first.json.return_value = {"comments": [], "totalCount": 1}
        session.get.side_effect = None
        session.get.return_value = first
        with patch.object(ado_client.RUNTIME, "session", session):
            with self.assertRaises(RuntimeError):
                ado_client._load_work_item_comments("https://example.invalid", "test-token")

    def test_failed_sync_invalidates_existing_watermark(self):
        self.watermark(103)
        self.ledger.record_decision(
            run_id="failed", jira_issue_key="SUP-103", event_type="queue_watermark",
            decision="invalidated", source_org=self.org, work_item_id=103,
        )
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        self.assertEqual(result["candidates"][0]["classification"], "TRACKED_UPDATE")

    def test_work_item_fetch_uses_200_item_batches_and_encoded_project(self):
        def get(_url, **kwargs):
            ids = [int(value) for value in kwargs["params"]["ids"].split(",")]
            response = Mock()
            response.json.return_value = {"value": [self.item(value) for value in ids]}
            return response
        session = Mock()
        session.get.side_effect = get
        with patch.object(queue_monitor.RUNTIME, "session", session):
            result = self.monitor._fetch_work_items(self.org, "Support Team", "test-token", list(range(1, 402)))
        self.assertEqual(len(result), 401)
        self.assertEqual(session.get.call_count, 3)
        self.assertTrue(all("Support%20Team" in call.args[0] for call in session.get.call_args_list))

    def test_wiql_limit_fails_instead_of_truncating(self):
        response = Mock()
        response.headers = {}
        response.json.return_value = {"workItems": [{"id": n} for n in range(20000)]}
        session = Mock()
        session.post.return_value = response
        with patch.object(queue_monitor.RUNTIME, "session", session):
            with self.assertRaisesRegex(RuntimeError, "result limit"):
                self.monitor._query_wiql(self.org, "Support Team", "test-token", "SELECT")

    def test_preview_does_not_process_candidates_or_complete_ledger_events(self):
        result = self.discover({101: self.item(101, tags="i3v")})
        runtime_config = Mock()
        runtime_config.queue_monitor = self.rules
        runtime_config.ado_configs = self.configs
        runtime_config.config_path = Path(self.temporary.name) / "config.json"
        runtime_config.unattended = self.unattended(101)
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", self.ledger):
                with patch.object(sync_service, "QueueMonitor") as monitor:
                    monitor.return_value.discover.return_value = result
                    with patch.object(sync_service, "_run_sync_once", return_value={"summary": {}}) as run:
                        with patch.object(sync_service.jira_client, "create_jira_issue") as create:
                            with patch("builtins.print") as output:
                                preview = sync_service.run_unattended_monitor(
                                    preview_only=True, allow_jira_writes=True
                                )
        self.assertEqual(preview["processed"], 0)
        self.assertIn("Jira writes disabled", output.call_args_list[0].args[0])
        run.assert_not_called()
        create.assert_not_called()
        self.assertEqual(self.ledger.get_synchronized_work_items(self.org, "SUP"), [])

    def test_automated_processing_skips_unchanged_terminal_and_review(self):
        for item in (103, 107, 108):
            self.mapping(item)
        self.watermark(107)
        self.ledger.complete_event(self.org, 108, "comment", "1", "SUP-999", "posted")
        items = {
            101: self.item(101, tags="i3v"),
            102: self.item(102, state="Closed", tags="i3v"),
            103: self.item(103, state="Closed"),
            107: self.item(107, state="Done"),
            108: self.item(108),
        }
        result = self.discover(items)
        runtime_config = Mock()
        runtime_config.queue_monitor = self.rules
        runtime_config.ado_configs = self.configs
        runtime_config.config_path = Path(self.temporary.name) / "config.json"
        runtime_config.unattended = self.unattended(101, 103, limit=2)
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", self.ledger):
                with patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}):
                    with patch.object(sync_service, "QueueMonitor") as monitor:
                        monitor.return_value.discover.return_value = result
                        with patch.object(sync_service, "_run_sync_once", return_value={"summary": {}}) as run:
                            output = sync_service.run_unattended_monitor(
                                preview_only=False, allow_jira_writes=True
                            )
        self.assertEqual(output["processed"], 2)
        self.assertEqual(run.call_count, 2)
        targets = [call.kwargs["target_override"] for call in run.call_args_list]
        self.assertIn({"mode": "sync", "jira_issue_key": "SUP-103", "work_item_ids": ["103"]}, targets)
        self.assertIn({"mode": "bulk_create", "prefix": "SUP", "work_item_ids": ["101"]}, targets)

    def test_incomplete_discovery_records_audit_and_never_processes(self):
        result = {
            "candidates": [], "errors": ["incomplete"],
            "summary": queue_monitor.classification_summary([], ["incomplete"]),
        }
        runtime_config = Mock()
        runtime_config.queue_monitor = self.rules
        runtime_config.ado_configs = self.configs
        runtime_config.config_path = Path(self.temporary.name) / "config.json"
        runtime_config.unattended = self.unattended(101)
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", self.ledger):
                with patch.object(sync_service, "QueueMonitor") as monitor:
                    monitor.return_value.discover.return_value = result
                    with patch.object(sync_service, "_run_sync_once") as run:
                        with self.assertRaisesRegex(RuntimeError, "1 error"):
                            sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        run.assert_not_called()
        audit = json.loads(self.ledger.export_run(sync_service.RUNTIME.run_id).read_text(encoding="utf-8"))
        self.assertEqual(audit["queue_discovery"]["summary"]["discovery_failures"], 1)

    def test_failed_automated_item_is_not_counted_as_processed(self):
        self.mapping(103)
        self.watermark(103, revision=2)
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock()
        runtime_config.queue_monitor = self.rules
        runtime_config.ado_configs = self.configs
        runtime_config.config_path = Path(self.temporary.name) / "config.json"
        runtime_config.unattended = self.unattended(103)
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", self.ledger):
                with patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}):
                    with patch.object(sync_service, "QueueMonitor") as monitor:
                        monitor.return_value.discover.return_value = result
                        with patch.object(sync_service, "_run_sync_once",
                                          return_value={"summary": {"failure_count": 1}}):
                            output = sync_service.run_unattended_monitor(
                                preview_only=False, allow_jira_writes=True
                            )
        self.assertEqual((output["processed"], output["failed"]), (0, 1))
        self.assertIsNone(self.ledger.get_synchronized_work_items(self.org, "SUP")[0]["watermark"])

    def test_manual_review_uses_known_jira_mapping_for_tracked_item(self):
        self.mapping(103)
        result = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock()
        runtime_config.queue_monitor = self.rules
        runtime_config.ado_configs = self.configs
        with patch.object(sync_service.RUNTIME, "config", runtime_config):
            with patch.object(sync_service.RUNTIME, "ledger", self.ledger):
                with patch.object(sync_service, "QueueMonitor") as monitor:
                    monitor.return_value.discover.return_value = result
                    with patch.object(sync_service, "update_run_state"):
                        with patch.object(sync_service, "_run_sync_once") as run:
                            with patch("builtins.input", return_value="A"):
                                sync_service._run_queue_review()
        run.assert_called_once_with(target_override={
            "mode": "sync", "jira_issue_key": "SUP-103", "work_item_ids": ["103"],
        })

    def test_only_successful_sync_records_watermark(self):
        runtime_config = Mock()
        runtime_config.ado_configs = self.configs
        runtime_config.update_grouping = {"enabled": False}
        runtime_config.failure_mode = "continue"
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        for fail in (True, False):
            with self.subTest(fail=fail):
                with ExitStack() as stack:
                    stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
                    stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
                    stack.enter_context(patch.dict(os.environ, {
                        "JIRA_API_TOKEN": "test-token", "AZDO_SUP_PAT": "test-token",
                    }))
                    stack.enter_context(patch.object(sync_service, "update_run_state"))
                    stack.enter_context(patch.object(sync_service, "write_comments_csv"))
                    stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                                     return_value=("No ID in summary", [], [])))
                    connection = stack.enter_context(patch.object(sync_service, "Connection"))
                    connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
                    stack.enter_context(patch.object(
                        sync_service.ado_client, "get_work_item_comments",
                        side_effect=requests.RequestException("unavailable") if fail else None,
                        return_value=[],
                    ))
                    stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
                    stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
                    result = sync_service._run_sync_once(
                        target_override={"mode": "sync", "jira_issue_key": "SUP-103",
                                         "work_item_ids": ["103"]},
                        approved=True, unattended=True,
                    )
                self.assertEqual(bool(result["summary"]["failure_count"]), fail)
                tracked = self.ledger.get_synchronized_work_items(self.org, "SUP")
                if fail:
                    self.assertTrue(tracked[0]["review_required"])
                else:
                    self.assertEqual(tracked[0]["watermark"]["revision"], 3)
                    self.assertEqual(
                        tracked[0]["watermark"]["comment_fingerprints"],
                        ado_client.comment_fingerprints([]),
                    )

    def test_grouped_sync_posts_only_new_comment_after_standalone_history(self):
        runtime_config = Mock()
        runtime_config.ado_configs = self.configs
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.failure_mode = "continue"
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        self.ledger.complete_event(self.org, 103, "comment", "1", "sup-103",
                                   "posted", target_id="jira-old")
        self.ledger.complete_event(self.org, 103, "comment", "1", "SUP-103", "failed")
        comments = [
            {"id": 1, "text": "old comment", "createdDate": "2026-12-13T10:00:00Z"},
            {"id": 2, "text": "new comment", "createdDate": "2026-12-13T10:01:00Z"},
        ]
        existing = [{"id": "jira-old", "body": {"type": "text", "text": "old comment"}}]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {
                "JIRA_API_TOKEN": "test-token", "AZDO_SUP_PAT": "test-token",
            }))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], existing)))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=comments))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post = stack.enter_context(patch.object(
                sync_service, "_post_or_reconcile_comment",
                return_value=({"id": "jira-new"}, "posted"),
            ))
            target = {"mode": "sync", "jira_issue_key": "SUP-103", "work_item_ids": ["103"]}
            preview = sync_service._run_sync_once(
                target_override=target, approved=True, unattended=True, preview_only=True,
            )
            self.assertTrue(preview["preview"])
            self.assertEqual(self.ledger.get_event(self.org, 103, "comment", "1", "SUP-103")["status"],
                             "failed")
            result = sync_service._run_sync_once(
                target_override=target, approved=True, unattended=True,
            )
        self.assertEqual(result["summary"]["failure_count"], 0)
        post.assert_called_once()
        body = sync_service.get_jira_comment_text(post.call_args.args[2]["content"])
        self.assertIn("new comment", body)
        self.assertNotIn("old comment", body)
        self.assertEqual(
            self.ledger.connection.execute("SELECT COUNT(*) FROM event_comment_mappings").fetchone()[0],
            1,
        )
        self.assertEqual(self.ledger.get_event(self.org, 103, "comment", "1", "SUP-103")["status"],
                         "reconciled")

    def test_automatic_new_candidate_creates_once_and_reuses_mapping(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": True}, failure_mode="continue",
            unattended=self.unattended(101),
        )
        item = Mock()
        item.rev = 3
        item.fields = {
            "System.WorkItemType": "Bug", "System.Title": "Test issue",
            "System.ChangedDate": "2026-12-13T10:00:00Z",
        }
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", Mock()))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service.jira_client, "find_jira_issues_by_label", return_value=[]))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
            ))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data", return_value=("Item", [], [])))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue", return_value="SUP-101"))
            stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
            stack.enter_context(patch.object(sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_create_field_metadata",
                                             return_value=[{"fieldId": "summary", "required": True}]))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=[]))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_field_update", return_value=None))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            preview = sync_service.run_unattended_monitor(preview_only=True, allow_jira_writes=True)
            create.assert_not_called()
            self.assertIsNone(self.ledger.get_created_issue(self.org, 101, "SUP"))
            first = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
            second = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual(preview["processed"], 0)
        self.assertEqual((first["processed"], first["failed"]), (1, 0))
        self.assertEqual((second["processed"], second["failed"]), (1, 0))
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["label"], "ado-sup-101")
        self.assertEqual(self.ledger.get_created_issue(self.org, 101, "SUP")["jira_issue_key"], "SUP-101")

    def test_automatic_missing_field_default_is_blocked_for_review(self):
        discovery = self.discover({101: self.item(101, tags="i3v")})
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": True}, failure_mode="continue",
            unattended=self.unattended(101),
        )
        item = Mock()
        item.fields = {"System.WorkItemType": "Bug", "System.Title": "Test issue"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.object(sync_service.RUNTIME, "session", Mock()))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service.jira_client, "find_jira_issues_by_label", return_value=[]))
            stack.enter_context(patch.object(
                sync_service.jira_client, "find_jira_issues_by_authoritative_reference", return_value=[]
            ))
            stack.enter_context(patch.object(sync_service, "_get_ado_work_item", return_value=(None, None, item)))
            stack.enter_context(patch.object(sync_service, "_resolve_jira_issue_type", return_value={"id": "1", "name": "Task"}))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_create_field_metadata", return_value=[
                {"fieldId": "customfield_42", "name": "Required", "required": True,
                 "schema": {"type": "option"}, "allowedValues": [{"id": "1", "value": "Allowed"}]}
            ]))
            create = stack.enter_context(patch.object(sync_service.jira_client, "create_jira_issue"))
            result = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        create.assert_not_called()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["controlled_write"]["blocked_review"][0]["work_item_id"], 101)
        self.assertIsNone(self.ledger.get_created_issue(self.org, 101, "SUP"))

    def test_automatic_tracked_sync_posts_only_new_comment_once(self):
        self.mapping(103)
        self.ledger.complete_event(
            self.org, 103, "comment", "1", "SUP-103", "posted", target_id="jira-old"
        )
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": True}, failure_mode="continue",
            unattended=self.unattended(103),
        )
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        comments = [
            {"id": 1, "text": "old comment", "createdDate": "2026-12-13T10:00:00Z"},
            {"id": 2, "text": "new comment", "createdDate": "2026-12-13T10:01:00Z"},
        ]
        jira_comments = [{"id": "jira-old", "body": {"type": "text", "text": "old comment"}}]

        def post(_issue, _header, body, *_args, **_kwargs):
            marker = _args[2]
            jira_comments.append({
                "id": "jira-new",
                "body": {"type": "doc", "content": body["content"] + [
                    {"type": "paragraph", "content": [
                        {"type": "text", "text": marker}
                    ]}
                ]},
            })
            return {"id": "jira-new"}, "posted"

        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data",
                side_effect=lambda *_args: ("Item", [], jira_comments),
            ))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=comments))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post_mock = stack.enter_context(patch.object(sync_service, "_post_or_reconcile_comment", side_effect=post))
            preview = sync_service.run_unattended_monitor(preview_only=True, allow_jira_writes=True)
            post_mock.assert_not_called()
            first = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
            second = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual(preview["processed"], 0)
        self.assertEqual((first["processed"], first["failed"]), (1, 0))
        self.assertEqual((second["processed"], second["failed"]), (1, 0))
        post_mock.assert_called_once()
        body_text = sync_service.get_jira_comment_text(post_mock.call_args.args[2]["content"])
        self.assertIn("new comment", body_text)
        self.assertNotIn("old comment", body_text)
        self.assertEqual(self.ledger.get_synchronized_work_items(self.org, "SUP")[0]["watermark"]["revision"], 3)

    def test_controlled_uncertain_comment_is_not_retried_or_watermarked(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": True}, failure_mode="continue",
            unattended=self.unattended(103),
        )
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        comments = [{"id": 2, "text": "retry me", "createdDate": "2026-12-13T10:01:00Z"}]
        jira_comments = []

        def uncertain_post(*_args, **_kwargs):
            history, _ = self.ledger.get_issue_group_history("SUP-103")
            self.assertEqual(history[0]["status"], "uncertain")
            raise RuntimeError("uncertain write")

        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data",
                side_effect=lambda *_args: ("Item", [], jira_comments),
            ))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=comments))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post = stack.enter_context(patch.object(
                sync_service, "_post_or_reconcile_comment",
                side_effect=uncertain_post,
            ))
            failed = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
            self.assertEqual(failed["failed"], 1)
            self.assertIsNone(self.ledger.get_synchronized_work_items(self.org, "SUP")[0]["watermark"])
            blocked = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
            marker = post.call_args.args[5]
            jira_comments.append({"id": "jira-new", "body": {"type": "text", "text": marker}})
            recovered = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual(blocked["failed"], 1)
        self.assertEqual(recovered["failed"], 0)
        post.assert_called_once()
        self.assertEqual(self.ledger.get_synchronized_work_items(self.org, "SUP")[0]["watermark"]["revision"], 3)

    def test_grouped_post_remains_uncertain_if_success_cannot_be_recorded(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": True}, failure_mode="continue",
            unattended=self.unattended(103),
        )
        item = Mock(rev=3, fields={"System.ChangedDate": "2026-12-13T10:00:00Z"})
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        comments = [{"id": 2, "text": "test", "createdDate": "2026-12-13T10:01:00Z"}]
        complete = self.ledger.complete_grouped_comment

        def fail_success_record(*args, **kwargs):
            if args[7] == "posted":
                raise OSError("synthetic ledger failure")
            return complete(*args, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], [])))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=comments))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "complete_grouped_comment", side_effect=fail_success_record))
            post = stack.enter_context(patch.object(
                sync_service, "_post_or_reconcile_comment", return_value=({"id": "jira-new"}, "posted"),
            ))
            first = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
            second = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual((first["failed"], second["failed"]), (1, 1))
        post.assert_called_once()
        history, _ = self.ledger.get_issue_group_history("SUP-103")
        self.assertEqual(history[0]["status"], "uncertain")

    def test_work_item_limit_does_not_truncate_pending_comments(self):
        self.mapping(103)
        discovery = self.discover({103: self.item(103, state="Closed")}, tags=[])
        runtime_config = Mock(
            ado_configs=self.configs, queue_monitor=self.rules,
            config_path=Path(self.temporary.name) / "config.json",
            update_grouping={"enabled": False}, failure_mode="continue",
            unattended=self.unattended(103),
        )
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        comments = [{"id": number, "text": f"comment {number}",
                     "createdDate": f"2026-12-13T10:0{number}:00Z"} for number in (1, 2, 3)]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {"JIRA_API_TOKEN": "test-token"}))
            stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            monitor = stack.enter_context(patch.object(sync_service, "QueueMonitor"))
            monitor.return_value.discover.return_value = discovery
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], [])))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=comments))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post = stack.enter_context(patch.object(
                sync_service, "_post_or_reconcile_comment",
                side_effect=[({"id": f"jira-{number}"}, "posted") for number in (1, 2, 3)],
            ))
            result = sync_service.run_unattended_monitor(preview_only=False, allow_jira_writes=True)
        self.assertEqual((result["processed"], result["failed"]), (1, 0))
        self.assertEqual(post.call_count, 3)
        self.assertEqual(result["controlled_write"]["comments_posted_or_reconciled"], 3)

    def test_interrupted_group_is_backfilled_only_after_approval(self):
        runtime_config = Mock()
        runtime_config.ado_configs = self.configs
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.failure_mode = "continue"
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        raw = [{"id": 1, "text": "old comment", "createdDate": "2026-12-13T10:00:00Z"}]
        formatted = [{
            "WorkItemId": 103, "ADO": "SUP", "CommentId": 1,
            "CommentCreatedDate": "2026-12-13T10:00:00Z", "CommentCreatedBy": "Unknown",
            "CommentText": "old comment", "PlainText": "old comment",
        }]
        group = sync_service.group_updates(
            formatted, [], [], [], self.org, "SUP",
            {"enabled": True, "runtime_manual": True},
        )[0]
        existing = [{
            "id": "jira-existing",
            "body": {"type": "text", "text": group["marker"].replace("SYNCFORGE_", "ADO_TO_JIRA_")},
        }]
        target = {"mode": "sync", "jira_issue_key": "SUP-103", "work_item_ids": ["103"]}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {
                "JIRA_API_TOKEN": "test-token", "AZDO_SUP_PAT": "test-token",
            }))
            stack.enter_context(patch.object(sync_service, "ensure_setup"))
            stack.enter_context(patch.object(sync_service, "ensure_environment_variables"))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item", [], existing)))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=raw))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post = stack.enter_context(patch.object(sync_service, "_post_or_reconcile_comment"))
            sync_service._run_sync_once(target_override=target, preview_only=True)
            self.assertEqual(self.ledger.connection.execute("SELECT COUNT(*) FROM grouped_comments").fetchone()[0], 0)
            result = sync_service._run_sync_once(target_override=target, approved=True, unattended=True)
        post.assert_not_called()
        self.assertEqual(result["summary"]["failure_count"], 0)
        self.assertEqual(self.ledger.connection.execute("SELECT COUNT(*) FROM event_comment_mappings").fetchone()[0], 1)

    def test_group_discovered_immediately_before_post_is_reconciled(self):
        runtime_config = Mock()
        runtime_config.ado_configs = self.configs
        runtime_config.update_grouping = {"enabled": True}
        runtime_config.failure_mode = "continue"
        item = Mock()
        item.rev = 3
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        item._links.additional_properties = {"workItemComments": {"href": "https://example.invalid"}}
        raw = [{"id": 1, "text": "comment", "createdDate": "2026-12-13T10:00:00Z"}]
        formatted = [{
            "WorkItemId": 103, "ADO": "SUP", "CommentId": 1,
            "CommentCreatedDate": "2026-12-13T10:00:00Z", "CommentCreatedBy": "Unknown",
            "CommentText": "comment", "PlainText": "comment",
        }]
        group = sync_service.group_updates(
            formatted, [], [], [], self.org, "SUP",
            {"enabled": True, "runtime_manual": True},
        )[0]
        existing = [{"id": "jira-existing", "body": {"type": "text", "text": group["marker"]}}]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", self.ledger))
            stack.enter_context(patch.dict(os.environ, {
                "JIRA_API_TOKEN": "test-token", "AZDO_SUP_PAT": "test-token",
            }))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(
                sync_service.jira_client, "get_jira_issue_data",
                side_effect=[("Item", [], []), ("Item", [], existing)],
            ))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=raw))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(self.ledger, "get_field_revisions_to_check", return_value=[]))
            post = stack.enter_context(patch.object(sync_service, "_post_or_reconcile_comment"))
            result = sync_service._run_sync_once(
                target_override={"mode": "sync", "jira_issue_key": "SUP-103",
                                 "work_item_ids": ["103"]},
                approved=True, unattended=True,
            )
        post.assert_not_called()
        self.assertEqual(result["summary"]["failure_count"], 0)
        self.assertEqual(result["summary"]["grouped_comments_posted"], 0)
        self.assertEqual(result["summary"]["grouped_comments_skipped"], 1)
        row = self.ledger.connection.execute("SELECT status, target_id FROM grouped_comments").fetchone()
        self.assertEqual((row["status"], row["target_id"]), ("reconciled", "jira-existing"))

    def test_existing_ticket_preview_does_not_complete_events_or_write_jira(self):
        runtime_config = Mock()
        runtime_config.ado_configs = self.configs
        runtime_config.update_grouping = {"enabled": False}
        ledger = Mock()
        ledger.get_comment_events_with_missing_targets.return_value = []
        ledger.get_field_revisions_to_check.return_value = [2]
        ledger.get_event.return_value = None
        ledger.get_issue_group_history.return_value = ([], [])
        ledger.get_work_item_sync_events.return_value = []
        item = Mock()
        item.rev = 2
        item.fields = {"System.ChangedDate": "2026-12-13T10:00:00Z"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(sync_service.RUNTIME, "config", runtime_config))
            stack.enter_context(patch.object(sync_service.RUNTIME, "ledger", ledger))
            stack.enter_context(patch.dict(os.environ, {
                "JIRA_API_TOKEN": "test-token", "AZDO_SUP_PAT": "test-token",
            }))
            stack.enter_context(patch.object(sync_service, "ensure_setup"))
            stack.enter_context(patch.object(sync_service, "ensure_environment_variables"))
            stack.enter_context(patch.object(sync_service, "update_run_state"))
            stack.enter_context(patch.object(sync_service, "write_comments_csv"))
            stack.enter_context(patch.object(sync_service.jira_client, "get_jira_issue_data",
                                             return_value=("Item 510626", [], [])))
            connection = stack.enter_context(patch.object(sync_service, "Connection"))
            connection.return_value.clients.get_work_item_tracking_client.return_value.get_work_item.return_value = item
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_comments", return_value=[]))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_attachments", return_value=[]))
            stack.enter_context(patch.object(sync_service.ado_client, "get_work_item_field_update", return_value=None))
            post = stack.enter_context(patch.object(sync_service, "_post_or_reconcile_comment"))
            upload = stack.enter_context(patch.object(sync_service.jira_client, "upload_jira_attachment"))
            confirm = stack.enter_context(patch.object(sync_service, "_confirm_sync"))
            output = sync_service._run_sync_once(
                target_override={"mode": "sync", "jira_issue_key": "SUP-103",
                                 "work_item_ids": ["103"]},
                preview_only=True,
            )
        self.assertTrue(output["preview"])
        ledger.complete_event.assert_not_called()
        post.assert_not_called()
        upload.assert_not_called()
        confirm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
