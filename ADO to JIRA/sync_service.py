import csv
import hashlib
import json
import os
import re
import time

import requests
from azure.devops.connection import Connection
from msrest.authentication import BasicAuthentication

import ado_client
import jira_client
from config import (
    APP_VERSION,
    BASE_DIR,
    ensure_environment_variables,
    ensure_setup,
    get_prompt_input,
    get_sync_target,
    get_required_environment_variable,
    print_error,
    save_jira_issue_type_mapping,
    update_run_state,
)
from models import RUNTIME
from network import call_with_retry
from transforms import (
    comment_timestamp_sort_key,
    ado_html_to_jira_adf_content,
    extract_ado_work_item_ids,
    format_ado_field_value,
    format_ado_field_name,
    format_ado_timestamp,
    get_comment_attachment_urls,
    get_comment_author,
    get_jira_comment_text,
    jira_comment_matching_text,
    remove_html_formatting,
)


LOGGER = RUNTIME.logger
PREFLIGHT_TEXT_WARNING_CHARS = 30000


def _confirm_sync(jira_issue_key):
    response = get_prompt_input(
        f"Post the planned updates to Jira issue {jira_issue_key}? (yes/no): "
    ).strip().lower()
    return response in {"y", "yes"}


def _event_marker(event_type, source_org, work_item_id, source_id):
    identity = json.dumps(
        [source_org, str(work_item_id), event_type, str(source_id)],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return f"[ADO_TO_JIRA_{event_type.upper()}:{digest}]"


def _comment_source_id(comment):
    source_id = comment.get("CommentId")
    if source_id:
        return str(source_id)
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
        f"{format_ado_field_value(change['old_value'])} -> "
        f"{format_ado_field_value(change['new_value'])}"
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
    footer_marker = marker.strip("[]")
    return marker in body_text or bool(
        footer_marker and footer_marker in body_text
    )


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


def _post_or_reconcile_comment(
    jira_issue_key,
    header,
    body,
    attachment_links,
    jira_api_token,
    marker,
    legacy_text=None,
):
    for attempt in range(4):
        try:
            created = jira_client.add_jira_comment(
                jira_issue_key,
                header,
                body,
                attachment_links,
                jira_api_token,
                sync_marker=marker,
            )
            return created, "posted"
        except requests.RequestException as error:
            status_code = (
                error.response.status_code if error.response is not None else None
            )
            retryable = status_code is None or status_code >= 500
            if retryable:
                time.sleep(min(0.5 * (2**attempt), 8))
            try:
                _, _, refreshed_comments = jira_client.get_jira_issue_data(
                    jira_issue_key, jira_api_token
                )
            except requests.RequestException:
                raise error
            existing = _find_jira_comment(
                refreshed_comments, marker=marker, legacy_text=legacy_text
            )
            if existing:
                return existing, "reconciled"
            if not retryable or attempt == 3:
                raise


def _record_failure(failures, message, jira_issue_key, event_type, **source):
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
            f"Original error: {original_message}"
        )
    return f"ADO work item {work_item_id}: {original_message}"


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
    response = get_prompt_input(
        "Create this Jira ticket? (yes/no): "
    ).strip().lower()
    return response in {"y", "yes"}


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
        field_id: message
        for field_id, message in payload["errors"].items()
        if isinstance(message, str) and re.search(r"\brequired\b", message, re.I)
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
        selected_value = get_prompt_input(f"{field_name}: ").strip()
        if not selected_value:
            raise ValueError(f"A value is required for Jira field {field_name}.")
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
):
    additional_fields = {}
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
            metadata = jira_client.get_jira_issue_create_field_metadata(
                project_key,
                issue_type_id,
                jira_api_token,
            )
            for field_id, error_message in required_errors.items():
                if field_id in additional_fields:
                    print_error(
                        f"Jira still requires {field_id} after its value was provided."
                    )
                    raise RuntimeError(
                        f"Jira rejected the selected value for required field {field_id}: "
                        f"{error_message}"
                    ) from error
                field_metadata = _find_jira_field_metadata(field_id, metadata)
                if field_metadata is None:
                    print_error(
                        f"Jira requires field {field_id}, but did not return "
                        "its create options."
                    )
                    raise RuntimeError(
                        f"Jira requires {field_id}, but its create-field metadata "
                        "was unavailable."
                    ) from error
                field_metadata.setdefault("fieldId", field_id)
                resolved_field_id, field_value = _prompt_for_required_jira_field(
                    field_metadata,
                    error_message,
                )
                additional_fields[resolved_field_id] = field_value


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
        raise RuntimeError(_format_ado_retrieval_error(work_item, error)) from error


