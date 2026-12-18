import csv
import hashlib
import json
import logging
import os
import re
import sys
import time
from urllib.parse import unquote, urlsplit

import requests
from azure.devops.connection import Connection
from msrest.authentication import BasicAuthentication

import ado_client
import jira_client
from queue_monitor import QueueMonitor, record_discovery
from update_grouper import group_updates, render_group, render_group_adf
from config import (
    APP_VERSION,
    BASE_DIR,
    NavigationBack,
    WorkflowCancelled,
    ensure_environment_variables,
    ensure_setup,
    get_confirmation,
    get_prompt_input,
    get_sync_target,
    get_required_environment_variable,
    load_configuration,
    print_error,
    save_jira_issue_type_mapping,
    parse_bulk_work_item_ids,
    update_run_state,
    validate_controlled_write,
    validate_jira_associations,
    terminal_link,
    ANSI_GREEN,
    ANSI_RESET,
)
from models import RUNTIME
from network import call_with_retry
from redaction import redact_content, redact_field, redact_text, redact_value
from transforms import (
    ado_image_attachment_identity,
    comment_timestamp_sort_key,
    ado_html_to_jira_adf_content,
    extract_ado_work_item_ids,
    format_ado_field_value,
    format_ado_field_name,
    format_ado_timestamp,
    get_comment_attachment_urls,
    get_description_image_attachments,
    get_comment_author,
    get_jira_comment_text,
    jira_comment_matching_text,
    jira_link_node,
    normalize_ado_work_item_id,
    remove_html_formatting,
    safe_link_url,
)


LOGGER = RUNTIME.logger
PREFLIGHT_TEXT_WARNING_CHARS = 30000


def _ado_work_item_url(prefix, work_item_id):
    organization_url = RUNTIME.config.ado_configs[prefix]["organization_url"].rstrip("/")
    return f"{organization_url}/_workitems/edit/{work_item_id}"


def _terminal_ado(prefix, work_item_id, unattended=False, label=None):
    url = _ado_work_item_url(prefix, work_item_id)
    display_label = f"View ADO Work Item: {label or work_item_id}"
    return terminal_link(
        display_label, url, unattended=unattended, fallback_url=True
    )


def _terminal_jira(issue_key, unattended=False):
    url = f"{RUNTIME.config.jira_base_url.rstrip('/')}/browse/{issue_key}"
    return terminal_link(
        f"View Jira Ticket: {issue_key}",
        url,
        unattended=unattended,
        fallback_url=True,
    )


def _print_review_required(message, prefix, work_item_id, candidates=(), multiple=False, unattended=False):
    heading = (
        "MULTIPLE JIRA MATCHES - REVIEW REQUIRED"
        if multiple else "MANUAL REVIEW REQUIRED"
    )
    if unattended:
        print("SYNCFORGE_OUTCOME " + json.dumps({
            "outcome": "REVIEW_REQUIRED",
            "status": heading,
            "message": message,
            "work_item_id": work_item_id,
            "jira_issue_keys": list(candidates),
            "jira_urls": [
                url for url in (
                    safe_link_url(
                        f"{RUNTIME.config.jira_base_url.rstrip('/')}/browse/{key}"
                    )
                    for key in candidates
                ) if url
            ],
            "ado_url": safe_link_url(_ado_work_item_url(prefix, work_item_id)),
            "created": False,
            "reused": False,
        }, ensure_ascii=False, sort_keys=True))
        return
    print_error(heading)
    print(message)
    print(f"ADO Work Item: {work_item_id}")
    print(_terminal_ado(prefix, work_item_id))
    for candidate in candidates:
        print(_terminal_jira(candidate))


def _sync_outcome(created, reused, summary):
    failures = summary.get("failure_count", 0)
    comments_posted = (
        summary.get("new_comments_posted", summary.get("posted_comments", 0))
        + summary.get("grouped_comments_posted", 0)
    )
    changed = any(
        summary.get(name, 0) > 0
        for name in (
            "posted_status_comments",
            "posted_field_update_comments",
            "uploaded_attachments",
            "linked_attachments",
        )
    ) or comments_posted > 0
    if failures:
        return "FAILED"
    if created:
        return "NEW_TICKET_CREATED"
    if reused and changed:
        return "EXISTING_TICKET_UPDATED"
    if reused:
        return "EXISTING_TICKET_REUSED"
    if changed:
        return "EXISTING_TICKET_UPDATED"
    return "NO_CHANGES_REQUIRED"


def _jira_comment_update_groups(groups):
    return [
        group for group in (groups or [])
        if group.get("category") != "attachments"
    ]


def _print_sync_outcome(
    outcome, issue_key, work_item_inputs, prefix, summary, created, reused,
    unattended=False,
):
    skipped_comments = (
        summary.get("skipped_duplicates", 0)
        + summary.get("grouped_comments_skipped", 0)
    )
    new_comments_posted = summary.get(
        "new_comments_posted",
        summary.get("posted_comments", 0) + summary.get("grouped_comments_posted", 0),
    )
    reconciled_comments = summary.get("comments_reconciled", 0)
    titles = {
        "NEW_TICKET_CREATED": "JIRA TICKET CREATED SUCCESSFULLY",
        "EXISTING_TICKET_REUSED": "JIRA TICKET ALREADY EXISTS",
        "EXISTING_TICKET_UPDATED": (
            "JIRA TICKET ALREADY EXISTS" if reused
            else "JIRA TICKET UPDATED SUCCESSFULLY"
        ),
        "NO_CHANGES_REQUIRED": "JIRA TICKET ALREADY UP TO DATE",
        "FAILED": "SYNCHRONIZATION FAILED",
    }
    result_messages = {
        "NEW_TICKET_CREATED": "SUCCESS - New Jira ticket created",
        "EXISTING_TICKET_REUSED": "SUCCESS - Duplicate prevented",
        "EXISTING_TICKET_UPDATED": (
            "SUCCESS - Existing ticket reused and updated" if reused
            else "SUCCESS - Existing ticket updated"
        ),
        "NO_CHANGES_REQUIRED": "SUCCESS - No changes required",
        "FAILED": "FAILED",
    }
    result_message = result_messages[outcome]
    if unattended:
        print("SYNCFORGE_OUTCOME " + json.dumps({
            "outcome": outcome,
            "jira_issue_key": issue_key,
            "work_item_ids": work_item_inputs,
            "created": created,
            "reused": reused,
            "new_comments_posted": new_comments_posted,
            "comments_reconciled": reconciled_comments,
            "comments_already_synchronized": skipped_comments,
            "failures": summary.get("failure_count", 0),
            "result": result_message,
            "jira_url": safe_link_url(
                f"{RUNTIME.config.jira_base_url.rstrip('/')}/browse/{issue_key}"
            ) if issue_key else None,
            "ado_urls": [
                url for url in (
                    safe_link_url(_ado_work_item_url(prefix, item))
                    for item in work_item_inputs
                ) if url
            ],
        }, ensure_ascii=False, sort_keys=True))
    else:
        title = titles[outcome]
        if outcome == "FAILED":
            print_error(title)
        elif (
            os.environ.get("NO_COLOR") is None
            and hasattr(sys.stdout, "isatty")
            and sys.stdout.isatty()
        ):
            print(f"{ANSI_GREEN}{title}{ANSI_RESET}")
        else:
            print(title)
        if reused:
            print("No new Jira ticket was created.")
        if work_item_inputs:
            print(f"ADO Work Item: {work_item_inputs[0]}")
        if issue_key:
            print(f"Existing Jira: {issue_key}" if reused else f"Jira Ticket: {issue_key}")
            print(_terminal_jira(issue_key, unattended))
        if work_item_inputs:
            print(_terminal_ado(prefix, work_item_inputs[0], unattended))
        print(f"Comments already synchronized: {skipped_comments}")
        print(f"New comments posted: {new_comments_posted}")
        if reconciled_comments:
            print(f"Comments reconciled after uncertain responses: {reconciled_comments}")
        print(f"Failures: {summary.get('failure_count', 0)}")
        if outcome == "FAILED" and summary.get("failures"):
            print_error(f"Action required: {summary['failures'][0]}")
        elif reused:
            status = "updated" if outcome == "EXISTING_TICKET_UPDATED" else "up to date"
            if outcome == "EXISTING_TICKET_UPDATED":
                print("JIRA TICKET UPDATED SUCCESSFULLY")
            print(f"Existing synchronization status: {status}.")
        print(f"Result: {result_message}")

    if LOGGER.isEnabledFor(logging.DEBUG):
        print("\nDetailed synchronization statistics")
        for name, value in summary.items():
            if name not in {"failures", "failure_details"}:
                print(f"{name}: {value}")
        for failure in summary.get("failures", []):
            print_error(f"- {failure}")


def _confirm_sync(jira_issue_key):
    return get_confirmation(
        f"Post the planned updates to Jira issue {jira_issue_key}? (yes/no): ",
        get_prompt_input,
    )


def _unique_jira_keys(keys):
    unique = {}
    for key in keys:
        unique.setdefault(key.casefold(), key)
    return list(unique.values())


