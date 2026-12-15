import hashlib
import json
from datetime import datetime, timezone
from math import floor

from transforms import (
    ado_html_to_jira_adf_content,
    format_ado_field_name,
    format_ado_field_value,
    jira_link_node,
)


CATEGORY_STATUS = "status_assignment"
CATEGORY_PRIORITY = "priority_classification"
CATEGORY_COMMENTS = "engineering_comments"
CATEGORY_TECHNICAL = "technical_fields"
CATEGORY_ATTACHMENTS = "attachments"
CATEGORY_CRITICAL = "critical_events"
CATEGORY_WORK_ITEM_UPDATE = "work_item_updates"


def _parse_timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, AttributeError):
        return None


def _fixed_window(timestamp, window_minutes):
    parsed = _parse_timestamp(timestamp)
    if parsed is None:
        return "unknown"
    epoch_seconds = int(parsed.timestamp())
    window_seconds = max(1, int(window_minutes)) * 60
    start = epoch_seconds - (epoch_seconds % window_seconds)
    return datetime.fromtimestamp(start, timezone.utc).isoformat()


def _event_marker(source_org, project, work_item_id, category, window, source_events):
    identities = sorted(
        {
            json.dumps(
                [
                    str(event["event_type"]),
                    str(event["source_id"]),
                ],
                separators=(",", ":"),
            )
            for event in source_events
        }
    )
    identity = json.dumps(
        [
            str(source_org).rstrip("/").casefold(),
            str(project).casefold(),
            str(work_item_id),
            category,
            window,
            identities,
        ],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"[SYNCFORGE_GROUP:{digest}]"


def _display_category(category):
    if category == CATEGORY_COMMENTS:
        return "ADO Comments"
    return category.replace("_", " ").title()


def classify_field(field_update, config):
    fields = field_update.get("fields", {}) or {}
    critical = config.get("critical", {}) or {}
    critical_names = {
        str(name).casefold()
        for name in (critical.get("field_names", []) or [])
    }
    priority_names = {
        "System.Priority",
        "Microsoft.VSTS.Common.Priority",
        "Microsoft.VSTS.Common.Severity",
        "System.WorkItemType",
        "System.AreaPath",
        "System.IterationPath",
    }
    for name in fields:
        if str(name).casefold() in critical_names:
            return CATEGORY_CRITICAL
    for name in fields:
        if name in priority_names:
            return CATEGORY_PRIORITY
    if field_update.get("state_change"):
        return CATEGORY_STATUS
    return CATEGORY_TECHNICAL


def classify_status(status_update, config):
    critical_states = {
        str(value).casefold()
        for value in (
            (config.get("critical", {}) or {}).get("states", []) or []
        )
    }
    if str(status_update.get("state", "")).casefold() in critical_states:
        return CATEGORY_CRITICAL
    return CATEGORY_STATUS


def group_updates(
    comments,
    statuses,
    field_updates,
    attachments,
    source_org,
    project,
    config=None,
):
    config = config or {}
    categories = config.get("categories", {}) or {}
    window_minutes = int(config.get("window_minutes", 15) or 15)
    mode = config.get("manual_mode", "immediate")
    if mode == "immediate" and config.get("runtime_manual", False):
        window_minutes = 525600
    merge_manual_categories = bool(
        config.get("merge_manual_update_categories", True)
    )
    manual_merged_window = (
        "immediate"
        if mode == "immediate" and config.get("runtime_manual", False)
        else None
    )

    groups = {}

    def add(category, event_type, source_id, timestamp, payload):
        if (
            manual_merged_window
            and merge_manual_categories
            and category in {
                CATEGORY_STATUS,
                CATEGORY_PRIORITY,
                CATEGORY_TECHNICAL,
                CATEGORY_CRITICAL,
            }
        ):
            category = CATEGORY_WORK_ITEM_UPDATE
        if not categories.get(category, True):
            category = CATEGORY_TECHNICAL
        window = manual_merged_window or _fixed_window(timestamp, window_minutes)
        key = (
            str(source_org).rstrip("/").casefold(),
            str(project).casefold(),
            str(payload.get("work_item_id")),
            category,
            window,
        )
        group = groups.setdefault(
            key,
            {
                "source_org": source_org,
                "project": project,
                "work_item_id": payload["work_item_id"],
                "category": category,
                "window": window,
                "events": [],
                "payloads": [],
            },
        )
        event = {
            "event_type": event_type,
            "source_id": str(source_id),
            "timestamp": timestamp,
        }
        group["events"].append(event)
        group["payloads"].append(payload)

    for comment in comments:
        work_item_id = comment.get("WorkItemId")
        add(
            CATEGORY_COMMENTS,
            "comment",
            comment.get("CommentId")
            or comment.get("CommentCreatedDate")
            or comment.get("CommentText"),
            comment.get("CommentCreatedDate"),
            {**comment, "work_item_id": work_item_id},
        )

    for status in statuses:
        category = classify_status(status, config)
        source_id = f"{status.get('state')}:{status.get('changed_date')}"
        add(
            category,
            "state",
            source_id,
            status.get("changed_date"),
            {**status, "work_item_id": status.get("work_item_id")},
        )

    for field_update in field_updates:
        category = classify_field(field_update, config)
        add(
            category,
            "fields",
            str(field_update.get("revision")),
            field_update.get("changed_date"),
            {
                **field_update,
                "work_item_id": field_update.get("work_item_id"),
            },
        )

    for attachment in attachments:
        add(
            CATEGORY_ATTACHMENTS,
            "attachment",
            attachment.get("url"),
            attachment.get("changed_date"),
            {
                **attachment,
                "work_item_id": attachment.get("work_item_id"),
            },
        )

    result = []
    for group in groups.values():
        group["events"] = sorted(
            group["events"],
            key=lambda event: (
                str(event["timestamp"] or ""),
                event["event_type"],
                event["source_id"],
            ),
        )
        group["marker"] = _event_marker(
            group["source_org"],
            group["project"],
            group["work_item_id"],
            group["category"],
            group["window"],
            group["events"],
        )
        result.append(group)

    return sorted(
        result,
        key=lambda group: (
            str(group["source_org"]).casefold(),
            str(group["project"]).casefold(),
            int(group["work_item_id"]),
            group["window"],
            group["category"],
        ),
    )


def render_group(group, format_timestamp=None):
    format_timestamp = format_timestamp or str
    lines = [
        "Azure DevOps grouped update",
        f"Source: {group['source_org']}/{group['project']} "
        f"work item {group['work_item_id']}",
        f"Category: {_display_category(group['category'])}",
        f"Window: {group['window']}",
        "",
    ]

    comments = [
        payload for payload in group["payloads"]
        if payload.get("_category") == "engineering_comments"
        or "CommentText" in payload
    ]
    statuses = [
        payload for payload in group["payloads"]
        if "old_state" in payload and "state" in payload
    ]
    fields = [
        payload for payload in group["payloads"]
        if "fields" in payload
    ]
    attachments = [
        payload for payload in group["payloads"]
        if "url" in payload and "name" in payload
    ]

    if comments:
        lines.append("ADO Comments")
        for comment in comments:
            lines.append(
                f"- Created by: {comment.get('CommentCreatedBy', 'Unknown')}"
            )
            lines.append(
                f"  Date: {format_timestamp(comment.get('CommentCreatedDate'))}"
            )
            lines.append(str(comment.get("PlainText") or comment.get("CommentText") or ""))

    work_item_updates = (
        group["category"] == CATEGORY_WORK_ITEM_UPDATE
    )
    if work_item_updates:
        lines.append("Work item updates")

    if statuses:
        if not work_item_updates:
            lines.append("Status and assignment")
        for status in statuses:
            lines.append(
                f"- {status.get('old_state')} -> {status.get('state')} "
                f"(changed by {status.get('changed_by', 'Unknown')}, "
                f"{format_timestamp(status.get('changed_date'))})"
            )

    if fields:
        if not work_item_updates:
            lines.append("Field changes")
        latest_fields = {}
        for field_update in fields:
            for field_name, change in (field_update.get("fields", {}) or {}).items():
                latest_fields.setdefault(field_name, {
                    "old_value": change.get("old_value"),
                    "new_value": change.get("new_value"),
                })
                latest_fields[field_name]["new_value"] = change.get("new_value")
        for field_name, change in latest_fields.items():
            lines.append(
                f"- {field_name}: {change['old_value']} -> {change['new_value']}"
            )

    if attachments:
        lines.append("Attachments")
        for attachment in attachments:
            lines.append(
                f"- {attachment.get('name', 'attachment')}: "
                f"{attachment.get('url')}"
            )

    lines.append("")
    lines.append(group["marker"])
    return "\n".join(lines)


def render_group_adf(group, format_timestamp=None):
    format_timestamp = format_timestamp or str
    content = []
    metadata = [
        f"ADO work item: {group['work_item_id']}",
        f"Category: {_display_category(group['category'])}",
        f"Grouping window: {group['window']}",
    ]

    def heading(text):
        content.append({
            "type": "heading", "attrs": {"level": 4},
            "content": [{"type": "text", "text": text}],
        })

    comments = [p for p in group["payloads"] if "CommentText" in p]
    fields = [p for p in group["payloads"] if "fields" in p]
    statuses = [p for p in group["payloads"] if "old_state" in p and "state" in p]
    attachments = [p for p in group["payloads"] if "url" in p and "name" in p]

    if comments:
        heading("ADO Comments")
        for comment in comments:
            author = comment.get("CommentCreatedBy") or "Unknown"
            timestamp = format_timestamp(comment.get("CommentCreatedDate"))
            content.append({
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": author, "marks": [{"type": "strong"}]},
                    {"type": "text", "text": f" · {timestamp}",
                     "marks": [{"type": "textColor", "attrs": {"color": "#6B778C"}}]},
                ],
            })
            content.extend(ado_html_to_jira_adf_content(
                comment.get("CommentText") or comment.get("PlainText") or ""
            ))

    if fields:
        heading("Updated fields")
        latest_fields = {}
        for update in fields:
            for name, change in (update.get("fields") or {}).items():
                latest_fields.setdefault(name, {"old_value": change.get("old_value")})
                latest_fields[name]["new_value"] = change.get("new_value")
            metadata.append(
                f"Revision: {update.get('revision')} · Changed by: {update.get('changed_by', 'Unknown')}"
                f" · Changed: {format_timestamp(update.get('changed_date'))}"
            )
        items = []
        for name, change in latest_fields.items():
            label = format_ado_field_name(name) + ":"
            old = format_ado_field_value(change["old_value"], max_length=None)
            new = format_ado_field_value(change["new_value"], max_length=None)
            items.append({"type": "listItem", "content": [{
                "type": "paragraph", "content": [
                    {"type": "text", "text": label, "marks": [{"type": "strong"}]},
                    {"type": "text", "text": f" {old} → {new}"},
                ],
            }]})
        if items:
            content.append({"type": "bulletList", "content": items})

    if statuses:
        heading("Status changes")
        for status in statuses:
            old = format_ado_field_value(status.get("old_state"), max_length=None)
            new = format_ado_field_value(status.get("state"), max_length=None)
            content.append({"type": "paragraph", "content": [
                {"type": "text", "text": f"{old} → {new}"}
            ]})
            metadata.append(
                f"Revision: {status.get('revision')} · Changed by: {status.get('changed_by', 'Unknown')}"
                f" · Changed: {format_timestamp(status.get('changed_date'))}"
            )

    if attachments:
        heading("Attachments")
        for attachment in attachments:
            content.append({"type": "paragraph", "content": [
                jira_link_node(str(attachment.get("name") or "attachment"), attachment.get("url"))
            ]})

    return {"content": content, "metadata": metadata}