def _resolve_jira_issue_type(prefix, ado_work_item_type, jira_api_token):
    prefix_config = RUNTIME.config.ado_configs[prefix]
    issue_types = jira_client.get_jira_project_issue_types(prefix, jira_api_token)
    available_types = {
        issue_type["name"].casefold(): issue_type
        for issue_type in issue_types
        if issue_type.get("name") and issue_type.get("id") and not issue_type.get("subtask")
    }
    if not available_types:
        raise RuntimeError(f"No standard Jira issue types are available in {prefix}.")

    mappings = prefix_config.get("jira_issue_type_mappings", {})
    if not isinstance(mappings, dict):
        raise RuntimeError(
            f"jira_issue_type_mappings for {prefix} must be an object."
        )
    mapped_type = next(
        (
            value
            for key, value in mappings.items()
            if str(key).casefold() == ado_work_item_type.casefold()
        ),
        None,
    )
    if mapped_type:
        selected = available_types.get(str(mapped_type).casefold())
        if selected:
            return selected
        print(
            f"The saved Jira issue type '{mapped_type}' is no longer available "
            f"in project {prefix}; choose a replacement."
        )

    names = sorted(issue_type["name"] for issue_type in available_types.values())
    print(
        f"ADO work item type '{ado_work_item_type}' has no valid Jira mapping "
        f"for {prefix}."
    )
    print("Available Jira issue types: " + ", ".join(names))
    while True:
        selected_name = get_prompt_input(
            f"Map '{ado_work_item_type}' to which Jira issue type? "
        ).strip()
        selected = available_types.get(selected_name.casefold())
        if selected:
            save_jira_issue_type_mapping(
                prefix,
                ado_work_item_type,
                selected["name"],
            )
            print(f"Saved mapping: {ado_work_item_type} -> {selected['name']}.")
            return selected
        print_error("Enter one of the available Jira issue-type names.")