def _event_marker(event_type, source_org, work_item_id, source_id):
    identity = json.dumps(
        [source_org, str(work_item_id), event_type, str(source_id)],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return f"[SYNCFORGE_{event_type.upper()}:{digest}]"


def _comment_source_id(comment):
    source_id = comment.get("CommentId")
    if source_id:
        return str(source_id)
    if comment.get("SourceId"):
        return comment["SourceId"]
    identity = "\n".join(
        [
            comment.get("CommentCreatedDate", ""),
            comment.get("CommentCreatedBy", ""),
            comment.get("PlainText", ""),
        ]
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _was_synced_comment_deleted(event, existing_jira_comment):
    return bool(
        event
        and event["status"] in {"posted", "reconciled", "existing"}
        and existing_jira_comment is None
    )


def _record_decision(
    jira_issue_key,
    event_type,
    decision,
    source_org=None,
    work_item_id=None,
    source_id=None,
    target_id=None,
    details=None,
):
    RUNTIME.ledger.record_decision(
        run_id=RUNTIME.run_id,
        jira_issue_key=jira_issue_key,
        event_type=event_type,
        decision=decision,
        source_org=source_org,
        work_item_id=work_item_id,
        source_id=source_id,
        target_id=target_id,
        details=details,
    )


def _get_ledger_event(source_org, work_item_id, event_type, source_id, jira_issue_key):
    return RUNTIME.ledger.get_event(
        source_org, work_item_id, event_type, source_id, jira_issue_key
    )


def _preserve_revision_timestamp(field_update, source_org, jira_issue_key):
    source_date = field_update.get("source_changed_date")
    state_change = field_update.get("state_change")
    work_item_id = field_update["work_item_id"]
    prefix = jira_issue_key.rpartition("-")[0]
    mapping = None
    prepared_timestamp = None
    if not source_date:
        mapping = RUNTIME.ledger.get_created_issue(source_org, work_item_id, prefix)
        if mapping and mapping["jira_issue_key"].casefold() == jira_issue_key.casefold():
            prepared_timestamp = RUNTIME.ledger.get_prepared_revision_timestamp(
                source_org, work_item_id, prefix, field_update["revision"]
            )
        source_date = prepared_timestamp
    if not source_date or (
        source_date == field_update["changed_date"]
        and not field_update.get("open_ended_revised_date")
        and not prepared_timestamp
    ):
        return
    sources = []
    if state_change:
        sources.append(("state", f"{state_change['new_value']}:{source_date}"))
    if field_update["fields"]:
        sources.append(("fields", str(field_update["revision"])))
    if not sources:
        return
    _, mappings = RUNTIME.ledger.get_issue_group_history(jira_issue_key)
    verified = []
    for event_type, source_id in sources:
        event = _get_ledger_event(source_org, work_item_id, event_type, source_id, jira_issue_key)
        event_source = (event.get("details", {}).get("source") or {}) if event else {}
        found = bool(event) if event_type == "state" else event_source.get("changed_date") == source_date
        if not found:
            found = any(
                mapping["event_type"] == event_type
                and mapping["source_id"] == source_id
                and str(mapping["work_item_id"]) == str(work_item_id)
                and mapping["source_org"].rstrip("/").casefold() == source_org.rstrip("/").casefold()
                and json.loads(mapping["details_json"]).get("timestamp") == source_date
                for mapping in mappings
            )
        verified.append(found)
    if mapping is None:
        mapping = RUNTIME.ledger.get_created_issue(source_org, work_item_id, prefix)
    if mapping and mapping["jira_issue_key"].casefold() == jira_issue_key.casefold():
        if prepared_timestamp is None:
            prepared_timestamp = RUNTIME.ledger.get_prepared_revision_timestamp(
                source_org, work_item_id, prefix, field_update["revision"]
            )
        prepared = prepared_timestamp == source_date
        if prepared and not all(verified):
            raise RuntimeError(
                f"ADO work item {work_item_id} revision {field_update['revision']} "
                "has an unverified prior update; review Jira before retrying."
            )
    if any(verified):
        field_update["changed_date"] = source_date


def _complete_ledger_event(
    source_org,
    work_item_id,
    event_type,
    source_id,
    jira_issue_key,
    status,
    target_id=None,
    details=None,
    source_data=None,
):
    if source_data is not None:
        details = {**(details or {}), "source": source_data}
    RUNTIME.ledger.complete_event(
        source_org,
        work_item_id,
        event_type,
        source_id,
        jira_issue_key,
        status,
        target_id=target_id,
        details=details,
        run_id=RUNTIME.run_id,
    )


def _attachment_source_record(attachment):
    return {
        key: attachment.get(key)
        for key in ("url", "name", "work_item_id", "ado", "organization_url")
    }


def _print_description_image_recovery_links(work_items, attachments, jira_attachments, issue_key):
    if not any(item.get("description_images") for item in work_items):
        return
    jira_base_url = safe_link_url(RUNTIME.config.jira_base_url.rstrip("/"))
    print("Description image attachment links (insert manually; Jira description is unchanged):")
    known_ids = {str(item.get("id")) for item in jira_attachments if item.get("id")}
    for work_item in work_items:
        for index, image in enumerate(work_item.get("description_images", []), 1):
            image_identity = ado_image_attachment_identity(image["url"], work_item["organization_url"])
            attachment = next((
                item for item in attachments
                if item.get("description_image")
                and str(item["work_item_id"]) == str(work_item["work_item_id"])
                and item["organization_url"] == work_item["organization_url"]
                and ado_image_attachment_identity(item["url"], item["organization_url"]) == image_identity
            ), None)
            event = _get_ledger_event(
                work_item["organization_url"], work_item["work_item_id"],
                "attachment", attachment["url"], issue_key,
            ) if attachment else None
            target_id = str(event.get("target_id") or "") if event else ""
            name = "".join(char for char in image["name"] if 32 <= ord(char) != 127)
            if (
                jira_base_url and event and event["status"] in {"uploaded", "uploaded_existing"}
                and target_id in known_ids and re.fullmatch(r"[0-9]+", target_id)
            ):
                url = f"{jira_base_url}/rest/api/3/attachment/content/{target_id}"
                print(f"ADO {work_item['work_item_id']} image {index} ({name}): {url}")
            else:
                print(
                    f"ADO {work_item['work_item_id']} image {index} ({name}): "
                    "Jira attachment not verified; manual review required."
                )


def _work_item_event_identity(source_org, work_item_id, source_id):
    return source_org, str(work_item_id), str(source_id)


def _format_status_update_body(status_update):
    return (
        f"State changed from {format_ado_field_value(status_update['old_state'])} "
        f"to {format_ado_field_value(status_update['state'])}"
    )


def _format_field_update_body(field_update):
    field_lines = [
        f"{format_ado_field_name(field_name)}: "
        f"{format_ado_field_value(change['old_value'], max_length=None)} → "
        f"{format_ado_field_value(change['new_value'], max_length=None)}"
        for field_name, change in field_update["fields"].items()
    ]
    return "Updated fields:\n" + "\n".join(field_lines)


def _latest_state_updates(status_updates):
    latest_by_work_item = {}
    for status_update in status_updates:
        work_item_id = status_update["work_item_id"]
        previous = latest_by_work_item.get(work_item_id)
        if previous is None or int(status_update["revision"]) > int(
            previous["revision"]
        ):
            latest_by_work_item[work_item_id] = status_update
    return list(latest_by_work_item.values())


def _comment_text_has_marker(body_text, marker):
    if not marker:
        return False
    markers = {
        marker, marker.replace("SYNCFORGE_", "ADO_TO_JIRA_"),
        marker.replace("ADO_TO_JIRA_", "SYNCFORGE_"),
    }
    return any(value.strip("[]") in body_text for value in markers if value.strip("[]"))


def _find_jira_comment(jira_comments, marker=None, legacy_text=None):
    legacy_texts = (
        [legacy_text] if isinstance(legacy_text, str) else legacy_text or []
    )
    for jira_comment in jira_comments:
        body_text = get_jira_comment_text(jira_comment.get("body", {}))
        if _comment_text_has_marker(body_text, marker):
            return jira_comment
        if any(text and text in body_text for text in legacy_texts):
            return jira_comment
    return None


def _ledger_comment_is_present(event, jira_comment_ids):
    return bool(
        event
        and event.get("status") in {"posted", "reconciled", "existing"}
        and event.get("target_id")
        and str(event["target_id"]) in jira_comment_ids
    )


def _reconcile_group_inputs(
    comments, statuses, field_updates, attachments, work_items,
    source_org, project, jira_issue_key, jira_comments, grouping_config,
):
    jira_ids = {str(comment["id"]) for comment in jira_comments if comment.get("id")}
    history, mappings = RUNTIME.ledger.get_issue_group_history(jira_issue_key)
    evidence = {}
    prior_comment_text = {}
    prior_comment_fingerprints = {}
    failed_events = set()
    latest_events = set()
    resolutions = {}
    known_markers = set()
    recorded_markers = set()
    uncertain_markers = set()

    def add_evidence(org, item_id, event_type, source_id, status, target_id, marker=None):
        identity = (str(org).rstrip("/").casefold(), str(item_id), event_type, str(source_id))
        evidence.setdefault(identity, []).append((status, target_id, marker))

    for item in work_items:
        for event in RUNTIME.ledger.get_work_item_sync_events(
            item["organization_url"], item["work_item_id"], jira_issue_key
        ):
            add_evidence(
                item["organization_url"], item["work_item_id"], event["event_type"],
                event["source_id"], event["status"], event["target_id"],
            )
            identity = (
                item["organization_url"].rstrip("/").casefold(),
                str(item["work_item_id"]), event["event_type"], str(event["source_id"]),
            )
            if identity not in latest_events:
                latest_events.add(identity)
                if event["status"] not in {"posted", "reconciled", "existing", "no_changes"}:
                    failed_events.add(identity)
            source = event["details"].get("source")
            if (
                event["event_type"] == "comment"
                and event["status"] in {"posted", "reconciled", "existing"}
                and isinstance(source, dict) and "CommentText" in source
            ):
                identity = (
                    item["organization_url"].rstrip("/").casefold(),
                    str(item["work_item_id"]), str(event["source_id"]),
                )
                prior_comment_text.setdefault(identity, set()).add(source["CommentText"])
                if source.get("ContentFingerprint"):
                    prior_comment_fingerprints.setdefault(identity, set()).add(
                        source["ContentFingerprint"]
                    )
    for group in history:
        normalized_marker = group["marker"].replace("ADO_TO_JIRA_GROUP:", "SYNCFORGE_GROUP:")
        recorded_markers.add(normalized_marker)
        if group["status"] == "uncertain":
            uncertain_markers.add(normalized_marker)
        source_events = group["details"].get("source_events", [])
        if source_events:
            known_markers.add(normalized_marker)
        for event in source_events:
            add_evidence(
                group["source_org"], group["work_item_id"], event["event_type"],
                event["source_id"], group["status"], group["target_id"], group["marker"],
            )
    for mapping in mappings:
        marker = mapping["group_marker"]
        recorded_markers.add(marker.replace("ADO_TO_JIRA_GROUP:", "SYNCFORGE_GROUP:"))
        add_evidence(
            mapping["source_org"], mapping["work_item_id"], mapping["event_type"],
            mapping["source_id"], mapping["status"], mapping["target_id"], marker,
        )

    raw_groups = group_updates(
        comments, statuses, field_updates, attachments,
        source_org=source_org, project=project, config=grouping_config,
    )
    recovered_groups = []
    for group in _jira_comment_update_groups(raw_groups):
        existing = _find_jira_comment(jira_comments, marker=group["marker"])
        if existing:
            if not existing.get("id"):
                raise RuntimeError("A matching Jira group has no comment ID; manual review is required.")
            if group["marker"] not in recorded_markers or group["marker"] in uncertain_markers:
                recovered_groups.append((group, existing))
            known_markers.add(group["marker"])
            for event in group["events"]:
                add_evidence(
                    group["source_org"], group["work_item_id"], event["event_type"],
                    event["source_id"], "existing", existing["id"], group["marker"],
                )

    item_orgs = {str(item["work_item_id"]): item["organization_url"] for item in work_items}

    def pending(item_id, event_type, source_ids, legacy_text=None, source_data=None):
        org = item_orgs[str(item_id)]
        marker = _event_marker(event_type, org, item_id, source_ids[0])
        identities = [
            (org.rstrip("/").casefold(), str(item_id), event_type, source_id)
            for source_id in set(map(str, source_ids))
        ]

        def resolved(target_id):
            if not target_id:
                raise RuntimeError(
                    f"A matching Jira comment for ADO item {item_id} has no ID; "
                    "manual review is required."
                )
            for identity in identities:
                if identity in failed_events:
                    resolutions[identity] = (
                        org, item_id, event_type, identity[3], "reconciled", target_id, source_data,
                    )
            return False

        uncertain = any(
            status == "uncertain"
            for identity in identities
            for status, _, _ in evidence.get(identity, [])
        )
        existing = _find_jira_comment(
            jira_comments, marker=marker, legacy_text=None if uncertain else legacy_text
        )
        if existing:
            return resolved(existing.get("id"))
        ambiguous = False
        for identity in identities:
            for status, target_id, group_marker in evidence.get(identity, []):
                group_present = group_marker and _find_jira_comment(jira_comments, marker=group_marker)
                if group_present:
                    return resolved(group_present.get("id"))
                if (
                    status in {"posted", "reconciled", "existing"}
                    and target_id and str(target_id) in jira_ids
                ):
                    return resolved(target_id)
                if event_type == "fields" and status == "no_changes":
                    for failed_identity in identities:
                        if failed_identity in failed_events:
                            resolutions[failed_identity] = (
                                org, item_id, event_type, failed_identity[3],
                                "no_changes", None, source_data,
                            )
                    return False
                if status in {"posted", "reconciled", "existing"} and not target_id:
                    ambiguous = True
                if status == "uncertain":
                    ambiguous = True
        if ambiguous:
            raise RuntimeError(
                f"Cannot verify a previously synchronized {event_type} for ADO item {item_id}; "
                "manual review is required."
            )
        return True

    pending_comments = []
    for comment in comments:
        source_id = _comment_source_id(comment)
        identity = (
            item_orgs[str(comment["WorkItemId"])].rstrip("/").casefold(),
            str(comment["WorkItemId"]), source_id,
        )
        previous_text = prior_comment_text.get(identity, set())
        previous_fingerprints = prior_comment_fingerprints.get(identity, set())
        if previous_fingerprints and comment.get("ContentFingerprint") not in previous_fingerprints:
            raise RuntimeError(
                f"A previously synchronized ADO comment on item {comment['WorkItemId']} "
                "has changed; manual review is required."
            )
        if previous_text and not previous_fingerprints and any(
            "[REDACTED]" in text for text in previous_text
        ):
            raise RuntimeError(
                f"A previously synchronized ADO comment on item {comment['WorkItemId']} "
                "has a redacted legacy snapshot; manual review is required."
            )
        if previous_text and comment["CommentText"] not in previous_text:
            raise RuntimeError(
                f"A previously synchronized ADO comment on item {comment['WorkItemId']} "
                "has changed; manual review is required."
            )
        grouped_id = comment.get("CommentId") or comment.get("CommentCreatedDate") or comment.get("CommentText")
        header = (
            f"Comment Created by: {comment['CommentCreatedBy']}\n"
            f"Date Created: {format_ado_timestamp(comment['CommentCreatedDate'])}"
        )
        current_header = (
            "Azure DevOps comment\n"
            f"Created by: {comment['CommentCreatedBy']}\n"
            f"Created: {format_ado_timestamp(comment['CommentCreatedDate'])}"
        )
        if pending(
            comment["WorkItemId"], "comment", [source_id, grouped_id],
            [header + comment["PlainText"], jira_comment_matching_text(current_header, comment["PlainText"])],
            source_data=comment,
        ):
            text = " ".join(comment["PlainText"].split())
            if text and any(
                text in " ".join(get_jira_comment_text(existing.get("body", {})).split())
                for existing in jira_comments
            ):
                raise RuntimeError(
                    f"A Jira comment may already contain the ADO comment on item "
                    f"{comment['WorkItemId']}; manual review is required."
                )
            pending_comments.append(comment)
    pending_statuses = [
        item for item in statuses
        if pending(
            item["work_item_id"], "state", [f"{item['state']}:{item['changed_date']}"],
            [f"[SYNCFORGE_STATE:{item['work_item_id']}:{item['state']}:{item['changed_date']}]",
             f"[ADO_TO_JIRA_STATE:{item['work_item_id']}:{item['state']}:{item['changed_date']}]"],
            source_data=item,
        )
    ]
    pending_fields = [
        item for item in field_updates
        if pending(
            item["work_item_id"], "fields", [str(item["revision"])],
            [f"[SYNCFORGE_FIELDS:{item['work_item_id']}:{item['revision']}]",
             f"[ADO_TO_JIRA_FIELDS:{item['work_item_id']}:{item['revision']}]"],
            source_data=item,
        )
    ]
    if pending_comments or pending_statuses or pending_fields:
        for comment in jira_comments:
            text = get_jira_comment_text(comment.get("body", {}))
            markers = re.findall(r"(?:SYNCFORGE|ADO_TO_JIRA)_GROUP:[^\]\s]+", text)
            if any(
                f"[{marker.replace('ADO_TO_JIRA_GROUP:', 'SYNCFORGE_GROUP:')}]" not in known_markers
                for marker in markers
            ):
                raise RuntimeError(
                    "A Jira grouped comment has no recoverable source-event mapping; "
                    "manual review is required before posting."
                )
    return pending_comments, pending_statuses, pending_fields, recovered_groups, list(resolutions.values())


def _post_or_reconcile_comment(
    jira_issue_key,
    header,
    body,
    attachment_links,
    jira_api_token,
    marker,
    legacy_text=None,
    source_url=None,
    display_title=None,
):
    for attempt in range(4):
        try:
            kwargs = {"sync_marker": marker}
            if source_url:
                kwargs["source_url"] = source_url
            if display_title:
                kwargs["display_title"] = display_title
            created = jira_client.add_jira_comment(
                jira_issue_key,
                header,
                body,
                attachment_links,
                jira_api_token,
                **kwargs,
            )
            return created, "posted"
        except requests.ConnectTimeout:
            if attempt == 3:
                raise
            time.sleep(min(0.5 * (2**attempt), 8))
        except requests.RequestException:
            try:
                _, _, refreshed_comments = jira_client.get_jira_issue_data(
                    jira_issue_key, jira_api_token
                )
            except requests.RequestException:
                raise RuntimeError(
                    "Jira comment outcome could not be verified; manual review is required."
                ) from None
            existing = _find_jira_comment(
                refreshed_comments, marker=marker
            )
            if existing and existing.get("id"):
                return existing, "reconciled"
            raise RuntimeError(
                "Jira comment outcome could not be verified; manual review is required."
            ) from None


def _record_failure(failures, message, jira_issue_key, event_type, **source):
    message = redact_text(message)
    failures.append(message)
    RUNTIME.run_state["failure_details"] = list(failures)
    _record_decision(
        jira_issue_key,
        event_type,
        "failed",
        details={"reason": message},
        **source,
    )
    LOGGER.error("%s", message)
    if RUNTIME.config.failure_mode == "stop":
        raise RuntimeError(f"Stopped on first sync error: {message}")


def _format_ado_retrieval_error(work_item, error):
    work_item_id = work_item["work_item_id"]
    pat_env_var = f"AZDO_{work_item['prefix'].upper()}_PAT"
    original_message = str(error)
    response = getattr(error, "response", None)
    status_code = getattr(error, "status_code", None)
    if status_code is None and response is not None:
        status_code = getattr(response, "status_code", None)

    lower_message = original_message.lower()
    access_error = status_code in {401, 403} or any(
        marker in lower_message
        for marker in (
            "access denied",
            "unauthorized",
            "authentication failed",
            "personal access token",
            "tf400813",
        )
    )
    if access_error:
        return (
            f"ADO work item {work_item_id}: Azure DevOps rejected the Personal "
            f"Access Token (PAT) for {pat_env_var}. It may be expired, invalid, "
            f"or lacking Work Items read permission. "
            f"Refer to README.md under \"Update an expired Azure DevOps PAT\" "
            f"for steps to create and save a replacement, then restart the launcher. "
            f"Error type: {type(error).__name__}"
        )
    return f"ADO work item {work_item_id}: retrieval failed ({type(error).__name__})."


def _record_issue_creation_decision(
    jira_issue_key, prefix, work_item_id, decision, **details
):
    RUNTIME.ledger.record_decision(
        run_id=RUNTIME.run_id,
        jira_issue_key=jira_issue_key or "CREATION_PENDING",
        source_org=RUNTIME.config.ado_configs[prefix]["organization_url"],
        work_item_id=work_item_id,
        event_type="issue_creation",
        source_id=work_item_id,
        decision=decision,
        details=details,
    )


def _confirm_jira_issue_creation():
    return get_confirmation("Create this Jira ticket? (yes/no): ", get_prompt_input)


def _get_required_jira_field_errors(error):
    response = getattr(error, "response", None)
    if response is None:
        return {}
    try:
        payload = response.json()
    except ValueError:
        return {}
    if not isinstance(payload, dict) or not isinstance(payload.get("errors"), dict):
        return {}
    return {
        field_id: "Jira reports this field is required."
        for field_id, message in payload["errors"].items()
        if (
            isinstance(field_id, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,99}", field_id)
            and isinstance(message, str)
            and re.search(r"\brequired\b", message, re.I)
        )
    }


def _find_jira_field_metadata(field_id, field_metadata):
    for field in field_metadata:
        if not isinstance(field, dict):
            continue
        metadata_id = field.get("fieldId") or field.get("id") or field.get("key")
        field_name = str(field.get("name") or "").casefold()
        if metadata_id == field_id or field_name == field_id.casefold():
            return field
    return None


def _jira_field_option_label(option):
    if isinstance(option, dict):
        for key in ("value", "name", "label", "key"):
            if option.get(key) is not None:
                return str(option[key])
    return str(option)


def _serialize_jira_field_value(field_metadata, selected_value):
    schema = field_metadata.get("schema", {})
    field_type = schema.get("type") if isinstance(schema, dict) else None
    if isinstance(selected_value, dict):
        if selected_value.get("id") is not None:
            serialized = {"id": str(selected_value["id"])}
        elif selected_value.get("value") is not None:
            serialized = {"value": selected_value["value"]}
        else:
            serialized = selected_value
    else:
        serialized = selected_value
        if field_type == "option":
            serialized = {"value": selected_value}
    if field_type == "array":
        return [serialized]
    return serialized


_GENERATED_JIRA_FIELDS = {"project", "issuetype", "summary", "description", "labels"}


class JiraCreateReview(RuntimeError):
    """Jira creation cannot proceed without manual configuration review."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def _casefold_value(mapping, key, default=None):
    if not isinstance(mapping, dict):
        raise RuntimeError("Jira field-default configuration must be an object.")
    matches = [value for name, value in mapping.items() if isinstance(name, str) and name.casefold() == key.casefold()]
    if len(matches) > 1:
        raise RuntimeError(f"Ambiguous Jira field-default configuration for {key}.")
    return matches[0] if matches else default


def _jira_mapping_defaults(prefix, ado_type, jira_type):
    config = RUNTIME.config.ado_configs[prefix].get("jira_create_field_defaults", {})
    by_type = _casefold_value(config, ado_type, {})
    defaults = _casefold_value(by_type, jira_type, {})
    if not isinstance(defaults, dict):
        raise RuntimeError("Jira field defaults must be an object.")
    return defaults


def _validate_jira_create_fields(metadata, defaults):
    if not isinstance(metadata, list) or not metadata:
        raise RuntimeError("Jira create-field metadata is empty or invalid; manual review is required.")
    fields = {}
    for field in metadata:
        if not isinstance(field, dict) or not isinstance(field.get("required"), bool):
            raise RuntimeError("Jira create-field metadata is incomplete; manual review is required.")
        field_id = field.get("fieldId") or field.get("id") or field.get("key")
        if not isinstance(field_id, str) or not field_id or field_id in fields:
            raise RuntimeError("Jira create-field identifiers are missing or ambiguous; manual review is required.")
        fields[field_id] = field
    for field_id in defaults:
        if field_id in _GENERATED_JIRA_FIELDS or field_id not in fields:
            raise RuntimeError(f"Configured Jira field {field_id} is unavailable or managed by SyncForge.")
    validated = {}
    for field_id, field in fields.items():
        if field_id in _GENERATED_JIRA_FIELDS:
            continue
        if field_id not in defaults:
            if field["required"] and field.get("hasDefaultValue") is not True:
                raise RuntimeError(f"Required Jira field {field.get('name', field_id)} ({field_id}) has no approved default.")
            continue
        value = defaults[field_id]
        schema = field.get("schema")
        if not isinstance(schema, dict):
            raise RuntimeError(f"Jira field {field_id} has no supported schema.")
        field_type = schema.get("type")
        options = field.get("allowedValues")
        if field_type == "option" or (field_type == "array" and schema.get("items") == "option"):
            if not isinstance(options, list) or not options:
                raise RuntimeError(f"Jira field {field_id} has no available options to validate.")
            values = value if field_type == "array" and isinstance(value, list) else [value]
            if not values:
                raise RuntimeError(f"Jira field {field_id} requires at least one approved option.")
            checked = []
            for entry in values:
                if not isinstance(entry, dict) or set(entry) not in ({"id"}, {"value"}):
                    raise RuntimeError(f"Invalid configured value for Jira field {field_id}.")
                key = next(iter(entry))
                if not isinstance(entry[key], (str, int)) or isinstance(entry[key], bool) or not str(entry[key]).strip():
                    raise RuntimeError(f"Invalid configured value for Jira field {field_id}.")
                matching = [option for option in options if isinstance(option, dict)
                            and option.get(key) is not None
                            and str(option[key]).casefold() == str(entry[key]).casefold()]
                if len(matching) != 1 or matching[0].get("disabled") is True:
                    raise RuntimeError(f"Invalid configured value for Jira field {field_id}; review the available choices.")
                checked.append(_serialize_jira_field_value({**field, "schema": {"type": "option"}}, matching[0]))
            validated[field_id] = checked if field_type == "array" else checked[0]
        elif field_type == "string" and isinstance(value, str) and value.strip():
            validated[field_id] = value
        elif field_type in {"number", "integer"} and isinstance(value, (int, float)) and not isinstance(value, bool):
            if field_type == "integer" and not isinstance(value, int):
                raise RuntimeError(f"Invalid configured value for Jira field {field_id}.")
            validated[field_id] = value
        else:
            raise RuntimeError(f"Unsupported or invalid configured value for Jira field {field_id}.")
    return validated


def _metadata_review_details(metadata, defaults=None):
    if not isinstance(metadata, list):
        return []
    details = []
    for field in metadata:
        if not isinstance(field, dict):
            continue
        field_id = field.get("fieldId") or field.get("id") or field.get("key")
        if field.get("required") is not True and field_id not in (defaults or {}):
            continue
        if field_id in _GENERATED_JIRA_FIELDS:
            continue
        schema = field.get("schema") if isinstance(field.get("schema"), dict) else {}
        entry = {"field_id": field_id, "name": field.get("name"), "type": schema.get("type")}
        if schema.get("type") == "option" or (schema.get("type") == "array" and schema.get("items") == "option"):
            options = field.get("allowedValues")
            if isinstance(options, list):
                entry["choices"] = [_jira_field_option_label(option) for option in options]
        details.append(entry)
    return details


def _prompt_for_required_jira_field(field_metadata, error_message):
    field_name = field_metadata.get("name") or field_metadata.get("fieldId")
    field_id = field_metadata.get("fieldId") or field_metadata.get("id")
    field_prefix = f"{field_name}:"
    has_field_prefix = error_message.casefold().startswith(field_prefix.casefold())
    if has_field_prefix:
        error_message = error_message[len(field_prefix):].strip()
    print_error("\nJira requires an additional field to create this ticket.")
    print_error(
        error_message if has_field_prefix else f"{field_name}: {error_message}"
    )
    options = field_metadata.get("allowedValues")
    if isinstance(options, list) and options:
        options = [option for option in options if isinstance(option, dict) and option.get("disabled") is not True]
        if not options:
            raise RuntimeError(f"Jira field {field_name} has no enabled options.")
        print_error(f"Available options for {field_name}:")
        for index, option in enumerate(options, start=1):
            print_error(f"  {index}. {_jira_field_option_label(option)}")
        while True:
            selection = get_prompt_input(
                f"Choose an option number or enter its name for {field_name}: "
            ).strip()
            if selection.isdigit() and 1 <= int(selection) <= len(options):
                selected_value = options[int(selection) - 1]
                break
            selected_value = next(
                (
                    option
                    for option in options
                    if _jira_field_option_label(option).casefold()
                    == selection.casefold()
                ),
                None,
            )
            if selected_value is not None:
                break
            print_error("Choose one of the listed options.")
    else:
        print_error(
            f"Jira did not provide selectable options for {field_name}; "
            "enter the required value."
        )
        while True:
            selected_value = get_prompt_input(f"{field_name}: ").strip()
            if selected_value:
                break
            print_error(f"A value is required for Jira field {field_name}. Please try again.")
        schema = field_metadata.get("schema", {})
        field_type = schema.get("type") if isinstance(schema, dict) else None
        if field_type == "option":
            selected_value = {"value": selected_value}
    return field_id, _serialize_jira_field_value(field_metadata, selected_value)


def _create_jira_issue_with_required_fields(
    project_key,
    issue_type_id,
    summary,
    description,
    label,
    jira_api_token,
    unattended=False,
    approved_defaults=None,
):
    additional_fields = dict(approved_defaults or {})
    while True:
        try:
            return jira_client.create_jira_issue(
                project_key=project_key,
                issue_type_id=issue_type_id,
                summary=summary,
                description=description,
                label=label,
                jira_api_token=jira_api_token,
                additional_fields=dict(additional_fields),
            )
        except requests.HTTPError as error:
            required_errors = _get_required_jira_field_errors(error)
            if not required_errors:
                raise
            if unattended:
                raise RuntimeError(
                    "Jira requires additional create fields "
                    f"({', '.join(required_errors)}); configure Jira so these "
                    "fields have defaults before running unattended."
                ) from None
            metadata = jira_client.get_jira_issue_create_field_metadata(
                project_key,
                issue_type_id,
                jira_api_token,
            )
            required_fields = list(required_errors.items())
            resolved_fields = {}
            index = 0
            while index < len(required_fields):
                field_id, error_message = required_fields[index]
                if field_id in additional_fields:
                    print_error(
                        f"Jira still requires {field_id} after its value was provided."
                    )
                    raise RuntimeError(
                        f"Jira rejected the selected value for required field {field_id}: "
                        f"{error_message}"
                    ) from None
                field_metadata = _find_jira_field_metadata(field_id, metadata)
                if field_metadata is None:
                    print_error(
                        f"Jira requires field {field_id}, but did not return "
                        "its create options."
                    )
                    raise RuntimeError(
                        f"Jira requires {field_id}, but its create-field metadata "
                        "was unavailable."
                    ) from None
                field_metadata.setdefault("fieldId", field_id)
                try:
                    resolved_field_id, field_value = _prompt_for_required_jira_field(
                        field_metadata,
                        error_message,
                    )
                except NavigationBack:
                    if index == 0:
                        raise
                    index -= 1
                    previous_field_id = required_fields[index][0]
                    additional_fields.pop(resolved_fields.pop(previous_field_id), None)
                    continue
                additional_fields[resolved_field_id] = field_value
                resolved_fields[field_id] = resolved_field_id
                index += 1
            additional_fields = _validate_jira_create_fields(metadata, additional_fields)


def _get_ado_work_item(prefix, work_item_id):
    prefix_config = RUNTIME.config.ado_configs[prefix]
    pat_env_var = f"AZDO_{prefix.upper()}_PAT"
    work_item = {
        "work_item_id": int(work_item_id),
        "prefix": prefix,
        "organization_url": prefix_config["organization_url"],
        "pat": get_required_environment_variable(pat_env_var),
    }
    try:
        connection = Connection(
            base_url=work_item["organization_url"],
            creds=BasicAuthentication("", work_item["pat"]),
        )
        tracking_client = connection.clients.get_work_item_tracking_client()
        return work_item, tracking_client, call_with_retry(
            tracking_client.get_work_item, work_item["work_item_id"]
        )
    except Exception as error:
        raise RuntimeError(_format_ado_retrieval_error(work_item, error)) from None


def _available_jira_issue_types(prefix, jira_api_token):
    issue_types = jira_client.get_jira_project_issue_types(prefix, jira_api_token)
    available_types = {}
    for issue_type in issue_types:
        if not isinstance(issue_type, dict):
            raise RuntimeError(f"Invalid Jira issue-type metadata for {prefix}.")
        name = issue_type.get("name")
        if not name or not issue_type.get("id") or issue_type.get("subtask"):
            continue
        if not isinstance(name, str) or name.casefold() in available_types:
            raise RuntimeError(f"Ambiguous Jira issue-type metadata for {prefix}.")
        available_types[name.casefold()] = issue_type
    if not available_types:
        raise RuntimeError(f"No standard Jira issue types are available in {prefix}.")
    return available_types


def _resolve_jira_issue_type(prefix, ado_work_item_type, jira_api_token, unattended=False):
    prefix_config = RUNTIME.config.ado_configs[prefix]
    available_types = _available_jira_issue_types(prefix, jira_api_token)

    mappings = prefix_config.get("jira_issue_type_mappings", {})
    if not isinstance(mappings, dict):
        raise RuntimeError(
            f"jira_issue_type_mappings for {prefix} must be an object."
        )
    matching_mappings = [
        value for key, value in mappings.items()
        if str(key).casefold() == ado_work_item_type.casefold()
    ]
    if len(matching_mappings) > 1:
        raise RuntimeError(f"Ambiguous Jira issue-type mappings for ADO type '{ado_work_item_type}' in {prefix}.")
    mapped_type = matching_mappings[0] if matching_mappings else None
    if mapped_type:
        selected = available_types.get(str(mapped_type).casefold())
        if selected:
            return selected
        print(
            f"The saved Jira issue type '{mapped_type}' is no longer available "
            f"in project {prefix}; choose a replacement."
        )

    if unattended:
        raise JiraCreateReview(
            f"No valid Jira issue-type mapping for ADO type '{ado_work_item_type}' "
            f"in {prefix}; configure jira_issue_type_mappings before running unattended.",
            {"available_issue_types": sorted(item["name"] for item in available_types.values())},
        )

    return _configure_jira_mapping(prefix, ado_work_item_type, jira_api_token, available_types)


def _configure_jira_mapping(prefix, ado_work_item_type, jira_api_token, available_types=None):
    if available_types is None:
        available_types = _available_jira_issue_types(prefix, jira_api_token)
    if not available_types:
        raise RuntimeError(f"No standard Jira issue types are available in {prefix}.")
    names = sorted((item["name"] for item in available_types.values()), key=str.casefold)
    print(f"Configure Jira mapping for ADO type '{ado_work_item_type}' in {prefix}.")
    while True:
        for index, name in enumerate(names, 1):
            print(f"{index}. {name}")
        choice = get_prompt_input(
            f"Map '{ado_work_item_type}' to which Jira issue type (number or name)? "
        ).strip()
        name = names[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(names) else choice
        selected = available_types.get(name.casefold())
        if not selected:
            print_error("Enter one of the available Jira issue-type numbers or names.")
            continue
        metadata = jira_client.get_jira_issue_create_field_metadata(prefix, selected["id"], jira_api_token)
        required = [
            field for field in metadata
            if isinstance(field, dict) and field.get("required") is True
            and (field.get("fieldId") or field.get("id") or field.get("key")) not in _GENERATED_JIRA_FIELDS
            and field.get("hasDefaultValue") is not True
        ]
        defaults = {}
        index = 0
        while index < len(required):
            field = required[index]
            try:
                field_id, value = _prompt_for_required_jira_field(field, "A value is required.")
            except NavigationBack:
                if index == 0:
                    break
                index -= 1
                previous = required[index]
                defaults.pop(previous.get("fieldId") or previous.get("id") or previous.get("key"), None)
                continue
            if not field_id:
                raise RuntimeError("Jira create-field metadata has no field identifier.")
            schema = field.get("schema", {})
            if schema.get("type") in {"number", "integer"} and isinstance(value, str):
                try:
                    value = int(value) if schema["type"] == "integer" else float(value)
                except ValueError:
                    print_error("Enter a valid number.")
                    continue
            defaults[field_id] = value
            index += 1
        if index < len(required):
            continue
        validated = _validate_jira_create_fields(metadata, defaults)
        print(f"Configuration summary: {prefix} / {selected['name']} / {ado_work_item_type}")
        for field_id, value in validated.items():
            field = _find_jira_field_metadata(field_id, metadata)
            options = field.get("allowedValues", []) if field else []
            choice = next(
                (option for option in options if isinstance(option, dict) and isinstance(value, dict)
                 and option.get("id") is not None and str(option["id"]) == str(value.get("id"))),
                None,
            )
            label = _jira_field_option_label(choice) if choice else value
            print(f"- {field.get('name', field_id) if field else field_id} ({field_id}): {label}")
        try:
            confirmed = get_confirmation("Save this Jira mapping and defaults? (yes/no): ", get_prompt_input)
        except NavigationBack:
            continue
        if not confirmed:
            raise WorkflowCancelled()
        save_jira_issue_type_mapping(prefix, ado_work_item_type, selected["name"], validated)
        print(f"Saved mapping: {ado_work_item_type} -> {selected['name']}.")
        return selected


def _select_ado_mapping_option(label, options):
    if not options:
        raise RuntimeError(f"No Azure DevOps {label} available for selection.")
    print(f"\nAvailable Azure DevOps {label}:")
    for index, option in enumerate(options, 1):
        print(f"{index}. {option}")
    while True:
        choice = get_prompt_input(f"Select {label} by number or name: ").strip()
        if choice.isdigit():
            if 1 <= int(choice) <= len(options):
                return options[int(choice) - 1]
        else:
            match = next((option for option in options if option.casefold() == choice.casefold()), None)
            if match:
                return match
        print_error("Choose one of the listed numbers or names.")


def configure_jira_mapping():
    while True:
        prefix = get_prompt_input("Jira project / ADO organization prefix: ").strip()
        configured = next((name for name in RUNTIME.config.ado_configs if name.casefold() == prefix.casefold()), None)
        if not configured:
            print_error("Enter a configured organization prefix.")
            continue
        organization_url = RUNTIME.config.ado_configs[configured]["organization_url"]
        pat = get_required_environment_variable(f"AZDO_{configured.upper()}_PAT")
        projects = ado_client.list_ado_projects(organization_url, pat)
        while True:
            try:
                project = _select_ado_mapping_option("projects", projects)
            except NavigationBack:
                break
            types = ado_client.list_ado_work_item_types(organization_url, project, pat)
            while True:
                try:
                    ado_type = _select_ado_mapping_option("work-item types", types)
                except NavigationBack:
                    break
                try:
                    token = get_required_environment_variable("JIRA_API_TOKEN")
                    _configure_jira_mapping(configured, ado_type, token)
                    return
                except NavigationBack:
                    continue


def _build_jira_issue_description(prefix, work_item_id, ado_fields):
    source_url = (
        RUNTIME.config.ado_configs[prefix]["organization_url"].rstrip("/")
        + f"/_workitems/edit/{work_item_id}"
    )
    content = [
        {
            "type": "paragraph",
            "content": [
                jira_link_node(f"View ADO Work Item {work_item_id}", source_url),
            ],
        }
    ]
    preview_lines = [f"ADO work item {work_item_id}: {source_url}"]
    configured_fields = RUNTIME.config.ado_configs[prefix].get(
        "jira_description_fields", []
    )
    if not isinstance(configured_fields, list):
        raise RuntimeError(f"jira_description_fields for {prefix} must be a list.")
    description_fields = [
        {
            "field_reference_name": "System.Description",
            "label": "Description",
        },
        {
            "field_reference_name": "Microsoft.VSTS.Common.AcceptanceCriteria",
            "label": "Acceptance Criteria",
        },
        *configured_fields,
    ]
    seen_fields = set()
    for field_mapping in description_fields:
        if not isinstance(field_mapping, dict):
            raise RuntimeError(
                f"Each jira_description_fields entry for {prefix} must be an object."
            )
        field_reference_name = field_mapping.get("field_reference_name")
        label = field_mapping.get("label")
        if not isinstance(field_reference_name, str) or not isinstance(label, str):
            raise RuntimeError(
                f"Each jira_description_fields entry for {prefix} needs "
                "field_reference_name and label strings."
            )
        if field_reference_name in seen_fields:
            continue
        seen_fields.add(field_reference_name)
        value = redact_field(field_reference_name, ado_fields.get(field_reference_name))
        plain_value = remove_html_formatting(str(value)) if value else ""
        field_content = ado_html_to_jira_adf_content(
            value, image_organization_url=RUNTIME.config.ado_configs[prefix]["organization_url"],
        )
        if not plain_value and not field_content:
            continue
        content.append(
            {
                "type": "paragraph",
                "content": [
                    {
                        "type": "text",
                        "text": label,
                        "marks": [{"type": "strong"}],
                    }
                ],
            }
        )
        if value and re.search(r"<\s*img\b", str(value), re.IGNORECASE):
            preview_value = "\n".join(
                get_jira_comment_text(block) for block in field_content
            )
        else:
            preview_value = plain_value
        preview_lines.extend(["", label, preview_value])
        content.extend(field_content)
    return {"type": "doc", "version": 1, "content": content}, "\n".join(preview_lines)


def _create_or_reuse_jira_issue(
    prefix,
    work_item_id,
    jira_api_token,
    preview_only=False,
    approved=False,
    ado_project=None,
    unattended=False,
    prepared_source=None,
):
    if unattended and not (approved or preview_only):
        raise RuntimeError("Unattended ticket creation requires prior approval.")
    work_item_id = normalize_ado_work_item_id(work_item_id)
    prefix_config = RUNTIME.config.ado_configs[prefix]
    source_org = prefix_config["organization_url"]
    associations = validate_jira_associations(
        prefix, prefix_config.get("jira_associations", [])
    )
    if any(entry["work_item_id"] == str(work_item_id) for entry in associations):
        raise RuntimeError(
            f"ADO work item {work_item_id} has approved Jira associations; "
            "select an existing Jira target instead of creating an issue."
        )
    normalized_prefix = "".join(
        character.lower() for character in prefix if character.isalnum()
    )
    label = f"ado-{normalized_prefix}-{work_item_id}"
    ado_project = ado_project or prefix
    source_url = (
        source_org.rstrip("/")
        + f"/_workitems/edit/{work_item_id}"
    )

    def find_existing_issues():
        try:
            return _unique_jira_keys(jira_client.find_jira_issues_by_authoritative_reference(
                prefix, label, source_url, jira_api_token,
            ))
        except (requests.RequestException, RuntimeError, ValueError) as error:
            RUNTIME.ledger.record_matching_decision(
                RUNTIME.run_id, source_org, ado_project, work_item_id,
                None, "matching_failure", source_url, candidates=[],
                details={"error": type(error).__name__},
            )
            raise RuntimeError(
                f"Could not verify an existing Jira ticket for ADO work item {work_item_id} "
                f"({type(error).__name__})."
            ) from None

    ledger_mapping = RUNTIME.ledger.get_created_issue(
        source_org, work_item_id, prefix
    )
    claim = RUNTIME.ledger.get_creation_claim(
        source_org,
        ado_project,
        work_item_id,
        prefix,
    )
    stale_claim = None
    if isinstance(claim, dict) and claim.get("jira_issue_key"):
        try:
            jira_client.get_jira_issue_data(
                claim["jira_issue_key"],
                jira_api_token,
                include_comments=False,
            )
        except requests.HTTPError as error:
            if getattr(error.response, "status_code", None) != 404:
                raise
            stale_claim = claim
        else:
            if (
                not ledger_mapping
                or ledger_mapping["jira_issue_key"].casefold() == claim["jira_issue_key"].casefold()
            ):
                jira_issue_key = (
                    ledger_mapping["jira_issue_key"] if ledger_mapping else claim["jira_issue_key"]
                )
                marker_matches = find_existing_issues()
                if any(key.casefold() != jira_issue_key.casefold() for key in marker_matches):
                    candidates = _unique_jira_keys([jira_issue_key, *marker_matches])
                    RUNTIME.ledger.record_matching_decision(
                        RUNTIME.run_id, source_org, ado_project, work_item_id,
                        jira_issue_key, "ambiguous_match", source_url,
                        candidates=candidates, details={"reason": "creation claim/Jira mapping conflict"},
                    )
                    _print_review_required(
                        "The verified creation claim conflicts with Jira matches; no ticket was created.",
                        prefix, work_item_id, candidates, multiple=True, unattended=unattended,
                    )
                    return None, False
                if not ledger_mapping and not preview_only:
                    RUNTIME.ledger.save_created_issue(
                        source_org, work_item_id, prefix, jira_issue_key, label,
                    )
                RUNTIME.ledger.record_matching_decision(
                    RUNTIME.run_id,
                    source_org,
                    ado_project,
                    work_item_id,
                    jira_issue_key,
                    "existing_verified_mapping",
                    source_url,
                    candidates=[jira_issue_key],
                    details={"source": "creation_claim"},
                )
                if preview_only:
                    print(
                        f"Preview: verified existing Jira issue "
                        f"{_terminal_jira(jira_issue_key, unattended)} for ADO "
                        f"{_terminal_ado(prefix, work_item_id, unattended)}."
                    )
                return jira_issue_key, True
            RUNTIME.ledger.record_matching_decision(
                RUNTIME.run_id, source_org, ado_project, work_item_id,
                ledger_mapping["jira_issue_key"], "ambiguous_match", source_url,
                candidates=[ledger_mapping["jira_issue_key"], claim["jira_issue_key"]],
                details={"reason": "ledger/creation claim conflict"},
            )
            _print_review_required(
                f"Conflicting verified Jira mappings: {ledger_mapping['jira_issue_key']} "
                f"and {claim['jira_issue_key']}. No ticket was created.",
                prefix,
                work_item_id,
                [ledger_mapping["jira_issue_key"], claim["jira_issue_key"]],
                unattended=unattended,
            )
            return None, False

    stale_mapping = None
    if ledger_mapping:
        jira_issue_key = ledger_mapping["jira_issue_key"]
        try:
            jira_client.get_jira_issue_data(
                jira_issue_key,
                jira_api_token,
                include_comments=False,
            )
        except requests.HTTPError as error:
            if getattr(error.response, "status_code", None) != 404:
                raise
            stale_mapping = jira_issue_key
            ledger_mapping = None
            print(
                f"Previously linked Jira issue {jira_issue_key} no longer exists; "
                "continuing with ticket matching."
            )
        else:
            LOGGER.info(
                "Reusing Jira issue %s recorded for ADO work item %s.",
                jira_issue_key,
                work_item_id,
            )
            RUNTIME.ledger.record_matching_decision(
                RUNTIME.run_id,
                source_org,
                ado_project,
                work_item_id,
                jira_issue_key,
                "existing_verified_mapping",
                source_url,
                candidates=[jira_issue_key],
                details={"source": "ledger"},
            )
            marker_matches = find_existing_issues()
            if len(marker_matches) > 1:
                RUNTIME.ledger.record_matching_decision(
                    RUNTIME.run_id,
                    source_org,
                    ado_project,
                    work_item_id,
                    jira_issue_key,
                    "ambiguous_match",
                    source_url,
                    candidates=marker_matches,
                )
                _print_review_required(
                    "More than one Jira issue has the duplicate-prevention marker; "
                    "no issue was selected and no ticket was created.",
                    prefix,
                    work_item_id,
                    marker_matches,
                    multiple=True,
                    unattended=unattended,
                )
                return None, False
            if marker_matches and jira_issue_key.casefold() != marker_matches[0].casefold():
                RUNTIME.ledger.record_matching_decision(
                    RUNTIME.run_id,
                    source_org,
                    ado_project,
                    work_item_id,
                    jira_issue_key,
                    "ambiguous_match",
                    source_url,
                    candidates=[
                        jira_issue_key,
                        *marker_matches,
                    ],
                    details={"reason": "ledger/Jira mapping conflict"},
                )
                _print_review_required(
                    f"The verified ledger mapping {jira_issue_key} conflicts with "
                    f"the Jira marker match {marker_matches[0]}; no ticket was created.",
                    prefix,
                    work_item_id,
                    [jira_issue_key, marker_matches[0]],
                    unattended=unattended,
                )
                return None, False
            return jira_issue_key, True

    existing_issues = find_existing_issues()
    if len(existing_issues) > 1:
        RUNTIME.ledger.record_matching_decision(
                RUNTIME.run_id,
                source_org,
                ado_project,
                work_item_id,
                None,
                "ambiguous_match",
                source_url,
                candidates=existing_issues,
        )
        _print_review_required(
            f"Multiple authoritative Jira matches were found: "
            f"{', '.join(existing_issues)}. No ticket was selected or created.",
            prefix,
            work_item_id,
            existing_issues,
            multiple=True,
            unattended=unattended,
        )
        return None, False
    if stale_mapping and not preview_only:
        RUNTIME.ledger.delete_created_issue(
            source_org, work_item_id, prefix, stale_mapping,
        )
        LOGGER.info(
            "Removed stale Jira issue mapping %s for ADO work item %s.",
            stale_mapping, work_item_id,
        )
    if existing_issues:
        jira_issue_key = existing_issues[0]
        if ledger_mapping and ledger_mapping["jira_issue_key"].casefold() != jira_issue_key.casefold():
            RUNTIME.ledger.record_matching_decision(
                RUNTIME.run_id,
                source_org,
                ado_project,
                work_item_id,
                jira_issue_key,
                "ambiguous_match",
                source_url,
                candidates=[
                    ledger_mapping["jira_issue_key"],
                    jira_issue_key,
                ],
                details={"reason": "ledger/Jira mapping conflict"},
            )
            _print_review_required(
                f"The ledger maps to {ledger_mapping['jira_issue_key']} but "
                f"authoritative Jira search found {jira_issue_key}.",
                prefix,
                work_item_id,
                [ledger_mapping["jira_issue_key"], jira_issue_key],
                unattended=unattended,
            )
            return None, False
        if not preview_only:
            RUNTIME.ledger.save_created_issue(
                source_org,
                work_item_id,
                prefix,
                jira_issue_key,
                label,
            )
        RUNTIME.ledger.record_matching_decision(
            RUNTIME.run_id,
            source_org,
            ado_project,
            work_item_id,
            jira_issue_key,
            "existing_jira_discovery",
            source_url,
            candidates=[jira_issue_key],
        )
        if preview_only:
            print(
                f"Preview: verified existing Jira issue "
                f"{_terminal_jira(jira_issue_key, unattended)} discovered "
                "through an authoritative ADO reference."
            )
        return jira_issue_key, True

    if isinstance(claim, dict) and not claim.get("jira_issue_key"):
        raise RuntimeError(
            f"ADO work item {work_item_id} has an unresolved Jira creation claim; "
            "manual review is required before creating an issue."
        )

    _, _, ado_work_item = _get_ado_work_item(prefix, work_item_id)
    ado_fields = getattr(ado_work_item, "fields", {}) or {}
    ado_work_item_type = ado_fields.get("System.WorkItemType")
    title = ado_fields.get("System.Title")
    if not isinstance(ado_work_item_type, str) or not ado_work_item_type.strip():
        raise RuntimeError(f"ADO work item {work_item_id} has no work item type.")
    if not isinstance(title, str) or not title.strip():
        raise RuntimeError(f"ADO work item {work_item_id} has no title.")

    metadata = None
    defaults = {}
    try:
        issue_type = _resolve_jira_issue_type(
            prefix, ado_work_item_type.strip(), jira_api_token, unattended=unattended
        )
        metadata = jira_client.get_jira_issue_create_field_metadata(prefix, issue_type["id"], jira_api_token)
        defaults = _jira_mapping_defaults(prefix, ado_work_item_type.strip(), issue_type["name"])
        approved_defaults = _validate_jira_create_fields(metadata, defaults)
    except (requests.RequestException, RuntimeError, ValueError) as error:
        message = f"Jira creation validation failed ({type(error).__name__}); manual review is required."
        review_details = {"reason": message, "ado_type": ado_work_item_type,
                          "fields": _metadata_review_details(metadata, defaults)}
        if isinstance(error, JiraCreateReview):
            review_details.update(error.details)
        _record_decision(
            "CREATION_PENDING", "jira_create_validation", "review_required",
            source_org=source_org, work_item_id=work_item_id, source_id=work_item_id,
            details=review_details,
        )
        raise JiraCreateReview(message) from None
    _record_decision(
        "CREATION_PENDING", "jira_create_validation", "validated",
        source_org=source_org, work_item_id=work_item_id, source_id=work_item_id,
        details={"ado_type": ado_work_item_type, "jira_type": issue_type["name"],
                 "approved_fields": sorted(approved_defaults)},
    )
    summary = redact_text(f"{ado_work_item_type.strip()} {work_item_id} - {title.strip()}")
    description, description_preview = _build_jira_issue_description(
        prefix,
        work_item_id,
        ado_fields,
    )
    print("\nJira ticket creation preview")
    print(f"Azure DevOps organization prefix: {prefix}")
    print(_terminal_ado(prefix, work_item_id, unattended))
    print(f"Jira project: {prefix}")
    print(f"Jira issue type: {issue_type['name']}")
    print(f"Summary: {summary}")
    print(f"Description:\n{description_preview}")
    print(f"Duplicate-prevention label: {label}")
    RUNTIME.ledger.record_matching_decision(
        RUNTIME.run_id,
        source_org,
        ado_project,
        work_item_id,
        None,
        "new_jira_required",
        source_url,
        candidates=[],
    )
    if not preview_only and not approved and not _confirm_jira_issue_creation():
        update_run_state(
            "cancelled",
            reason="User declined Jira ticket creation.",
            jira_issue_key=None,
            work_item_ids=[str(work_item_id)],
            source_orgs=[source_org],
        )
        _record_issue_creation_decision(
            None,
            prefix,
            work_item_id,
            "cancelled",
            marker=label,
            summary=summary,
        )
        print("Jira ticket creation cancelled; no ticket was created.")
        return None, False

    revision = getattr(ado_work_item, "rev", None)
    if revision is None:
        revision = ado_fields.get("System.Rev")
    try:
        revision = int(revision)
        if revision < 1:
            raise ValueError("invalid revision")
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            f"Cannot prepare ADO work item {work_item_id} for Jira creation: "
            "its revision is missing or invalid."
        ) from error
    prepared_updates = {}
    if revision > 1:
        pat = get_required_environment_variable(f"AZDO_{prefix.upper()}_PAT")
        prepared_updates = {
            number: ado_client.get_work_item_field_update(source_org, int(work_item_id), number, pat)
            for number in range(2, revision + 1)
        }
        group_updates(
            [], [], [update for update in prepared_updates.values() if update],
            [], source_org, prefix, RUNTIME.config.update_grouping or {},
        )
    if prepared_source is not None:
        prepared_source.update({
            "revision": revision,
            "changed_date": ado_fields.get("System.ChangedDate"),
            "field_updates": prepared_updates,
        })
    if preview_only:
        print("Preview only: no Jira ticket or ADO/Jira updates were written.")
        return "CREATION_PREVIEW", False

    for update in prepared_updates.values():
        if update and update.get("open_ended_revised_date"):
            _record_decision(
                "CREATION_PENDING", "creation_revision_timestamp", "prepared",
                source_org=source_org, work_item_id=work_item_id,
                source_id=update["revision"], target_id=prefix,
                details={"changed_date": update["changed_date"]},
            )

    if not RUNTIME.ledger.try_begin_creation(
        source_org, ado_project, work_item_id, prefix, label,
        run_id=RUNTIME.run_id, stale_claim=stale_claim,
    ):
        raise RuntimeError(
            f"ADO work item {work_item_id} has a concurrent or changed Jira creation "
            "claim; manual review is required."
        )
    jira_issue_key = _create_jira_issue_with_required_fields(
        project_key=prefix,
        issue_type_id=issue_type["id"],
        summary=summary,
        description=description,
        label=label,
        jira_api_token=jira_api_token,
        unattended=unattended,
        approved_defaults=approved_defaults,
    )
    try:
        RUNTIME.ledger.save_verified_mapping(
            source_org,
            work_item_id,
            prefix,
            jira_issue_key,
            label,
        )
    except Exception as ledger_error:
        LOGGER.exception(
            "Jira ticket %s was created but local ledger mapping failed.",
            jira_issue_key,
        )
        RUNTIME.ledger.set_creation_claim(
            source_org,
            ado_project,
            work_item_id,
            prefix,
            label,
            "created_ledger_pending",
            jira_issue_key=jira_issue_key,
            run_id=RUNTIME.run_id,
        )
        raise RuntimeError(
            f"Jira ticket {jira_issue_key} was created, but the local ledger "
            f"mapping could not be saved ({type(ledger_error).__name__})."
        ) from None
    RUNTIME.ledger.set_creation_claim(
        source_org,
        ado_project,
        work_item_id,
        prefix,
        label,
        "created",
        jira_issue_key=jira_issue_key,
        run_id=RUNTIME.run_id,
    )
    _record_issue_creation_decision(
        jira_issue_key,
        prefix,
        work_item_id,
        "created",
        marker=label,
        issue_type=issue_type["name"],
        summary=summary,
    )
    LOGGER.info(
        "Created Jira issue %s for ADO work item %s.",
        jira_issue_key,
        work_item_id,
    )
    return jira_issue_key, False


def write_comments_csv(comments):
    output_path = BASE_DIR / "work_item_comments.csv"
    with output_path.open("w", newline="", encoding="utf-8-sig") as output_file:
        fieldnames = [
            "ADO",
            "WorkItemId",
            "CommentId",
            "CommentCreatedDate",
            "CommentCreatedBy",
            "CommentText",
            "PlainText",
        ]
        writer = csv.DictWriter(output_file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(redact_value(comments))


def _run_bulk_sync(prefix, work_item_ids):
    print("\nBulk ADO work-item preview")
    print(f"Submitted work items: {len(work_item_ids)}")
    print(f"Work item IDs: {', '.join(work_item_ids)}")

    preview_results = []
    for work_item_id in work_item_ids:
        target = {
            "mode": "bulk_create",
            "prefix": prefix,
            "work_item_ids": [work_item_id],
        }
        print(f"\n[{len(preview_results) + 1}/{len(work_item_ids)}] Previewing ADO {work_item_id}")
        try:
            preview_results.append(
                _run_sync_once(
                    target_override=target,
                    preview_only=True,
                    approved=False,
                )
            )
        except (NavigationBack, WorkflowCancelled):
            raise
        except Exception as error:
            preview_results.append(
                {
                    "work_item_id": work_item_id,
                    "preview": True,
                    "failed": True,
                    "error": type(error).__name__,
                }
            )
            LOGGER.exception("Bulk preview failed for ADO work item %s.", work_item_id)
            print_error(f"Preview failed for ADO {work_item_id} ({type(error).__name__}).")

    while True:
        action = get_prompt_input(
            "Batch action - Preview again (P), approve all (A), "
            "approve individually (I), or cancel (C): "
        ).strip().upper()
        if action not in {"P", "A", "I", "C"}:
            print_error("Choose P, A, I, or C.")
            continue
        if action in {"P", "C"}:
            print("Bulk synchronization cancelled; no Jira writes were performed.")
            update_run_state(
                "cancelled",
                reason="User cancelled bulk preview.",
                work_item_ids=work_item_ids,
            )
            return
        approved_ids = set(work_item_ids)
        if action == "I":
            approved_ids = set()
            print("\nSelect work items individually:")
            index = 0
            while index < len(work_item_ids):
                work_item_id = work_item_ids[index]
                try:
                    if get_confirmation(
                        f"Approve ADO work item {work_item_id}? (yes/no): ",
                        get_prompt_input,
                    ):
                        approved_ids.add(work_item_id)
                    else:
                        approved_ids.discard(work_item_id)
                    index += 1
                except NavigationBack:
                    if index == 0:
                        break
                    index -= 1
            if index < len(work_item_ids):
                continue
        break

    results = []
    for index, work_item_id in enumerate(work_item_ids, start=1):
        if work_item_id not in approved_ids:
            results.append(
                {
                    "work_item_id": work_item_id,
                    "skipped": True,
                }
            )
            print(f"[{index}/{len(work_item_ids)}] Skipped ADO {work_item_id}.")
            continue

        print(f"[{index}/{len(work_item_ids)}] Processing ADO {work_item_id}")
        target = {
            "mode": "bulk_create",
            "prefix": prefix,
            "work_item_ids": [work_item_id],
        }
        try:
            result = _run_sync_once(
                target_override=target,
                preview_only=False,
                approved=True,
            )
            result["skipped"] = result.get("cancelled", False)
            results.append(result)
        except (NavigationBack, WorkflowCancelled):
            raise
        except Exception as error:
            results.append(
                {
                    "work_item_id": work_item_id,
                    "failed": True,
                    "error": type(error).__name__,
                }
            )
            LOGGER.exception("Bulk synchronization failed for ADO work item %s.", work_item_id)
            print_error(f"Failed ADO work item {work_item_id} ({type(error).__name__}).")

    summary = summarize_bulk_results(work_item_ids, results)
    print("\nBulk synchronization summary")
    print(f"Total work items submitted: {summary['total']}")
    print(f"Successfully created Jira tickets: {summary['created']}")
    print(f"Successfully updated Jira tickets: {summary['updated']}")
    print(f"Unchanged work items: {summary['unchanged']}")
    print(f"Skipped work items: {summary['skipped']}")
    print(f"Failed work items: {summary['failed']}")
    for work_item_id in work_item_ids:
        print(_terminal_ado(prefix, work_item_id))

    run_id = RUNTIME.run_id
    for work_item_id in work_item_ids:
        result = next(
            (item for item in results if item.get("work_item_id") == work_item_id),
            {"failed": True, "error": "No result recorded"},
        )
        decision = "failed" if result.get("failed") else (
            "skipped" if result.get("skipped") else "completed"
        )
        RUNTIME.ledger.record_decision(
            run_id=run_id,
            jira_issue_key=result.get("jira_issue_key") or "CREATION_PENDING",
            source_org=RUNTIME.config.ado_configs[prefix]["organization_url"],
            work_item_id=work_item_id,
            event_type="bulk_item",
            source_id=work_item_id,
            decision=decision,
            details={
                "created": bool(result.get("created")),
                "error": result.get("error"),
                "summary": result.get("summary", {}),
            },
        )
    update_run_state("bulk_completed", **summary)


def _run_queue_review():
    queue_config = RUNTIME.config.queue_monitor
    if not queue_config.get("enabled", False):
        print("The ADO support queue monitor is disabled.")
        print(
            "Enable it under Main Menu > Settings & Configuration "
            "> Enable/Disable Support Queue Discovery."
        )
        print("At least one configured rule is required for discovery.")
        return
    active_rules = [
        rule for rule in queue_config.get("rules", [])
        if isinstance(rule, dict) and rule.get("enabled", True)
    ]
    if not active_rules:
        print("No active support queue rules exist.")
        print(
            "Use Settings & Configuration > Add Support Queue Rule "
            "to build a rule."
        )
        return

    credentials = []
    required_prefixes = set()
    for rule in queue_config.get("rules", []):
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        prefixes = rule.get("organization_prefixes")
        if prefixes is None:
            prefixes = [rule.get("organization_prefix")]
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        required_prefixes.update(
            item for item in (prefixes or []) if item
        )
    if not required_prefixes:
        required_prefixes.update(RUNTIME.config.ado_configs)
    for prefix in required_prefixes:
        configured_prefix = next(
            (
                item
                for item in RUNTIME.config.ado_configs
                if item.casefold() == str(prefix).casefold()
            ),
            None,
        )
        if configured_prefix is None:
            continue
        name = f"AZDO_{prefix.upper()}_PAT"
        if not os.environ.get(name):
            credentials.append(name)
    if credentials:
        raise RuntimeError(
            "Queue discovery requires Azure DevOps credentials: "
            + ", ".join(credentials)
        )

    monitor = QueueMonitor(
        ledger=RUNTIME.ledger,
        checkpoint_path=BASE_DIR / queue_config.get(
            "checkpoint_path",
            "queue_checkpoints.json",
        ),
    )
    result = monitor.discover(
        RUNTIME.config.ado_configs,
        queue_config,
    )
    record_discovery(RUNTIME.ledger, RUNTIME.run_id, result)
    candidates = result["candidates"]

    print("\nADO support queue discovery")
    print(f"Discovered candidates: {len(candidates)}")
    for candidate in candidates:
        print(
            f"- {candidate['organization_prefix']}/{candidate['project']} "
            f"{candidate['work_item_id']} - {candidate['title']}"
        )
        print(
            f"  State: {candidate['state']}; Assigned: "
            f"{candidate['assigned_user'] or 'Unassigned'}"
        )
        print(
            f"  Tags: {', '.join(candidate['tags']) or 'None'}; "
            f"Modified: {candidate['last_modified']}"
        )
        print(
            f"  Classification: {candidate['classification']}; "
            f"reasons: {', '.join(candidate['reason_details']) or 'none'}"
        )
        for key, state in candidate.get("jira_target_states", {}).items():
            print(f"  Jira target {key}: {state}")

    for error in result["errors"]:
        print_error(f"- Discovery error: {error}")
    actionable = [
        item for item in candidates
        if item["classification"] in {"NEW_CANDIDATE", "TRACKED_UPDATE"}
    ]
    if not actionable:
        print("No candidates are eligible for automatic processing.")
        update_run_state("queue_reviewed", discovered_count=len(candidates))
        return

    while True:
        action = get_prompt_input(
            "Queue action - process all (A), select IDs (S), or leave review only (N): "
        ).strip().upper()
        if action not in {"A", "S", "N"}:
            print_error("Choose A, S, or N.")
            continue
        if action == "N":
            update_run_state("queue_reviewed", discovered_count=len(candidates))
            print("Candidates remain review-only; no Jira writes were performed.")
            return
        if action == "S":
            try:
                requested = get_prompt_input(
                    "Enter work-item IDs to process, separated by commas: "
                )
            except NavigationBack:
                continue
            selected_ids = set(parse_bulk_work_item_ids(requested))
            selected = [
                candidate
                for candidate in actionable
                if str(candidate["work_item_id"]) in selected_ids
            ]
        else:
            selected = actionable
        break

    grouped = {}
    for candidate in selected:
        if candidate["classification"] == "TRACKED_UPDATE":
            targets = candidate.get("jira_issue_keys") or [candidate["jira_issue_key"]]
            target = targets[0]
            if len(targets) > 1:
                eligible = [
                    key for key in targets
                    if candidate.get("jira_target_states", {}).get(key) == "TRACKED_UPDATE"
                ]
                print(f"Approved Jira targets needing review: {', '.join(eligible)}")
                choice = get_prompt_input("Select one Jira issue key, or N to skip: ").strip().upper()
                if choice == "N":
                    continue
                if choice not in eligible:
                    print_error("No approved pending Jira target selected; skipping item.")
                    continue
                target = choice
            print(
                f"\nReviewing tracked ADO item {candidate['work_item_id']} "
                f"for Jira issue {target}."
            )
            try:
                _run_sync_once(target_override={
                    "mode": "sync",
                    "jira_issue_key": target,
                    "work_item_ids": [str(candidate["work_item_id"])],
                })
            except Exception:
                try:
                    _record_decision(
                        target, "queue_watermark", "invalidated",
                        source_org=candidate["organization"],
                        work_item_id=candidate["work_item_id"],
                        details={"reason": "synchronization_failed"},
                    )
                except Exception:
                    LOGGER.exception("Could not invalidate failed manual synchronization watermark.")
                raise
            continue
        prefix = candidate["organization_prefix"]
        grouped.setdefault(prefix, []).append(str(candidate["work_item_id"]))
    for prefix, work_item_ids in grouped.items():
        print(f"\nStarting bulk preview for organization prefix {prefix}.")
        _run_bulk_sync(prefix, work_item_ids)
    update_run_state(
        "queue_reviewed",
        discovered_count=len(candidates),
        selected_count=len(selected),
    )


def summarize_bulk_results(work_item_ids, results):
    summary = {
        "total": len(work_item_ids),
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "failed": 0,
    }
    for result in results:
        if result.get("failed"):
            summary["failed"] += 1
        elif result.get("skipped"):
            summary["skipped"] += 1
        else:
            if result.get("created"):
                summary["created"] += 1
            run_summary = result.get("summary", {})
            changed = any(
                run_summary.get(name, 0) > 0
                for name in (
                    "posted_comments",
                    "posted_status_comments",
                    "posted_field_update_comments",
                    "uploaded_attachments",
                    "reconciled_attachments",
                    "linked_attachments",
                )
            )
            if changed:
                summary["updated"] += 1
            else:
                duplicate_or_existing = (
                    run_summary.get("skipped_duplicates", 0) > 0
                    or run_summary.get("skipped_status_updates", 0) > 0
                    or run_summary.get("skipped_field_revisions", 0) > 0
                )
                if duplicate_or_existing:
                    summary["unchanged"] += 1
                else:
                    summary["unchanged"] += 1
    return summary


def _run_sync_once(target_override=None, preview_only=False, approved=False, unattended=False):
    LOGGER.info("Sync session started (version %s).", APP_VERSION)
    if unattended and target_override is None:
        raise RuntimeError("Unattended synchronization requires an explicit target.")
    if unattended and not approved and not (
        preview_only and target_override["mode"] in {"create", "bulk_create"}
    ):
        raise RuntimeError("Unattended synchronization requires prior approval.")
    if not unattended:
        ensure_setup()
        ensure_environment_variables()
    created_issue = False
    reused_issue = False
    target = target_override or get_sync_target()
    creating_issue = target["mode"] in {"create", "bulk_create"}
    if creating_issue:
        jira_prefix = target["prefix"]
        work_item_inputs = [
            normalize_ado_work_item_id(
                target["work_item_id"]
                if "work_item_id" in target
                else target["work_item_ids"][0]
            )
        ]
        update_run_state(
            "running",
            jira_issue_key="CREATION_PENDING",
            work_item_ids=work_item_inputs,
            source_orgs=[
                RUNTIME.config.ado_configs[jira_prefix]["organization_url"]
            ],
        )
    else:
        jira_issue_key = target["jira_issue_key"]
        jira_issue_key_upper = jira_issue_key.upper()
        jira_prefix = next(
            (
                prefix
                for prefix in RUNTIME.config.ado_configs
                if jira_issue_key_upper.startswith(prefix.upper() + "-")
            ),
            None,
        )
        if jira_prefix is None:
            valid_prefixes = ", ".join(
                sorted(prefix.upper() for prefix in RUNTIME.config.ado_configs.keys())
            )
            raise ValueError(
                f"The Jira issue key must begin with one of: {valid_prefixes}."
            )
        work_item_inputs = None
        update_run_state("running", jira_issue_key=jira_issue_key)

    if not unattended:
        ensure_environment_variables()
    required_credentials = ["JIRA_API_TOKEN", f"AZDO_{jira_prefix.upper()}_PAT"]
    missing_credentials = [
        name for name in required_credentials if not os.environ.get(name)
    ]
    if missing_credentials:
        raise RuntimeError(
            "Restart the launcher after setting the required environment variable(s): "
            + ", ".join(missing_credentials)
        )
    jira_api_token = get_required_environment_variable("JIRA_API_TOKEN")
    LOGGER.info("Validated Jira project prefix %s.", jira_prefix)

    prepared_source = {}
    if creating_issue:
        work_item_id = work_item_inputs[0]
        jira_issue_key, reused_issue = _create_or_reuse_jira_issue(
            jira_prefix,
            work_item_id,
            jira_api_token,
            preview_only=preview_only,
            approved=approved,
            unattended=unattended,
            prepared_source=prepared_source,
        )
        if preview_only:
            return {
                "jira_issue_key": None,
                "work_item_id": work_item_id,
                "preview": True,
                "created": False,
                "reused": reused_issue,
            }
        if jira_issue_key is None:
            return {
                "jira_issue_key": None,
                "work_item_id": work_item_id,
                "cancelled": True,
                "created": False,
                "reused": False,
            }
        created_issue = not reused_issue
        update_run_state(
            "running",
            jira_issue_key=jira_issue_key,
            work_item_ids=work_item_inputs,
            source_orgs=[
                RUNTIME.config.ado_configs[jira_prefix]["organization_url"]
            ],
        )

    try:
        jira_summary, jira_attachments, jira_comments = jira_client.get_jira_issue_data(
            jira_issue_key, jira_api_token
        )
    except requests.RequestException as error:
        raise RuntimeError(f"Could not read Jira issue {jira_issue_key} ({type(error).__name__}).") from None

    jira_comment_ids = {
        str(comment["id"]) for comment in jira_comments if comment.get("id")
    }
    if not creating_issue:
        work_item_inputs = target.get("work_item_ids") or extract_ado_work_item_ids(jira_summary)
        work_item_inputs = [normalize_ado_work_item_id(item) for item in work_item_inputs]
    LOGGER.info(
        "Found ADO work item ID(s) in Jira summary '%s': %s",
        jira_summary,
        ", ".join(work_item_inputs),
    )
    config = RUNTIME.config.ado_configs[jira_prefix]
    update_run_state(
        "running",
        jira_issue_key=jira_issue_key,
        work_item_ids=work_item_inputs,
        source_orgs=[config["organization_url"]],
    )
    LOGGER.info("Target Jira issue: %s", jira_issue_key)
    print("\nADO work item matching:")
    if not creating_issue and target.get("work_item_ids"):
        print("Using the work item selected from the verified ledger mapping.")
    else:
        print("The script searched the Jira title/summary for the first standalone number with at least four digits.")
    print(f"Jira title/summary: {jira_summary}")
    print(f"Selected ADO work item ID: {', '.join(work_item_inputs)}")
    work_items = []
    for work_item_input in work_item_inputs:
        if not work_item_input.isdigit():
            raise ValueError(f"'{work_item_input}' must be a numeric work item ID.")
        pat_env_var = f"AZDO_{jira_prefix.upper()}_PAT"
        work_items.append(
            {
                "display_id": work_item_input,
                "work_item_id": int(work_item_input),
                "prefix": jira_prefix,
                "organization_url": config["organization_url"],
                "pat": get_required_environment_variable(pat_env_var),
            }
        )
    preview_first = True
    update_run_state("running", preview_first=preview_first)

    comments = []
    attachments = []
    work_item_statuses = []
    work_item_field_updates = []
    field_skipped_count = 0
    failures = []
    for work_item in work_items:
        work_item_id = work_item["work_item_id"]
        try:
            credentials = BasicAuthentication("", work_item["pat"])
            connection = Connection(
                base_url=work_item["organization_url"],
                creds=credentials,
            )
            work_item_tracking_client = connection.clients.get_work_item_tracking_client()
            ado_work_item = call_with_retry(
                work_item_tracking_client.get_work_item, work_item_id
            )
            ado_comments = ado_client.get_work_item_comments(
                work_item_tracking_client,
                work_item_id,
                work_item["pat"],
                work_item=ado_work_item,
            )
            links = getattr(getattr(ado_work_item, "_links", None), "additional_properties", None)
            if isinstance(links, dict) and links.get("workItemComments", {}).get("href"):
                work_item["comment_fingerprints"] = ado_client.comment_fingerprints(ado_comments)
            for comment in ado_comments:
                raw_text = comment.get("text", "")
                author = get_comment_author(comment)
                raw_plain_text = remove_html_formatting(raw_text)
                source_id = _comment_source_id({
                    "CommentId": comment.get("id", ""),
                    "CommentCreatedDate": comment.get("createdDate", ""),
                    "CommentCreatedBy": author,
                    "PlainText": raw_plain_text,
                })
                comment_attachments = get_comment_attachment_urls(
                    raw_text, work_item["organization_url"]
                )
                if comment_attachments or re.search(r"(?i)<\s*img\b|/attachments/", raw_text):
                    _record_failure(
                        failures,
                        f"ADO work item {work_item_id} has a comment attachment blocked "
                        "for manual review; its contents cannot be safely inspected.",
                        jira_issue_key, "attachment",
                        source_org=work_item["organization_url"], work_item_id=work_item_id,
                    )
                safe_text = redact_content(raw_text)
                comments.append(
                    {
                        "WorkItemId": work_item_id,
                        "ADO": work_item["prefix"],
                        "CommentId": comment.get("id", ""),
                        "CommentCreatedDate": comment.get("createdDate", ""),
                        "CommentCreatedBy": redact_text(author),
                        "CommentText": safe_text,
                        "PlainText": redact_text(remove_html_formatting(safe_text)),
                        "SourceId": source_id,
                        "ContentFingerprint": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
                    }
                )
            ado_attachments = ado_client.get_work_item_attachments(
                work_item["organization_url"],
                work_item_id,
                work_item["pat"],
            )
            description_images, unsupported_images = get_description_image_attachments(
                (getattr(ado_work_item, "fields", {}) or {}).get("System.Description"),
                work_item["organization_url"],
            )
            image_sync_enabled = config.get("sync_description_images", False)
            if not isinstance(image_sync_enabled, bool):
                raise ValueError("sync_description_images must be a boolean.")
            if description_images and not image_sync_enabled:
                LOGGER.warning(
                    "ADO work item %s has %d description image(s); transfer is disabled.",
                    work_item_id, len(description_images),
                )
            if unsupported_images:
                LOGGER.warning(
                    "ADO work item %s has %d unsupported or missing description image reference(s); "
                    "external and embedded data images are not downloaded.",
                    work_item_id, unsupported_images,
                )
            if image_sync_enabled:
                work_item["description_images"] = description_images
                relation_images = {
                    ado_image_attachment_identity(item["url"], work_item["organization_url"]): item
                    for item in ado_attachments
                }
                for image in description_images:
                    identity = ado_image_attachment_identity(image["url"], work_item["organization_url"])
                    if identity in relation_images:
                        relation_images[identity]["description_image"] = True
                    else:
                        image["description_image"] = True
                        ado_attachments.append({**image, "work_item_id": work_item_id})
            if unsupported_images:
                _record_failure(
                    failures,
                    f"ADO work item {work_item_id} has {unsupported_images} unsupported "
                    "or missing description image reference(s); manual review is required.",
                    jira_issue_key, "description_image",
                    source_org=work_item["organization_url"], work_item_id=work_item_id,
                )
            if ado_attachments or description_images:
                _record_failure(
                    failures,
                    f"ADO work item {work_item_id} has attachment(s) blocked for manual "
                    "review; their contents cannot be safely inspected.",
                    jira_issue_key, "attachment",
                    source_org=work_item["organization_url"], work_item_id=work_item_id,
                )
                ado_attachments = []
                work_item.pop("description_images", None)
            for attachment in ado_attachments:
                attachment["ado"] = work_item["prefix"]
                attachment["organization_url"] = work_item["organization_url"]
                attachment["pat"] = work_item["pat"]
            attachments.extend(ado_attachments)
            revision = getattr(ado_work_item, "rev", None)
            if revision is None:
                revision = (getattr(ado_work_item, "fields", {}) or {}).get("System.Rev")
            if created_issue:
                revision = prepared_source["revision"]
            latest_revision = int(revision or 0)
            work_item["observed_revision"] = latest_revision
            work_item["observed_changed_date"] = (
                prepared_source["changed_date"] if created_issue else
                (getattr(ado_work_item, "fields", {}) or {}).get("System.ChangedDate")
            )
            missing_comment_events = RUNTIME.ledger.get_comment_events_with_missing_targets(
                work_item["organization_url"],
                work_item_id,
                jira_issue_key,
                jira_comment_ids,
            )
            missing_field_revisions = set()
            for missing_event in missing_comment_events:
                if missing_event["event_type"] == "fields":
                    try:
                        field_revision = int(missing_event["source_id"])
                    except (TypeError, ValueError):
                        LOGGER.warning(
                            "Cannot recheck missing Jira field-update comment for "
                            "unrecognized ADO revision %s.",
                            missing_event["source_id"],
                        )
                        continue
                    if field_revision <= latest_revision:
                        missing_field_revisions.add(field_revision)
                elif missing_event["event_type"] == "state":
                    status_update = missing_event["details"].get("source")
                    if isinstance(status_update, dict):
                        work_item_statuses.append(
                            {**status_update, "work_item_id": work_item_id}
                        )
                    else:
                        LOGGER.warning(
                            "Cannot restore deleted Jira status comment for ADO item %s; "
                            "the ledger has no source snapshot.",
                            work_item_id,
                        )
            revisions_to_check = RUNTIME.ledger.get_field_revisions_to_check(
                work_item["organization_url"],
                work_item_id,
                jira_issue_key,
                revision,
            )
            revisions_to_check = sorted(
                set(revisions_to_check) | missing_field_revisions
            )
            for field_revision in revisions_to_check:
                source_id = str(field_revision)
                event = _get_ledger_event(
                    work_item["organization_url"],
                    work_item_id,
                    "fields",
                    source_id,
                    jira_issue_key,
                )
                if event and event["status"] in {
                    "posted",
                    "reconciled",
                    "existing",
                    "no_changes",
                } and (
                    event["status"] == "no_changes"
                    or _ledger_comment_is_present(event, jira_comment_ids)
                ):
                    field_skipped_count += 1
                    _record_decision(
                        jira_issue_key,
                        "fields",
                        "skipped_ledger",
                        source_org=work_item["organization_url"],
                        work_item_id=work_item_id,
                        source_id=source_id,
                        target_id=event.get("target_id"),
                        details={"revision": field_revision, "status": event["status"]},
                    )
                    continue
                try:
                    if created_issue:
                        field_update = prepared_source["field_updates"][field_revision]
                    else:
                        field_update = ado_client.get_work_item_field_update(
                            work_item["organization_url"],
                            work_item_id,
                            field_revision,
                            work_item["pat"],
                        )
                except Exception as error:
                    if not preview_only:
                        _complete_ledger_event(
                            work_item["organization_url"],
                            work_item_id,
                            "fields",
                            source_id,
                            jira_issue_key,
                            "failed",
                            details={"error": type(error).__name__, "revision": field_revision},
                            source_data={"revision": field_revision},
                        )
                    _record_decision(
                        jira_issue_key,
                        "fields",
                        "failed",
                        source_org=work_item["organization_url"],
                        work_item_id=work_item_id,
                        source_id=source_id,
                        details={"error": type(error).__name__, "revision": field_revision},
                    )
                    raise
                if field_update:
                    field_update = redact_value(field_update)
                    if not created_issue:
                        _preserve_revision_timestamp(
                            field_update, work_item["organization_url"], jira_issue_key,
                        )
                    if field_update["fields"]:
                        work_item_field_updates.append(field_update)
                    else:
                        if not preview_only:
                            _complete_ledger_event(
                                work_item["organization_url"],
                                work_item_id,
                                "fields",
                                source_id,
                                jira_issue_key,
                                "no_changes",
                                details={"revision": field_revision},
                                source_data={"revision": field_revision},
                            )
                        _record_decision(
                            jira_issue_key,
                            "fields",
                            "no_changes",
                            source_org=work_item["organization_url"],
                            work_item_id=work_item_id,
                            source_id=source_id,
                            details={"revision": field_revision},
                        )
                    if field_update.get("state_change"):
                        work_item_statuses.append(
                            {
                                "work_item_id": work_item_id,
                                "state": field_update["state_change"]["new_value"],
                                "old_state": field_update["state_change"]["old_value"],
                                "changed_by": field_update["changed_by"],
                                "changed_date": field_update["changed_date"],
                                "revision": field_update["revision"],
                            }
                        )
                else:
                    if not preview_only:
                        _complete_ledger_event(
                            work_item["organization_url"],
                            work_item_id,
                            "fields",
                            source_id,
                            jira_issue_key,
                            "no_changes",
                            details={"revision": field_revision},
                            source_data={"revision": field_revision},
                        )
                    _record_decision(
                        jira_issue_key,
                        "fields",
                        "no_changes",
                        source_org=work_item["organization_url"],
                        work_item_id=work_item_id,
                        source_id=source_id,
                        details={"revision": field_revision},
                    )
        except requests.RequestException as error:
            _record_failure(
                failures,
                _format_ado_retrieval_error(work_item, error),
                jira_issue_key,
                "work_item_retrieval",
                source_org=work_item["organization_url"],
                work_item_id=work_item_id,
            )
        except Exception as error:
            LOGGER.exception("Unexpected error retrieving work item %s.", work_item_id)
            _record_failure(
                failures,
                _format_ado_retrieval_error(work_item, error),
                jira_issue_key,
                "work_item_retrieval",
                source_org=work_item["organization_url"],
                work_item_id=work_item_id,
            )

    comments.sort(key=comment_timestamp_sort_key)
    write_comments_csv(comments)
    LOGGER.info(
        "Retrieved %d comment(s) and %d attachment(s); CSV export written.",
        len(comments),
        len(attachments),
    )

    existing_comment_text = {
        get_jira_comment_text(comment.get("body", {}))
        for comment in jira_comments
    }
    unique_attachments = {attachment["url"]: attachment for attachment in attachments}
    description_images_by_identity = {
        (
            attachment["organization_url"],
            str(attachment["work_item_id"]),
            ado_image_attachment_identity(attachment["url"], attachment["organization_url"]),
        ): attachment["url"]
        for attachment in unique_attachments.values()
        if attachment.get("description_image")
    }
    attachment_url_aliases = {}
    organization_urls_by_prefix = {
        work_item["prefix"]: work_item["organization_url"]
        for work_item in work_items
    }
    grouping_config = dict(RUNTIME.config.update_grouping or {})
    grouping_enabled = bool(grouping_config.get("enabled", False))
    grouping_config["runtime_manual"] = (
        target.get("mode") in {"create", "sync"}
        and grouping_config.get("manual_mode", "immediate") == "immediate"
    )
    all_comments = comments
    original_comment_count = len(all_comments)
    original_status_count = len(work_item_statuses)
    original_field_count = len(work_item_field_updates)
    comments, work_item_statuses, work_item_field_updates, recovered_groups, reconciled_events = (
        _reconcile_group_inputs(
            comments, work_item_statuses, work_item_field_updates,
            list(unique_attachments.values()), work_items, config["organization_url"],
            jira_prefix, jira_issue_key, jira_comments, grouping_config,
        )
    )
    field_skipped_count += original_field_count - len(work_item_field_updates)
    update_groups = []
    if grouping_enabled:
        update_groups = group_updates(
            comments,
            work_item_statuses,
            work_item_field_updates,
            list(unique_attachments.values()),
            source_org=config["organization_url"],
            project=jira_prefix,
            config=grouping_config,
        )
    comment_attachment_count = 0
    for comment in all_comments:
        comment_attachments = get_comment_attachment_urls(
            comment["CommentText"], organization_urls_by_prefix[comment["ADO"]]
        )
        comment_attachment_count += len(comment_attachments)
        for comment_attachment in comment_attachments:
            url = comment_attachment["url"]
            organization_url = organization_urls_by_prefix[comment["ADO"]]
            image_identity = ado_image_attachment_identity(url, organization_url)
            existing_url = description_images_by_identity.get(
                (organization_url, str(comment["WorkItemId"]), image_identity)
            ) if image_identity else None
            if existing_url:
                attachment_url_aliases[url] = existing_url
                continue
            unique_attachments.setdefault(
                url,
                {
                    "url": url,
                    "name": comment_attachment["name"] or "screenshot.png",
                    "work_item_id": comment["WorkItemId"],
                    "ado": comment["ADO"],
                    "organization_url": organization_urls_by_prefix[comment["ADO"]],
                    "pat": next(
                        work_item["pat"]
                        for work_item in work_items
                        if work_item["prefix"] == comment["ADO"]
                    ),
                },
            )
    LOGGER.info(
        "Found %d attachment URL(s) embedded in ADO comments.",
        comment_attachment_count,
    )

    LOGGER.info(
        "Found %d ADO comments.",
        len(comments),
        extra={"show_console": preview_first},
    )
    LOGGER.info(
        "Found %d unique ADO attachments.",
        len(unique_attachments),
        extra={"show_console": preview_first},
    )
    LOGGER.info(
        "Found status information for %d work item(s).",
        len(work_item_statuses),
        extra={"show_console": preview_first},
    )
    LOGGER.info(
        "Found non-status field updates for %d work item(s).",
        len(work_item_field_updates),
        extra={"show_console": preview_first},
    )
    LOGGER.info(
        "Target Jira issue: %s",
        jira_issue_key,
        extra={"show_console": preview_first},
    )
    if failures:
        LOGGER.warning(
            "Encountered %d retrieval failure(s).",
            len(failures),
            extra={"show_console": preview_first},
        )
    attachment_sizes = {}
    oversized_attachments = []
    unknown_size_attachments = []
    attachments_to_process = []
    for attachment in unique_attachments.values():
        source_org = attachment["organization_url"]
        source_id = attachment["url"]
        event = _get_ledger_event(
            source_org,
            attachment["work_item_id"],
            "attachment",
            source_id,
            jira_issue_key,
        )
        if event and event["status"] in {"uploaded", "uploaded_existing", "linked"}:
            continue
        if attachment.get("description_image") and event and event["status"] == "upload_pending":
            _record_failure(
                failures,
                f"Description image {attachment['name']} has an uncertain prior upload; "
                "review Jira attachments and the ledger before retrying.",
                jira_issue_key, "description_image",
                source_org=source_org, work_item_id=attachment["work_item_id"],
                source_id=source_id,
            )
            continue
        attachments_to_process.append(attachment)
        try:
            size = jira_client.get_attachment_size(attachment, attachment["pat"])
        except Exception as error:
            size = None
            LOGGER.warning(
                "Attachment size could not be checked for %s: %s",
                attachment.get("name", source_id),
                error,
            )
        attachment_sizes[source_id] = size
        if size is None:
            unknown_size_attachments.append(attachment)
        elif size > RUNTIME.config.max_attachment_bytes:
            oversized_attachments.append(attachment)

    comments_to_post = 0
    comments_already_synced = original_comment_count - len(comments)
    comments_preview = []
    for comment in comments:
        source_org = organization_urls_by_prefix[comment["ADO"]]
        source_id = _comment_source_id(comment)
        marker = _event_marker(
            "comment", source_org, comment["WorkItemId"], source_id
        )
        legacy_header = (
            f"Comment Created by: {comment['CommentCreatedBy']}\n"
            f"Date Created: {format_ado_timestamp(comment['CommentCreatedDate'])}"
        )
        existing = _find_jira_comment(
            jira_comments,
            marker=marker,
            legacy_text=legacy_header + comment["PlainText"],
        )
        if existing:
            comments_already_synced += 1
        else:
            comments_to_post += 1
            comments_preview.append(comment)

    work_item_by_id = {item["work_item_id"]: item for item in work_items}
    states_to_post = 0
    states_preview = []
    for item in work_item_statuses:
        work_item = work_item_by_id[item["work_item_id"]]
        source_id = f"{item['state']}:{item['changed_date']}"
        event = _get_ledger_event(
            work_item["organization_url"],
            item["work_item_id"],
            "state",
            source_id,
            jira_issue_key,
        )
        marker = _event_marker(
            "state", work_item["organization_url"], item["work_item_id"], source_id
        )
        if not (
            _ledger_comment_is_present(event, jira_comment_ids)
            or any(
                _comment_text_has_marker(text, marker)
                for text in existing_comment_text
            )
        ):
            states_to_post += 1
            states_preview.append(item)

    fields_to_post = 0
    fields_preview = []
    for item in work_item_field_updates:
        work_item = work_item_by_id[item["work_item_id"]]
        source_id = str(item["revision"])
        event = _get_ledger_event(
            work_item["organization_url"],
            item["work_item_id"],
            "fields",
            source_id,
            jira_issue_key,
        )
        marker = _event_marker(
            "fields", work_item["organization_url"], item["work_item_id"], source_id
        )
        if not (
            _ledger_comment_is_present(event, jira_comment_ids)
            or any(
                _comment_text_has_marker(text, marker)
                for text in existing_comment_text
            )
        ):
            fields_to_post += 1
            fields_preview.append(item)

    preflight = {
        "jira_issue_key": jira_issue_key,
        "source_orgs": sorted(set(organization_urls_by_prefix.values())),
        "work_item_ids": work_item_inputs,
        "comments_to_post": comments_to_post,
        "comments_already_synced": comments_already_synced,
        "states_to_post": states_to_post,
        "field_revisions_to_post": fields_to_post,
        "attachments_to_process": len(attachments_to_process),
        "oversized_attachment_urls": [item["url"] for item in oversized_attachments],
        "unknown_size_attachment_urls": [item["url"] for item in unknown_size_attachments],
    }
    _record_decision(
        jira_issue_key, "preflight", "awaiting_confirmation", details=preflight
    )
    print("\nSync preflight")
    print(f"Run ID: {RUNTIME.run_id}")
    print(f"Jira issue: {_terminal_jira(jira_issue_key, unattended)}")
    print(f"Source organizations: {', '.join(preflight['source_orgs'])}")
    print("ADO work items: " + ", ".join(
        _terminal_ado(jira_prefix, item, unattended, str(item)) for item in work_item_inputs
    ))
    print(
        f"Comments: {comments_to_post} to post, "
        f"{comments_already_synced} already synced/present"
    )
    print(f"State updates to post: {states_to_post}")
    print(f"Field revisions to post: {fields_to_post}")
    print(f"Attachments to process: {len(attachments_to_process)}")
    for comment in comments_preview:
        print(
            f"\nComment from ADO {comment['ADO']} item {comment['WorkItemId']} "
            f"({comment['CommentCreatedBy']}, {comment['CommentCreatedDate']}):"
        )
        print(comment["PlainText"] or "(empty comment)")
        if len(comment["PlainText"]) > PREFLIGHT_TEXT_WARNING_CHARS:
            print(
                f"WARNING: this comment is {len(comment['PlainText'])} characters. "
                "It will not be truncated; Jira may reject the full value."
            )
    for status in states_preview:
        print(
            f"\nStatus for ADO item {status['work_item_id']}: {status['state']} "
            f"(changed by {status['changed_by']} at {status['changed_date']})"
        )
    for update in fields_preview:
        print(
            f"\nField revision {update['revision']} for ADO item "
            f"{update['work_item_id']} (changed by {update['changed_by']}):"
        )
        for field_name, change in update["fields"].items():
            old_value = format_ado_field_value(change["old_value"])
            new_value = format_ado_field_value(change["new_value"])
            print(f"- {field_name}: {old_value} -> {new_value}")
            if max(len(old_value), len(new_value)) > PREFLIGHT_TEXT_WARNING_CHARS:
                print(
                    f"WARNING: field {field_name} contains a value longer than "
                    f"{PREFLIGHT_TEXT_WARNING_CHARS} characters. It will not be "
                    "truncated; Jira may reject the full value."
                )
    if grouping_enabled:
        print("\nGrouped Jira comment preview")
        comment_groups = _jira_comment_update_groups(update_groups)
        print(f"Proposed grouped comments: {len(comment_groups)}")
        for group in comment_groups:
            print("\n" + render_group(group, format_timestamp=format_ado_timestamp))
    if oversized_attachments:
        limit_mb = RUNTIME.config.max_attachment_bytes // (1024 * 1024)
        print(
            f"WARNING: {len(oversized_attachments)} attachment(s) exceed {limit_mb} MB "
            "and will be linked instead of uploaded."
        )
    if unknown_size_attachments:
        print(
            f"WARNING: Could not verify the size of {len(unknown_size_attachments)} "
            "attachment(s); the upload limit will be enforced during transfer."
        )
    uploaded_attachment_count = 0
    for attachment in attachments_to_process:
        size = attachment_sizes.get(attachment["url"])
        size_text = "unknown" if size is None else f"{size / (1024 * 1024):.1f} MB"
        outcome = "will be linked" if attachment in oversized_attachments else "will be uploaded"
        print(
            f"- {attachment.get('name', 'attachment')}: {size_text}; {outcome}; "
            f"source {attachment['url']}"
        )

    if preview_only:
        _print_description_image_recovery_links(
            work_items, unique_attachments.values(), jira_attachments, jira_issue_key,
        )
        print("Preview only: no Jira updates were written.")
        return {
            "jira_issue_key": jira_issue_key,
            "work_item_id": work_item_inputs[0] if work_item_inputs else None,
            "preview": True,
            "created": False,
        }

    if not approved and not _confirm_sync(jira_issue_key):
        update_run_state("cancelled", reason="User declined Jira posting.")
        _record_decision(jira_issue_key, "preflight", "cancelled", details=preflight)
        if creating_issue:
            print(
                f"Jira issue {jira_issue_key} was created and remains available. "
                f"Enter {jira_issue_key} at the prompt to sync it later."
            )
        LOGGER.info("Sync cancelled before Jira posting.")
        return

    for group, existing in recovered_groups:
        RUNTIME.ledger.complete_grouped_comment(
            group["source_org"], group["project"], group["work_item_id"], jira_issue_key,
            group["marker"], group["category"], group["window"], "reconciled",
            target_id=existing["id"], details={"source_events": group["events"]},
            run_id=RUNTIME.run_id,
        )
        for event in group["events"]:
            RUNTIME.ledger.map_group_event(
                group["source_org"], group["project"], group["work_item_id"], jira_issue_key,
                event["event_type"], event["source_id"], group["marker"], "reconciled",
                target_id=existing["id"],
                details={"timestamp": event["timestamp"], "category": group["category"]},
                run_id=RUNTIME.run_id,
            )

    for org, item_id, event_type, source_id, status, target_id, source_data in reconciled_events:
        _complete_ledger_event(
            org, item_id, event_type, source_id, jira_issue_key, status,
            target_id=target_id, details={"reason": "existing_jira_comment"},
            source_data=source_data,
        )

    uploaded_by_url = {}
    known_attachment_ids = {
        attachment.get("id")
        for attachment in jira_attachments
        if attachment.get("id")
    }
    fallback_links = {}
    for attachment in unique_attachments.values():
        source_org = attachment["organization_url"]
        event = _get_ledger_event(
            source_org,
            attachment["work_item_id"],
            "attachment",
            attachment["url"],
            jira_issue_key,
        )
        if event and event["status"] in {"uploaded", "uploaded_existing"}:
            details = event["details"]
            if details.get("filename") and details.get("content_url"):
                uploaded_by_url[attachment["url"]] = {
                    "filename": details["filename"],
                    "url": details["content_url"],
                }
                _complete_ledger_event(
                    source_org,
                    attachment["work_item_id"],
                    "attachment",
                    attachment["url"],
                    jira_issue_key,
                    event["status"],
                    target_id=event.get("target_id"),
                    details=details,
                    source_data=_attachment_source_record(attachment),
                )
                _record_decision(
                    jira_issue_key,
                    "attachment",
                    event["status"],
                    source_org=source_org,
                    work_item_id=attachment["work_item_id"],
                    source_id=attachment["url"],
                    target_id=event.get("target_id"),
                    details={
                        "filename": details["filename"],
                        "content_url": details["content_url"],
                        "source_url": attachment["url"],
                    },
                )
        elif event and event["status"] == "linked":
            details = event["details"]
            fallback_links[attachment["url"]] = {
                "filename": details.get("filename", attachment.get("name", "attachment")),
                "url": attachment["url"],
            }
            _complete_ledger_event(
                source_org,
                attachment["work_item_id"],
                "attachment",
                attachment["url"],
                jira_issue_key,
                "linked",
                target_id=event.get("target_id"),
                details=details,
                source_data=_attachment_source_record(attachment),
            )
            _record_decision(
                jira_issue_key,
                "attachment",
                "linked",
                source_org=source_org,
                work_item_id=attachment["work_item_id"],
                source_id=attachment["url"],
                target_id=event.get("target_id"),
                details={"filename": fallback_links[attachment["url"]]["filename"]},
            )

    reconciled_attachment_count = 0
    for attachment in attachments_to_process:
        try:
            upload_options = {}
            if attachment.get("description_image"):
                def claim_image_upload(filename):
                    if not RUNTIME.ledger.claim_description_image_upload(
                        attachment["organization_url"], attachment["work_item_id"],
                        attachment["url"], jira_issue_key, filename, RUNTIME.run_id,
                    ):
                        raise RuntimeError(
                            "Description image already uploaded or upload outcome is uncertain; "
                            "manual review is required."
                        )
                upload_options["before_description_image_upload"] = claim_image_upload
            uploaded_attachment, message, fallback_link = jira_client.upload_jira_attachment(
                jira_issue_key,
                attachment,
                attachment["pat"],
                jira_api_token,
                known_attachment_ids,
                **upload_options,
            )
            LOGGER.info(message)
            if fallback_link:
                fallback_links[fallback_link["url"]] = fallback_link
                _complete_ledger_event(
                    attachment["organization_url"],
                    attachment["work_item_id"],
                    "attachment",
                    attachment["url"],
                    jira_issue_key,
                    "fallback_pending",
                    details=fallback_link,
                    source_data=_attachment_source_record(attachment),
                )
                _record_decision(
                    jira_issue_key,
                    "attachment",
                    "fallback_pending",
                    source_org=attachment["organization_url"],
                    work_item_id=attachment["work_item_id"],
                    source_id=attachment["url"],
                    details=fallback_link,
                )
            if uploaded_attachment:
                jira_attachments.append(uploaded_attachment)
                was_reconciled = uploaded_attachment.get("_reconciled", False)
                if was_reconciled:
                    reconciled_attachment_count += 1
                else:
                    uploaded_attachment_count += 1
                uploaded_by_url[attachment["url"]] = {
                    "filename": uploaded_attachment["filename"],
                    "url": uploaded_attachment["content"],
                }
                _complete_ledger_event(
                    attachment["organization_url"],
                    attachment["work_item_id"],
                    "attachment",
                    attachment["url"],
                    jira_issue_key,
                    "uploaded_existing" if was_reconciled else "uploaded",
                    target_id=uploaded_attachment.get("id"),
                    details={
                        "filename": uploaded_attachment["filename"],
                        "content_url": uploaded_attachment["content"],
                    },
                    source_data=_attachment_source_record(attachment),
                )
                _record_decision(
                    jira_issue_key,
                    "attachment",
                    "uploaded_existing" if was_reconciled else "uploaded",
                    source_org=attachment["organization_url"],
                    work_item_id=attachment["work_item_id"],
                    source_id=attachment["url"],
                    target_id=uploaded_attachment.get("id"),
                    details={
                        "filename": uploaded_attachment["filename"],
                        "content_url": uploaded_attachment["content"],
                        "source_url": attachment["url"],
                    },
                )
        except Exception as error:
            LOGGER.error("Attachment upload failed for %s: %s", attachment["name"], error)
            if not attachment.get("description_image"):
                _complete_ledger_event(
                    attachment["organization_url"],
                    attachment["work_item_id"],
                    "attachment",
                    attachment["url"],
                    jira_issue_key,
                    "failed",
                    details={"error": type(error).__name__},
                    source_data=_attachment_source_record(attachment),
                )
            _record_failure(
                failures,
                f"Attachment transfer failed ({type(error).__name__}).",
                jira_issue_key,
                "attachment",
                source_org=attachment["organization_url"],
                work_item_id=attachment["work_item_id"],
                source_id=attachment["url"],
            )

    _print_description_image_recovery_links(
        work_items, unique_attachments.values(), jira_attachments, jira_issue_key,
    )
    grouped_posted_count = 0
    new_comments_posted_count = 0
    comments_reconciled_count = 0
    grouped_skipped_count = 0
    if grouping_enabled:
        for group in _jira_comment_update_groups(update_groups):
            marker = group["marker"]
            mapping_status = "pending"
            mapping_target = None
            submission_started = False
            event = RUNTIME.ledger.get_grouped_comment(
                group["source_org"],
                group["project"],
                group["work_item_id"],
                jira_issue_key,
                marker,
            )
            if event and event["status"] in {"posted", "reconciled", "existing"}:
                target_id = event.get("target_id")
                if target_id:
                    try:
                        _, _, existing_comments = jira_client.get_jira_issue_data(
                            jira_issue_key,
                            jira_api_token,
                        )
                        existing = _find_jira_comment(
                            existing_comments,
                            marker=marker,
                        )
                        if existing:
                            target_id = existing.get("id") or target_id
                        else:
                            event = None
                    except requests.RequestException:
                        event = None
            else:
                event = None

            if event:
                grouped_skipped_count += 1
                mapping_status = "existing"
                mapping_target = event.get("target_id")
                RUNTIME.ledger.complete_grouped_comment(
                    group["source_org"],
                    group["project"],
                    group["work_item_id"],
                    jira_issue_key,
                    marker,
                    group["category"],
                    group["window"],
                    "existing",
                    target_id=event.get("target_id"),
                    details={"source_events": group["events"]},
                    run_id=RUNTIME.run_id,
                )
            else:
                attachment_links = []
                for payload in group["payloads"]:
                    if "CommentText" not in payload:
                        continue
                    comment_attachments = get_comment_attachment_urls(
                        payload["CommentText"],
                        organization_urls_by_prefix[payload["ADO"]],
                    )
                    attachment_links.extend(
                        uploaded_by_url[attachment_url_aliases.get(item["url"], item["url"])]
                        for item in comment_attachments
                        if attachment_url_aliases.get(item["url"], item["url"]) in uploaded_by_url
                    )
                    attachment_links.extend(
                        fallback_links[attachment_url_aliases.get(item["url"], item["url"])]
                        for item in comment_attachments
                        if attachment_url_aliases.get(item["url"], item["url"]) in fallback_links
                    )

                body = render_group_adf(group, format_timestamp=format_ado_timestamp)
                # Include the legacy marker so Jira-side reconciliation also
                # recognizes comments posted before the SyncForge rebrand.
                legacy_group_marker = (
                    marker.replace("SYNCFORGE_GROUP", "ADO_TO_JIRA_GROUP")
                    if "SYNCFORGE_GROUP" in marker
                    else None
                )
                try:
                    _, _, latest_comments = jira_client.get_jira_issue_data(
                        jira_issue_key, jira_api_token,
                    )
                    target_comment = _find_jira_comment(latest_comments, marker=marker)
                    already_present = bool(target_comment)
                    if already_present:
                        outcome = "reconciled"
                    else:
                        RUNTIME.ledger.complete_grouped_comment(
                            group["source_org"], group["project"], group["work_item_id"],
                            jira_issue_key, marker, group["category"], group["window"],
                            "uncertain", details={"source_events": group["events"]},
                            run_id=RUNTIME.run_id,
                        )
                        mapping_status = "uncertain"
                        submission_started = True
                        target_comment, outcome = _post_or_reconcile_comment(
                            jira_issue_key,
                            "Azure DevOps grouped update",
                            body,
                            attachment_links,
                            jira_api_token,
                            marker,
                            legacy_text=legacy_group_marker,
                            source_url=f"{group['source_org'].rstrip('/')}/_workitems/edit/{group['work_item_id']}",
                            display_title="Grouped Azure DevOps update",
                        )
                    target_id = target_comment.get("id") if target_comment else None
                    if not target_id:
                        raise RuntimeError(
                            "Jira returned no grouped comment ID; the write may have completed "
                            "and requires reconciliation."
                        )
                    mapping_status = "reconciled" if outcome == "reconciled" else "posted"
                    mapping_target = target_id
                    RUNTIME.ledger.complete_grouped_comment(
                        group["source_org"],
                        group["project"],
                        group["work_item_id"],
                        jira_issue_key,
                        marker,
                        group["category"],
                        group["window"],
                        "reconciled" if outcome == "reconciled" else "posted",
                        target_id=target_id,
                        details={"source_events": group["events"]},
                        run_id=RUNTIME.run_id,
                    )
                    if already_present:
                        grouped_skipped_count += 1
                    else:
                        grouped_posted_count += 1
                        if outcome == "reconciled":
                            comments_reconciled_count += 1
                        else:
                            new_comments_posted_count += 1
                    LOGGER.info(
                        "%s grouped %s update for ADO work item %s.",
                        outcome.capitalize(),
                        group["category"],
                        group["work_item_id"],
                    )
                except Exception as error:
                    mapping_status = (
                        "uncertain" if submission_started and not isinstance(error, requests.ConnectTimeout)
                        else "failed"
                    )
                    RUNTIME.ledger.complete_grouped_comment(
                        group["source_org"],
                        group["project"],
                        group["work_item_id"],
                        jira_issue_key,
                        marker,
                        group["category"],
                        group["window"],
                        mapping_status,
                        details={
                            "source_events": group["events"],
                            "error": type(error).__name__,
                        },
                        run_id=RUNTIME.run_id,
                    )
                    _record_failure(
                        failures,
                        f"Grouped update for ADO work item "
                        f"{group['work_item_id']}: "
                        + ("comment outcome uncertain; manual review required."
                           if mapping_status == "uncertain" else type(error).__name__),
                        jira_issue_key,
                        "grouped_update",
                        source_org=group["source_org"],
                        work_item_id=group["work_item_id"],
                        source_id=marker,
                    )

            for event_source in group["events"]:
                RUNTIME.ledger.map_group_event(
                    group["source_org"],
                    group["project"],
                    group["work_item_id"],
                    jira_issue_key,
                    event_source["event_type"],
                    event_source["source_id"],
                    marker,
                    mapping_status,
                    target_id=mapping_target,
                    details={
                        "timestamp": event_source["timestamp"],
                        "category": group["category"],
                    },
                    run_id=RUNTIME.run_id,
                )

    posted_count = 0
    skipped_count = original_comment_count - len(comments)
    for comment in comments:
        if grouping_enabled:
            continue
        source_org = organization_urls_by_prefix[comment["ADO"]]
        source_id = _comment_source_id(comment)
        marker = _event_marker(
            "comment", source_org, comment["WorkItemId"], source_id
        )
        legacy_header = (
            f"Comment Created by: {comment['CommentCreatedBy']}\n"
            f"Date Created: {format_ado_timestamp(comment['CommentCreatedDate'])}"
        )
        comment_header = (
            "Azure DevOps comment\n"
            f"Created by: {comment['CommentCreatedBy']}\n"
            f"Created: {format_ado_timestamp(comment['CommentCreatedDate'])}"
        )
        event = _get_ledger_event(
            source_org,
            comment["WorkItemId"],
            "comment",
            source_id,
            jira_issue_key,
        )
        comment_attachments = get_comment_attachment_urls(
            comment["CommentText"], organization_urls_by_prefix[comment["ADO"]]
        )
        attachment_links = [
            uploaded_by_url[attachment_url_aliases.get(item["url"], item["url"])]
            for item in comment_attachments
            if attachment_url_aliases.get(item["url"], item["url"]) in uploaded_by_url
        ]
        attachment_links.extend(
            fallback_links[attachment_url_aliases.get(item["url"], item["url"])]
            for item in comment_attachments
            if attachment_url_aliases.get(item["url"], item["url"]) in fallback_links
        )
        legacy_text = [
            jira_comment_matching_text(comment_header, comment["PlainText"]),
            legacy_header + comment["PlainText"],
        ]
        existing_jira_comment = _find_jira_comment(
            jira_comments, marker=marker, legacy_text=legacy_text
        )
        reimported_deleted_comment = _was_synced_comment_deleted(
            event, existing_jira_comment
        )
        if existing_jira_comment:
            skipped_count += 1
            _complete_ledger_event(
                source_org,
                comment["WorkItemId"],
                "comment",
                source_id,
                jira_issue_key,
                "existing",
                target_id=existing_jira_comment.get("id"),
                details={"comment_id": comment["CommentId"]},
                source_data=comment,
            )
            _record_decision(
                jira_issue_key,
                "comment",
                "skipped_existing",
                source_org=source_org,
                work_item_id=comment["WorkItemId"],
                source_id=source_id,
                target_id=existing_jira_comment.get("id"),
                details={"comment_id": comment["CommentId"]},
            )
            if attachment_links:
                try:
                    if jira_client.add_jira_comment_attachments(
                        jira_issue_key,
                        existing_jira_comment,
                        attachment_links,
                        jira_api_token,
                    ):
                        LOGGER.info(
                            "Added missing attachment link(s) to existing Jira comment %s.",
                            existing_jira_comment["id"],
                        )
                except Exception as error:
                    LOGGER.error(
                        "Could not update attachments on Jira comment %s: %s",
                        existing_jira_comment.get("id", "unknown ID"),
                        error,
                    )
                    _record_failure(
                        failures,
                        f"Comment attachments failed ({type(error).__name__}).",
                        jira_issue_key,
                        "comment_attachments",
                        source_org=source_org,
                        work_item_id=comment["WorkItemId"],
                        source_id=source_id,
                    )
            continue

        try:
            _complete_ledger_event(
                source_org, comment["WorkItemId"], "comment", source_id,
                jira_issue_key, "uncertain", source_data=comment,
            )
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                comment_header,
                {"content": ado_html_to_jira_adf_content(comment["CommentText"] or comment["PlainText"])},
                attachment_links,
                jira_api_token,
                marker,
                legacy_text,
                source_url=_ado_work_item_url(comment["ADO"], comment["WorkItemId"]),
                display_title="ADO Comments",
            )
            target_id = target_comment.get("id") if target_comment else None
            _complete_ledger_event(
                source_org,
                comment["WorkItemId"],
                "comment",
                source_id,
                jira_issue_key,
                "reconciled" if outcome == "reconciled" else "posted",
                target_id=target_id,
                details={
                    "comment_id": comment["CommentId"],
                    "reimported_deleted_comment": reimported_deleted_comment,
                },
                source_data=comment,
            )
            _record_decision(
                jira_issue_key,
                "comment",
                outcome,
                source_org=source_org,
                work_item_id=comment["WorkItemId"],
                source_id=source_id,
                target_id=target_id,
                details={
                    "comment_id": comment["CommentId"],
                    "reimported_deleted_comment": reimported_deleted_comment,
                },
            )
            posted_count += 1
            if outcome == "reconciled":
                comments_reconciled_count += 1
            else:
                new_comments_posted_count += 1
            if reimported_deleted_comment:
                LOGGER.info("Re-imported a deleted Jira comment from ADO.")
            else:
                LOGGER.info("%s one Jira comment.", outcome.capitalize())
        except Exception as error:
            _complete_ledger_event(
                source_org,
                comment["WorkItemId"],
                "comment",
                source_id,
                jira_issue_key,
                "failed" if isinstance(error, requests.ConnectTimeout) else "uncertain",
                details={"error": type(error).__name__},
                source_data=comment,
            )
            _record_failure(
                failures,
                "Jira comment post failed; manual review required."
                if not isinstance(error, requests.ConnectTimeout)
                else f"Jira comment post failed ({type(error).__name__}).",
                jira_issue_key,
                "comment",
                source_org=source_org,
                work_item_id=comment["WorkItemId"],
                source_id=source_id,
            )

    status_posted_count = 0
    status_skipped_count = original_status_count - len(work_item_statuses)
    seen_status_markers = set()
    for work_item_status in _latest_state_updates(work_item_statuses):
        if grouping_enabled:
            continue
        source_org = work_item_by_id[work_item_status["work_item_id"]]["organization_url"]
        changed_date = work_item_status["changed_date"]
        source_id = f"{work_item_status['state']}:{changed_date}"
        legacy_marker = (
            f"[SYNCFORGE_STATE:{work_item_status['work_item_id']}:"
            f"{work_item_status['state']}:{changed_date}]"
        )
        marker = _event_marker(
            "state", source_org, work_item_status["work_item_id"], source_id
        )
        status_identity = _work_item_event_identity(
            source_org, work_item_status["work_item_id"], source_id
        )
        event = _get_ledger_event(
            source_org,
            work_item_status["work_item_id"],
            "state",
            source_id,
            jira_issue_key,
        )
        status_header = (
            "Azure DevOps status update\n"
            f"Work item: {work_item_status['work_item_id']}\n"
            f"Revision: {work_item_status['revision']}\n"
            f"Changed by: {work_item_status['changed_by']}\n"
            f"Changed: {format_ado_timestamp(work_item_status['changed_date'])}"
        )
        status_body = _format_status_update_body(work_item_status)
        legacy_status_header = (
            "Azure DevOps status update\n"
            f"Work item: {work_item_status['work_item_id']}\n"
            f"Revision: {work_item_status['revision']}"
        )
        legacy_status_body = (
            f"{status_body}\n"
            f"Changed by: {work_item_status['changed_by']}\n"
            f"Changed: {format_ado_timestamp(work_item_status['changed_date'])}"
        )
        legacy_text = [
            jira_comment_matching_text(legacy_status_header, legacy_status_body),
            legacy_marker,
        ]
        existing_status = _find_jira_comment(
            jira_comments, marker=marker, legacy_text=legacy_text
        )
        if (
            status_identity in seen_status_markers
            or _ledger_comment_is_present(event, jira_comment_ids)
            or existing_status
        ):
            status_skipped_count += 1
            _complete_ledger_event(
                source_org,
                work_item_status["work_item_id"],
                "state",
                source_id,
                jira_issue_key,
                "existing",
                target_id=existing_status.get("id") if existing_status else (
                    event.get("target_id") if event else None
                ),
                details={"state": work_item_status["state"], "changed_date": changed_date},
                source_data=work_item_status,
            )
            _record_decision(
                jira_issue_key,
                "state",
                "skipped_existing",
                source_org=source_org,
                work_item_id=work_item_status["work_item_id"],
                source_id=source_id,
                target_id=existing_status.get("id") if existing_status else None,
                details={"state": work_item_status["state"], "changed_date": changed_date},
            )
            continue
        try:
            _complete_ledger_event(
                source_org, work_item_status["work_item_id"], "state", source_id,
                jira_issue_key, "uncertain", source_data=work_item_status,
            )
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                status_header,
                status_body,
                [],
                jira_api_token,
                marker,
                legacy_text,
                source_url=f"{source_org.rstrip('/')}/_workitems/edit/{work_item_status['work_item_id']}",
            )
            status_posted_count += 1
            seen_status_markers.add(status_identity)
            target_id = target_comment.get("id") if target_comment else None
            _complete_ledger_event(
                source_org,
                work_item_status["work_item_id"],
                "state",
                source_id,
                jira_issue_key,
                "reconciled" if outcome == "reconciled" else "posted",
                target_id=target_id,
                details={"state": work_item_status["state"], "changed_date": changed_date},
                source_data=work_item_status,
            )
            _record_decision(
                jira_issue_key,
                "state",
                outcome,
                source_org=source_org,
                work_item_id=work_item_status["work_item_id"],
                source_id=source_id,
                target_id=target_id,
                details={"state": work_item_status["state"], "changed_date": changed_date},
            )
            existing_comment_text.add(marker)
            existing_comment_text.add(legacy_marker)
            LOGGER.info(
                "%s status for ADO work item %s.",
                outcome.capitalize(),
                work_item_status["work_item_id"],
            )
        except Exception as error:
            _complete_ledger_event(
                source_org,
                work_item_status["work_item_id"],
                "state",
                source_id,
                jira_issue_key,
                "failed" if isinstance(error, requests.ConnectTimeout) else "uncertain",
                details={"error": type(error).__name__},
                source_data=work_item_status,
            )
            _record_failure(
                failures,
                f"Status for work item {work_item_status['work_item_id']}: "
                + ("comment outcome uncertain; manual review required."
                   if not isinstance(error, requests.ConnectTimeout) else type(error).__name__),
                jira_issue_key,
                "state",
                source_org=source_org,
                work_item_id=work_item_status["work_item_id"],
                source_id=source_id,
            )

    field_update_posted_count = 0
    seen_field_update_markers = set()
    for field_update in work_item_field_updates:
        if grouping_enabled:
            continue
        source_org = work_item_by_id[field_update["work_item_id"]]["organization_url"]
        source_id = str(field_update["revision"])
        legacy_marker = (
            f"[SYNCFORGE_FIELDS:{field_update['work_item_id']}:"
            f"{field_update['revision']}]"
        )
        marker = _event_marker(
            "fields", source_org, field_update["work_item_id"], source_id
        )
        field_identity = _work_item_event_identity(
            source_org, field_update["work_item_id"], source_id
        )
        event = _get_ledger_event(
            source_org,
            field_update["work_item_id"],
            "fields",
            source_id,
            jira_issue_key,
        )
        field_header = (
            "Azure DevOps field update\n"
            f"Work item: {field_update['work_item_id']}\n"
            f"Revision: {field_update['revision']}\n"
            f"Changed by: {field_update['changed_by']}\n"
            f"Changed: {format_ado_timestamp(field_update['changed_date'])}"
        )
        field_body = _format_field_update_body(field_update)
        legacy_field_header = (
            "Azure DevOps field update\n"
            f"Work item: {field_update['work_item_id']}\n"
            f"Revision: {field_update['revision']}"
        )
        field_lines = "\n".join(
            f"{format_ado_field_name(field_name)}: "
            f"{format_ado_field_value(change['old_value'])} -> "
            f"{format_ado_field_value(change['new_value'])}"
            for field_name, change in field_update["fields"].items()
        )
        legacy_field_body = (
            f"Changed by: {field_update['changed_by']}\n"
            f"Changed: {format_ado_timestamp(field_update['changed_date'])}\n\n"
            "Updated fields:\n"
            f"{field_lines}"
        )
        legacy_text = [
            jira_comment_matching_text(legacy_field_header, legacy_field_body),
            legacy_marker,
        ]
        existing_update = _find_jira_comment(
            jira_comments, marker=marker, legacy_text=legacy_text
        )
        if (
            field_identity in seen_field_update_markers
            or _ledger_comment_is_present(event, jira_comment_ids)
            or existing_update
        ):
            field_skipped_count += 1
            _complete_ledger_event(
                source_org,
                field_update["work_item_id"],
                "fields",
                source_id,
                jira_issue_key,
                "existing",
                target_id=existing_update.get("id") if existing_update else (
                    event.get("target_id") if event else None
                ),
                details={"revision": field_update["revision"]},
                source_data=field_update,
            )
            _record_decision(
                jira_issue_key,
                "fields",
                "skipped_existing",
                source_org=source_org,
                work_item_id=field_update["work_item_id"],
                source_id=source_id,
                target_id=existing_update.get("id") if existing_update else None,
                details={"revision": field_update["revision"]},
            )
            continue

        try:
            _complete_ledger_event(
                source_org, field_update["work_item_id"], "fields", source_id,
                jira_issue_key, "uncertain", source_data=field_update,
            )
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                field_header,
                field_body,
                [],
                jira_api_token,
                marker,
                legacy_text,
                source_url=f"{source_org.rstrip('/')}/_workitems/edit/{field_update['work_item_id']}",
            )
            field_update_posted_count += 1
            seen_field_update_markers.add(field_identity)
            target_id = target_comment.get("id") if target_comment else None
            _complete_ledger_event(
                source_org,
                field_update["work_item_id"],
                "fields",
                source_id,
                jira_issue_key,
                "reconciled" if outcome == "reconciled" else "posted",
                target_id=target_id,
                details={"revision": field_update["revision"]},
                source_data=field_update,
            )
            _record_decision(
                jira_issue_key,
                "fields",
                outcome,
                source_org=source_org,
                work_item_id=field_update["work_item_id"],
                source_id=source_id,
                target_id=target_id,
                details={"revision": field_update["revision"]},
            )
            existing_comment_text.add(marker)
            existing_comment_text.add(legacy_marker)
            LOGGER.info(
                "%s field updates for ADO work item %s revision %s.",
                outcome.capitalize(),
                field_update["work_item_id"],
                field_update["revision"],
            )
        except Exception as error:
            _complete_ledger_event(
                source_org,
                field_update["work_item_id"],
                "fields",
                source_id,
                jira_issue_key,
                "failed" if isinstance(error, requests.ConnectTimeout) else "uncertain",
                details={"error": type(error).__name__},
                source_data=field_update,
            )
            _record_failure(
                failures,
                f"Field updates for work item {field_update['work_item_id']}: "
                + ("comment outcome uncertain; manual review required."
                   if not isinstance(error, requests.ConnectTimeout) else type(error).__name__),
                jira_issue_key,
                "fields",
                source_org=source_org,
                work_item_id=field_update["work_item_id"],
                source_id=source_id,
            )

    linked_attachment_count = 0
    if fallback_links:
        link_header = "Attachments not uploaded"
        legacy_link_header = "[SYNCFORGE_LINKS] Attachments not uploaded"
        link_body = (
            "These Azure DevOps attachments exceeded the configured upload limit "
            "and were stored as links instead."
        )
        fallback_source_id = "|".join(sorted(fallback_links))
        fallback_marker = _event_marker(
            "links", jira_issue_key, 0, fallback_source_id
        )
        legacy_text = [
            jira_comment_matching_text(link_header, link_body),
            legacy_link_header + link_body,
        ]
        try:
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                link_header,
                link_body,
                list(fallback_links.values()),
                jira_api_token,
                fallback_marker,
                legacy_text,
            )
            target_id = target_comment.get("id") if target_comment else None
            existing_comment_text.add(fallback_marker)
            for source_url, fallback_link in fallback_links.items():
                source_attachment = unique_attachments[source_url]
                _complete_ledger_event(
                    source_attachment["organization_url"],
                    source_attachment["work_item_id"],
                    "attachment",
                    source_url,
                    jira_issue_key,
                    "linked",
                    target_id=target_id,
                    details={
                        "filename": fallback_link["filename"],
                        "source_url": source_url,
                        "target_comment_id": target_id,
                    },
                    source_data=_attachment_source_record(source_attachment),
                )
                _record_decision(
                    jira_issue_key,
                    "attachment",
                    "linked",
                    source_org=source_attachment["organization_url"],
                    work_item_id=source_attachment["work_item_id"],
                    source_id=source_url,
                    target_id=target_id,
                    details={"filename": fallback_link["filename"]},
                )
            LOGGER.info(
                "%s %d oversized attachment link(s).",
                outcome.capitalize(),
                len(fallback_links),
            )
            linked_attachment_count = len(fallback_links)
        except Exception as error:
            _record_failure(
                failures,
                f"Could not post oversized attachment links ({type(error).__name__}).",
                jira_issue_key,
                "attachment_links",
                source_id=fallback_source_id,
            )

    LOGGER.info(
        "Sync run completed: posted %d comment(s), skipped %d duplicate(s), failures %d.",
        posted_count,
        skipped_count,
        len(failures),
    )
    run_summary = {
        "posted_comments": posted_count,
        "new_comments_posted": new_comments_posted_count,
        "comments_reconciled": comments_reconciled_count,
        "posted_status_comments": status_posted_count,
        "skipped_status_updates": status_skipped_count,
        "posted_field_update_comments": field_update_posted_count,
        "skipped_field_revisions": field_skipped_count,
        "uploaded_attachments": uploaded_attachment_count,
        "reconciled_attachments": reconciled_attachment_count,
        "linked_attachments": linked_attachment_count,
        "skipped_duplicates": skipped_count,
        "grouped_comments_posted": grouped_posted_count if grouping_enabled else 0,
        "grouped_comments_skipped": grouped_skipped_count if grouping_enabled else 0,
        "failures": failures,
        "failure_details": failures,
        "failure_count": len(failures),
    }
    outcome = _sync_outcome(created_issue, reused_issue, run_summary)
    run_summary["outcome"] = outcome
    _print_sync_outcome(
        outcome,
        jira_issue_key,
        work_item_inputs,
        jira_prefix,
        run_summary,
        created_issue,
        reused_issue,
        unattended,
    )
    _record_decision(
        jira_issue_key,
        "run",
        "completed_with_errors" if failures else "completed",
        details=run_summary,
    )
    update_run_state(
        "completed_with_errors" if failures else "completed",
        **run_summary,
    )
    if failures:
        for failure in failures:
            LOGGER.error("Failure: %s", failure)
        for work_item in work_items:
            _record_decision(
                jira_issue_key,
                "queue_watermark",
                "invalidated",
                source_org=work_item["organization_url"],
                work_item_id=work_item["work_item_id"],
                details={"reason": "synchronization_failed"},
            )
    else:
        for work_item in work_items:
            if work_item.get("observed_revision") and work_item.get("observed_changed_date"):
                _record_decision(
                    jira_issue_key,
                    "queue_watermark",
                    "completed",
                    source_org=work_item["organization_url"],
                    work_item_id=work_item["work_item_id"],
                    details={
                        "revision": work_item["observed_revision"],
                        "changed_date": str(work_item["observed_changed_date"]),
                        "comment_fingerprints": work_item.get("comment_fingerprints"),
                    },
                )
    return {
        "jira_issue_key": jira_issue_key,
        "work_item_id": (
            work_item_inputs[0] if work_item_inputs else None
        ),
        "created": created_issue,
        "reused": reused_issue,
        "summary": run_summary,
    }


def _controlled_organization(value, ado_configs):
    value = value.strip().rstrip("/").casefold()
    matches = set()
    for prefix, config in ado_configs.items():
        url = config["organization_url"].rstrip("/")
        parsed = urlsplit(url)
        aliases = {str(prefix).casefold(), url.casefold()}
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        if parsed.hostname and parsed.hostname.casefold() == "dev.azure.com" and len(parts) == 1:
            aliases.add(parts[0].casefold())
        elif parsed.hostname and parsed.hostname.casefold().endswith(".visualstudio.com") and not parts:
            aliases.add(parsed.hostname[:-len(".visualstudio.com")].casefold())
        if value in aliases:
            matches.add(url.casefold())
    return next(iter(matches)) if len(matches) == 1 else None


def _controlled_candidate_allowed(candidate, allowlist, ado_configs):
    prefix = candidate["organization_prefix"]
    config = ado_configs.get(prefix)
    if not isinstance(config, dict):
        return False
    organization = str(candidate["organization"]).rstrip("/").casefold()
    if organization != str(config.get("organization_url", "")).rstrip("/").casefold():
        return False
    for entry in allowlist:
        if (
            _controlled_organization(entry["organization"], ado_configs) == organization
            and entry["project"].casefold() == str(candidate["project"]).casefold()
            and entry["work_item_id"] == str(candidate["work_item_id"])
        ):
            return True
    return False


def _controlled_scope(candidate):
    return {
        "organization": candidate["organization_prefix"],
        "project": candidate["project"],
        "work_item_id": candidate["work_item_id"],
    }


def _controlled_queue_candidate_allowed(candidate, scopes, ado_configs):
    prefix = candidate.get("organization_prefix")
    configured = ado_configs.get(prefix)
    if prefix not in {"ONSD", "MBSD"} or not isinstance(configured, dict):
        return False
    if str(candidate.get("organization", "")).rstrip("/").casefold() != str(
        configured.get("organization_url", "")
    ).rstrip("/").casefold():
        return False
    return any(
        scope["organization"] == prefix
        and scope["project"].casefold() == str(candidate.get("project", "")).casefold()
        for scope in scopes
    )


def run_unattended_monitor(preview_only=True, allow_jira_writes=False):
    original_config = RUNTIME.config
    unattended = original_config.unattended
    controlled = validate_controlled_write(unattended)
    queue_mode = controlled["mode"] == "per_organization"
    approved_scopes = controlled["queue_scopes"] if queue_mode else controlled["allowlist"]

    def candidate_allowed(candidate):
        if queue_mode:
            return _controlled_queue_candidate_allowed(
                candidate, approved_scopes, original_config.ado_configs
            )
        return _controlled_candidate_allowed(candidate, approved_scopes, original_config.ado_configs)

    writes_enabled = (
        not preview_only and allow_jira_writes is True
        and unattended.get("allow_jira_writes", False) is True
        and controlled["enabled"] and bool(approved_scopes)
    )
    audit = {
        "enabled": controlled["enabled"], "jira_writes_enabled": writes_enabled,
        "approved_scopes": approved_scopes, "mode": controlled["mode"],
        "max_work_items_per_run": controlled["max_work_items_per_run"],
        "skipped_allowlist": [], "blocked_review": [], "skipped_limit": [], "skipped_ineligible": [],
        "issues_created": [], "issues_updated": [], "item_results": [],
        "comments_posted_or_reconciled": 0, "attachments_uploaded": 0,
        "failed_operations": [], "status": "started",
    }

    def record_controlled(status):
        audit["status"] = status
        RUNTIME.ledger.record_decision(
            run_id=RUNTIME.run_id, jira_issue_key="UNATTENDED",
            event_type="controlled_write", decision=status, details=audit,
        )

    def revalidate_configuration():
        load_configuration()
        if RUNTIME.config != original_config:
            raise RuntimeError("Configuration changed during the controlled run; retry after review.")

    record_controlled("started")
    queue_config = RUNTIME.config.queue_monitor
    if not queue_config.get("enabled", False):
        record_controlled("failed")
        raise RuntimeError("Queue monitoring is disabled in configuration.")
    active_rules = [
        rule for rule in queue_config.get("rules", [])
        if isinstance(rule, dict) and rule.get("enabled", True)
    ]
    if not active_rules:
        record_controlled("failed")
        raise RuntimeError("Queue monitoring has no active rules.")

    monitor = QueueMonitor(
        ledger=RUNTIME.ledger,
        checkpoint_path=RUNTIME.config.config_path.parent
        / queue_config.get("checkpoint_path", "queue_checkpoints.json"),
    )
    result = monitor.discover(
        RUNTIME.config.ado_configs,
        queue_config,
    )
    record_discovery(RUNTIME.ledger, RUNTIME.run_id, result)
    if result["errors"]:
        for error in result["errors"]:
            LOGGER.error("Queue discovery error: %s", error)
        audit["failed_operations"].append({"stage": "discovery", "count": len(result["errors"])})
        record_controlled("failed")
        raise RuntimeError(
            "Queue discovery completed with "
            f"{len(result['errors'])} error(s)."
        )

    candidates = result["candidates"]
    for candidate in candidates:
        if candidate["classification"] == "REVIEW_REQUIRED":
            audit["blocked_review"].append(_controlled_scope(candidate))
        elif len(candidate.get("jira_issue_keys", [])) > 1:
            audit["skipped_ineligible"].append({
                **_controlled_scope(candidate), "reason": "manual_multi_target_only",
            })
        elif queue_mode and "REVIEW_REQUIRED" in candidate.get("jira_target_states", {}).values():
            audit["blocked_review"].append(_controlled_scope(candidate))
        elif queue_mode and candidate.get("is_terminal") is not False:
            audit["skipped_ineligible"].append({
                **_controlled_scope(candidate), "reason": "terminal_or_unverified_state",
            })
        elif candidate["classification"] in {"NEW_CANDIDATE", "TRACKED_UPDATE"} and not candidate_allowed(candidate):
            audit["skipped_allowlist"].append(_controlled_scope(candidate))
    print(
        f"Unattended discovery found {len(candidates)} candidate(s); "
        f"Jira writes {'enabled' if writes_enabled else 'disabled'}."
    )
    if not writes_enabled:
        if not preview_only and allow_jira_writes and (
            not controlled["enabled"] or not approved_scopes
        ):
            LOGGER.warning("Controlled writes are disabled or the active scope list is empty; discovery only.")
        for candidate in candidates:
            print(
                f"- {candidate['organization_prefix']}/{candidate['project']} "
                f"{candidate['work_item_id']} - {candidate['title']} "
                f"({candidate['classification']}: {', '.join(candidate['reason_details'])})"
            )
        record_controlled("completed")
        return {
            "mode": "preview",
            "candidates": candidates,
            "processed": 0,
            "failed": 0,
            "discovery_summary": result["summary"],
            "jira_writes_enabled": False,
            "controlled_write": audit,
        }

    actionable = [
        candidate for candidate in candidates
        if candidate["classification"] in {"NEW_CANDIDATE", "TRACKED_UPDATE"}
        and len(candidate.get("jira_issue_keys", [])) <= 1
        and (not queue_mode or (
            candidate.get("is_terminal") is False
            and "REVIEW_REQUIRED" not in candidate.get("jira_target_states", {}).values()
        ))
        and candidate_allowed(candidate)
    ]
    if not actionable:
        record_controlled("completed")
        return {
            "mode": "automated", "candidates": candidates, "processed": 0,
            "failed": 0, "discovery_summary": result["summary"],
            "jira_writes_enabled": True, "controlled_write": audit,
        }
    try:
        get_required_environment_variable("JIRA_API_TOKEN")
    except RuntimeError:
        audit["failed_operations"].append({"stage": "credentials"})
        record_controlled("failed")
        raise
    processed = 0
    failed = 0
    selected_organizations = set()
    selected_count = 0
    for candidate in actionable:
        organization = str(candidate["organization"]).rstrip("/").casefold()
        if selected_count >= controlled["max_work_items_per_run"] or (
            queue_mode and organization in selected_organizations
        ):
            audit["skipped_limit"].append(_controlled_scope(candidate))
            continue
        selected_count += 1
        selected_organizations.add(organization)
        prefix = candidate["organization_prefix"]
        work_item_id = str(candidate["work_item_id"])
        pat_name = f"AZDO_{prefix.upper()}_PAT"
        if not os.environ.get(pat_name):
            failed += 1
            LOGGER.error(
                "Missing credential %s for unattended ADO item %s.",
                pat_name,
                work_item_id,
            )
            audit["failed_operations"].append({**_controlled_scope(candidate), "stage": "credentials"})
            continue
        print(
            f"Processing {prefix}/{candidate['project']} "
            f"{work_item_id}"
        )
        try:
            revalidate_configuration()
            refreshed = monitor.discover(
                RUNTIME.config.ado_configs, queue_config, advance_checkpoints=False
            )
            if refreshed["errors"]:
                raise RuntimeError("Controlled-write revalidation discovery was incomplete.")
            matching = [
                item for item in refreshed["candidates"]
                if str(item["organization"]).rstrip("/").casefold()
                == str(candidate["organization"]).rstrip("/").casefold()
                and str(item["project"]).casefold() == str(candidate["project"]).casefold()
                and str(item["work_item_id"]) == work_item_id
            ]
            if len(matching) != 1:
                raise RuntimeError("Controlled-write candidate is no longer uniquely eligible.")
            current = matching[0]
            if len(current.get("jira_issue_keys", [])) > 1:
                raise RuntimeError("Multi-target associations require manual selection.")
            if current["classification"] in {"UNCHANGED_TRACKED", "EXCLUDED_TERMINAL"}:
                audit["skipped_ineligible"].append({
                    **_controlled_scope(current), "classification": current["classification"],
                })
                record_controlled("processing")
                continue
            if current["classification"] == "REVIEW_REQUIRED":
                audit["blocked_review"].append(_controlled_scope(current))
                LOGGER.warning("ADO item %s requires manual review; no Jira write was attempted.", work_item_id)
                record_controlled("processing")
                continue
            if queue_mode and (
                current.get("is_terminal") is not False
                or "REVIEW_REQUIRED" in current.get("jira_target_states", {}).values()
            ):
                audit["skipped_ineligible"].append({
                    **_controlled_scope(current), "reason": "terminal_or_unverified_state",
                })
                record_controlled("processing")
                continue
            if (
                current["classification"] != candidate["classification"]
                or not candidate_allowed(current)
                or current["organization_prefix"] != prefix
            ):
                audit["blocked_review"].append(_controlled_scope(candidate))
                raise RuntimeError("Controlled-write candidate eligibility changed; manual review is required.")
            if candidate["classification"] == "TRACKED_UPDATE":
                previous_key = candidate.get("jira_issue_key")
                current_key = current.get("jira_issue_key")
                if (
                    not isinstance(previous_key, str) or not isinstance(current_key, str)
                    or previous_key.casefold() != current_key.casefold()
                    or current_key.rpartition("-")[0].casefold() != prefix.casefold()
                ):
                    audit["blocked_review"].append(_controlled_scope(candidate))
                    raise RuntimeError("Jira mapping changed or does not match the authorized organization.")
            revalidate_configuration()
            target = (
                {
                    "mode": "sync",
                    "jira_issue_key": current["jira_issue_key"],
                    "work_item_ids": [work_item_id],
                }
                if candidate["classification"] == "TRACKED_UPDATE"
                else {"mode": "bulk_create", "prefix": prefix, "work_item_ids": [work_item_id]}
            )
            sync_result = _run_sync_once(
                target_override=target,
                preview_only=False,
                approved=True,
                unattended=True,
            )
            if not isinstance(sync_result, dict) or sync_result.get("cancelled"):
                raise RuntimeError("The item requires manual review; no synchronization was completed.")
            item_summary = sync_result.get("summary", {})
            issue_key = sync_result.get("jira_issue_key")
            comment_count = sum(
                item_summary.get(name, 0) for name in (
                    "posted_comments", "posted_status_comments", "posted_field_update_comments",
                    "grouped_comments_posted",
                )
            )
            if issue_key:
                if sync_result.get("created"):
                    audit["issues_created"].append(issue_key)
                elif comment_count or item_summary.get("uploaded_attachments", 0) or item_summary.get("linked_attachments", 0):
                    audit["issues_updated"].append(issue_key)
            audit["item_results"].append({**_controlled_scope(candidate), "jira_issue_key": issue_key,
                                          "created": bool(sync_result.get("created")), "summary": item_summary})
            audit["comments_posted_or_reconciled"] += comment_count
            audit["attachments_uploaded"] += item_summary.get("uploaded_attachments", 0)
            if sync_result.get("summary", {}).get("failure_count", 0):
                raise RuntimeError("Synchronization completed with errors; review the activity log.")
            processed += 1
        except Exception as error:
            failed += 1
            if isinstance(error, JiraCreateReview):
                audit["blocked_review"].append(_controlled_scope(candidate))
            audit["failed_operations"].append({**_controlled_scope(candidate), "stage": "synchronization"})
            LOGGER.exception(
                "Unattended processing failed for ADO work item %s.",
                work_item_id,
            )
            if candidate["classification"] == "TRACKED_UPDATE":
                RUNTIME.ledger.record_decision(
                    run_id=RUNTIME.run_id,
                    jira_issue_key=candidate["jira_issue_key"],
                    source_org=original_config.ado_configs[prefix]["organization_url"],
                    work_item_id=work_item_id,
                    event_type="queue_watermark",
                    decision="invalidated",
                    details={"reason": "unattended_processing_failed"},
                )
            RUNTIME.ledger.record_decision(
                run_id=RUNTIME.run_id,
                jira_issue_key="CREATION_PENDING",
                source_org=original_config.ado_configs[prefix]["organization_url"],
                work_item_id=work_item_id,
                event_type="unattended_item",
                source_id=work_item_id,
                decision="failed",
                details={"error": type(error).__name__},
            )
        record_controlled("processing")
    record_controlled("completed_with_errors" if failed else "completed")
    return {
        "mode": "automated",
        "candidates": candidates,
        "processed": processed,
        "failed": failed,
        "discovery_summary": result["summary"],
        "jira_writes_enabled": True,
        "controlled_write": audit,
    }


def run_sync(target_override=None):
    ensure_setup()
    target = target_override or get_sync_target()
    if target["mode"] == "queue_review":
        _run_queue_review()
        return
    ensure_environment_variables()
    if target["mode"] == "bulk_create":
        _run_bulk_sync(target["prefix"], target["work_item_ids"])
        return
    _run_sync_once(target_override=target)