def _build_jira_issue_description(prefix, work_item_id, ado_fields):
    source_url = (
        RUNTIME.config.ado_configs[prefix]["organization_url"].rstrip("/")
        + f"/_workitems/edit/{work_item_id}"
    )
    content = [
        {
            "type": "paragraph",
            "content": [
                {"type": "text", "text": f"ADO work item {work_item_id}: "},
                {
                    "type": "text",
                    "text": source_url,
                    "marks": [{"type": "link", "attrs": {"href": source_url}}],
                },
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
        value = ado_fields.get(field_reference_name)
        plain_value = remove_html_formatting(str(value)) if value else ""
        if not plain_value:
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
        preview_lines.extend(["", label, plain_value])
        content.extend(ado_html_to_jira_adf_content(value))
    return {"type": "doc", "version": 1, "content": content}, "\n".join(preview_lines)


def _create_or_reuse_jira_issue(prefix, work_item_id, jira_api_token):
    prefix_config = RUNTIME.config.ado_configs[prefix]
    source_org = prefix_config["organization_url"]
    normalized_prefix = "".join(
        character.lower() for character in prefix if character.isalnum()
    )
    label = f"ado-{normalized_prefix}-{work_item_id}"

    ledger_mapping = RUNTIME.ledger.get_created_issue(
        source_org, work_item_id, prefix
    )
    existing_issues = jira_client.find_jira_issues_by_label(
        prefix, label, jira_api_token
    )
    if len(existing_issues) > 1:
        raise RuntimeError(
            f"Found multiple Jira issues with creation marker {label}: "
            + ", ".join(existing_issues)
        )
    if existing_issues:
        jira_issue_key = existing_issues[0]
        if (
            not ledger_mapping
            or ledger_mapping["jira_issue_key"] != jira_issue_key
        ):
            RUNTIME.ledger.save_created_issue(
                source_org, work_item_id, prefix, jira_issue_key, label
            )
        _record_issue_creation_decision(
            jira_issue_key,
            prefix,
            work_item_id,
            "reused",
            marker=label,
        )
        print(f"Found existing Jira issue {jira_issue_key}; reusing it.")
        return jira_issue_key, True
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
            RUNTIME.ledger.delete_created_issue(
                source_org,
                work_item_id,
                prefix,
                jira_issue_key,
            )
            LOGGER.info(
                "Removed stale Jira issue mapping %s for ADO work item %s.",
                jira_issue_key,
                work_item_id,
            )
            print(
                f"Previously linked Jira issue {jira_issue_key} no longer exists; "
                "continuing with ticket creation."
            )
        else:
            LOGGER.info(
                "Reusing Jira issue %s recorded for ADO work item %s.",
                jira_issue_key,
                work_item_id,
            )
            _record_issue_creation_decision(
                jira_issue_key,
                prefix,
                work_item_id,
                "reused",
                marker=label,
                source="ledger",
            )
            return jira_issue_key, True

    _, _, ado_work_item = _get_ado_work_item(prefix, work_item_id)
    ado_fields = getattr(ado_work_item, "fields", {}) or {}
    ado_work_item_type = ado_fields.get("System.WorkItemType")
    title = ado_fields.get("System.Title")
    if not isinstance(ado_work_item_type, str) or not ado_work_item_type.strip():
        raise RuntimeError(f"ADO work item {work_item_id} has no work item type.")
    if not isinstance(title, str) or not title.strip():
        raise RuntimeError(f"ADO work item {work_item_id} has no title.")

    issue_type = _resolve_jira_issue_type(
        prefix,
        ado_work_item_type.strip(),
        jira_api_token,
    )
    summary = f"{ado_work_item_type.strip()} {work_item_id} - {title.strip()}"
    description, description_preview = _build_jira_issue_description(
        prefix,
        work_item_id,
        ado_fields,
    )
    print("\nJira ticket creation preview")
    print(f"Azure DevOps organization prefix: {prefix}")
    print(f"ADO work item: {work_item_id}")
    print(f"Jira project: {prefix}")
    print(f"Jira issue type: {issue_type['name']}")
    print(f"Summary: {summary}")
    print(f"Description:\n{description_preview}")
    print(f"Duplicate-prevention label: {label}")
    if not _confirm_jira_issue_creation():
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

    jira_issue_key = _create_jira_issue_with_required_fields(
        project_key=prefix,
        issue_type_id=issue_type["id"],
        summary=summary,
        description=description,
        label=label,
        jira_api_token=jira_api_token,
    )
    RUNTIME.ledger.save_created_issue(
        source_org, work_item_id, prefix, jira_issue_key, label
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
    print(f"Created Jira issue {jira_issue_key}.")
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
        writer = csv.DictWriter(output_file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(comments)


def run_sync():
    LOGGER.info("Sync session started (version %s).", APP_VERSION)
    ensure_setup()
    ensure_environment_variables()
    target = get_sync_target()
    creating_issue = target["mode"] == "create"
    if creating_issue:
        jira_prefix = target["prefix"]
        work_item_inputs = [target["work_item_id"]]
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

    if creating_issue:
        jira_issue_key, _ = _create_or_reuse_jira_issue(
            jira_prefix,
            target["work_item_id"],
            jira_api_token,
        )
        if jira_issue_key is None:
            return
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
        raise RuntimeError(f"Could not read Jira issue {jira_issue_key}: {error}") from error

    jira_comment_ids = {
        str(comment["id"]) for comment in jira_comments if comment.get("id")
    }
    if not creating_issue:
        work_item_inputs = extract_ado_work_item_ids(jira_summary)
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
            for comment in ado_client.get_work_item_comments(
                work_item_tracking_client,
                work_item_id,
                work_item["pat"],
                work_item=ado_work_item,
            ):
                raw_text = comment.get("text", "")
                comments.append(
                    {
                        "WorkItemId": work_item_id,
                        "ADO": work_item["prefix"],
                        "CommentId": comment.get("id", ""),
                        "CommentCreatedDate": comment.get("createdDate", ""),
                        "CommentCreatedBy": get_comment_author(comment),
                        "CommentText": raw_text,
                        "PlainText": remove_html_formatting(raw_text),
                    }
                )
            ado_attachments = ado_client.get_work_item_attachments(
                work_item["organization_url"],
                work_item_id,
                work_item["pat"],
            )
            for attachment in ado_attachments:
                attachment["ado"] = work_item["prefix"]
                attachment["organization_url"] = work_item["organization_url"]
                attachment["pat"] = work_item["pat"]
            attachments.extend(ado_attachments)
            revision = getattr(ado_work_item, "rev", None)
            if revision is None:
                revision = (getattr(ado_work_item, "fields", {}) or {}).get("System.Rev")
            latest_revision = int(revision or 0)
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
                    field_update = ado_client.get_work_item_field_update(
                        work_item["organization_url"],
                        work_item_id,
                        field_revision,
                        work_item["pat"],
                    )
                except Exception as error:
                    _complete_ledger_event(
                        work_item["organization_url"],
                        work_item_id,
                        "fields",
                        source_id,
                        jira_issue_key,
                        "failed",
                        details={"error": str(error), "revision": field_revision},
                        source_data={"revision": field_revision},
                    )
                    _record_decision(
                        jira_issue_key,
                        "fields",
                        "failed",
                        source_org=work_item["organization_url"],
                        work_item_id=work_item_id,
                        source_id=source_id,
                        details={"error": str(error), "revision": field_revision},
                    )
                    raise
                if field_update:
                    if field_update["fields"]:
                        work_item_field_updates.append(field_update)
                    else:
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
    organization_urls_by_prefix = {
        work_item["prefix"]: work_item["organization_url"]
        for work_item in work_items
    }
    comment_attachment_count = 0
    for comment in comments:
        comment_attachments = get_comment_attachment_urls(
            comment["CommentText"], organization_urls_by_prefix[comment["ADO"]]
        )
        comment_attachment_count += len(comment_attachments)
        for comment_attachment in comment_attachments:
            url = comment_attachment["url"]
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
    comments_already_synced = 0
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
    print(f"Jira issue: {jira_issue_key}")
    print(f"Source organizations: {', '.join(preflight['source_orgs'])}")
    print(f"ADO work items: {', '.join(work_item_inputs)}")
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

    if not _confirm_sync(jira_issue_key):
        update_run_state("cancelled", reason="User declined Jira posting.")
        _record_decision(jira_issue_key, "preflight", "cancelled", details=preflight)
        if creating_issue:
            print(
                f"Jira issue {jira_issue_key} was created and remains available. "
                f"Enter {jira_issue_key} at the prompt to sync it later."
            )
        LOGGER.info("Sync cancelled before Jira posting.")
        return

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
            uploaded_attachment, message, fallback_link = jira_client.upload_jira_attachment(
                jira_issue_key,
                attachment,
                attachment["pat"],
                jira_api_token,
                known_attachment_ids,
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
            _complete_ledger_event(
                attachment["organization_url"],
                attachment["work_item_id"],
                "attachment",
                attachment["url"],
                jira_issue_key,
                "failed",
                details={"error": str(error)},
                source_data=_attachment_source_record(attachment),
            )
            _record_failure(
                failures,
                f"Attachment {attachment['name']}: {error}",
                jira_issue_key,
                "attachment",
                source_org=attachment["organization_url"],
                work_item_id=attachment["work_item_id"],
                source_id=attachment["url"],
            )

    posted_count = 0
    skipped_count = 0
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
            uploaded_by_url[item["url"]]
            for item in comment_attachments
            if item["url"] in uploaded_by_url
        ]
        attachment_links.extend(
            fallback_links[item["url"]]
            for item in comment_attachments
            if item["url"] in fallback_links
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
                        f"Comment attachments for {comment['CommentCreatedBy']}: {error}",
                        jira_issue_key,
                        "comment_attachments",
                        source_org=source_org,
                        work_item_id=comment["WorkItemId"],
                        source_id=source_id,
                    )
            continue

        try:
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                comment_header,
                comment["PlainText"],
                attachment_links,
                jira_api_token,
                marker,
                legacy_text,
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
                "failed",
                details={"error": str(error)},
                source_data=comment,
            )
            _record_failure(
                failures,
                f"Jira comment post failed for {comment['CommentCreatedBy']}: {error}",
                jira_issue_key,
                "comment",
                source_org=source_org,
                work_item_id=comment["WorkItemId"],
                source_id=source_id,
            )

    status_posted_count = 0
    status_skipped_count = 0
    seen_status_markers = set()
    for work_item_status in _latest_state_updates(work_item_statuses):
        source_org = work_item_by_id[work_item_status["work_item_id"]]["organization_url"]
        changed_date = work_item_status["changed_date"]
        source_id = f"{work_item_status['state']}:{changed_date}"
        legacy_marker = (
            f"[ADO_TO_JIRA_STATE:{work_item_status['work_item_id']}:"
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
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                status_header,
                status_body,
                [],
                jira_api_token,
                marker,
                legacy_text,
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
                "failed",
                details={"error": str(error)},
                source_data=work_item_status,
            )
            _record_failure(
                failures,
                f"Status for work item {work_item_status['work_item_id']}: {error}",
                jira_issue_key,
                "state",
                source_org=source_org,
                work_item_id=work_item_status["work_item_id"],
                source_id=source_id,
            )

    field_update_posted_count = 0
    seen_field_update_markers = set()
    for field_update in work_item_field_updates:
        source_org = work_item_by_id[field_update["work_item_id"]]["organization_url"]
        source_id = str(field_update["revision"])
        legacy_marker = (
            f"[ADO_TO_JIRA_FIELDS:{field_update['work_item_id']}:"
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
            target_comment, outcome = _post_or_reconcile_comment(
                jira_issue_key,
                field_header,
                field_body,
                [],
                jira_api_token,
                marker,
                legacy_text,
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
                "failed",
                details={"error": str(error)},
                source_data=field_update,
            )
            _record_failure(
                failures,
                f"Field updates for work item {field_update['work_item_id']}: {error}",
                jira_issue_key,
                "fields",
                source_org=source_org,
                work_item_id=field_update["work_item_id"],
                source_id=source_id,
            )

    linked_attachment_count = 0
    if fallback_links:
        link_header = "Attachments not uploaded"
        legacy_link_header = "[ADO_TO_JIRA_LINKS] Attachments not uploaded"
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
                f"Could not post oversized attachment links: {error}",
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
    print("\nSync summary")
    print(f"Run ID: {RUNTIME.run_id}")
    print(f"Jira issue: {jira_issue_key}")
    print(f"Comments posted or reconciled: {posted_count}")
    print(f"Comments skipped as duplicates: {skipped_count}")
    print(f"State updates posted: {status_posted_count}")
    print(f"State updates skipped: {status_skipped_count}")
    print(f"Field revisions posted: {field_update_posted_count}")
    print(f"Field revisions skipped: {field_skipped_count}")
    print(f"Attachments uploaded: {uploaded_attachment_count}")
    print(f"Attachments reconciled after retry: {reconciled_attachment_count}")
    print(f"Attachments linked as fallbacks: {linked_attachment_count}")
    if failures:
        print_error(f"Failures: {len(failures)}")
    else:
        print(f"Failures: {len(failures)}")
    for failure in failures:
        print_error(f"- {failure}")
    run_summary = {
        "posted_comments": posted_count,
        "posted_status_comments": status_posted_count,
        "skipped_status_updates": status_skipped_count,
        "posted_field_update_comments": field_update_posted_count,
        "skipped_field_revisions": field_skipped_count,
        "uploaded_attachments": uploaded_attachment_count,
        "reconciled_attachments": reconciled_attachment_count,
        "linked_attachments": linked_attachment_count,
        "skipped_duplicates": skipped_count,
        "failures": failures,
        "failure_details": failures,
        "failure_count": len(failures),
    }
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