import hashlib
import json
from datetime import datetime
from urllib.parse import quote

from models import RUNTIME
from redaction import redact_value
from transforms import format_ado_field_value
from network import call_with_retry


def list_ado_projects(organization_url, pat):
    names = []
    seen = set()
    continuation_token = None
    seen_tokens = set()
    while True:
        params = {"api-version": "7.1", "$top": 100}
        if continuation_token:
            params["continuationToken"] = continuation_token
        response = call_with_retry(
            RUNTIME.session.get,
            f"{organization_url.rstrip('/')}/_apis/projects",
            params=params,
            auth=("", pat),
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("value"), list):
            raise RuntimeError("Azure DevOps returned an invalid project list.")
        for project in payload["value"]:
            if not isinstance(project, dict) or not isinstance(project.get("name"), str) or not project["name"].strip():
                raise RuntimeError("Azure DevOps returned an invalid project name.")
            name = project["name"].strip()
            if name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)
        continuation_token = response.headers.get("x-ms-continuationtoken")
        if not continuation_token:
            break
        if continuation_token in seen_tokens:
            raise RuntimeError("Azure DevOps repeated a project continuation token.")
        seen_tokens.add(continuation_token)
    return sorted(names, key=str.casefold)


def list_ado_work_item_types(organization_url, project, pat):
    response = call_with_retry(
        RUNTIME.session.get,
        f"{organization_url.rstrip('/')}/{quote(project, safe='')}/_apis/wit/workitemtypes",
        params={"api-version": "7.1"},
        auth=("", pat),
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("value"), list):
        raise RuntimeError("Azure DevOps returned an invalid work-item type list.")
    names = []
    seen = set()
    for item in payload["value"]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise RuntimeError("Azure DevOps returned an invalid work-item type name.")
        name = item["name"].strip()
        if name.casefold() in seen:
            raise RuntimeError("Azure DevOps returned ambiguous work-item type names.")
        seen.add(name.casefold())
        names.append(name)
    return sorted(names, key=str.casefold)


def get_work_item_comments(work_item_tracking_client, work_item_id, pat, work_item=None):
    work_item = work_item or work_item_tracking_client.get_work_item(work_item_id)
    links = work_item._links.additional_properties
    comments_link = links.get("workItemComments", {}).get("href")

    if not comments_link:
        return []

    return _load_work_item_comments(comments_link, pat)


def get_work_item_comments_for_project(organization_url, project, work_item_id, pat):
    url = (
        f"{organization_url.rstrip('/')}/{quote(str(project), safe='')}"
        f"/_apis/wit/workItems/{work_item_id}/comments"
    )
    return _load_work_item_comments(url, pat, {"api-version": "7.1-preview.4"})


def _load_work_item_comments(url, pat, base_params=None):
    comments = []
    continuation_token = None
    seen_tokens = set()
    while True:
        params = {**(base_params or {}), "$top": 100}
        if continuation_token:
            params["continuationToken"] = continuation_token
        response = call_with_retry(
            RUNTIME.session.get,
            url,
            params=params,
            auth=("", pat),
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("comments"), list):
            raise RuntimeError("Azure DevOps returned an incomplete comments response.")
        comments.extend(payload["comments"])
        continuation_token = (
            response.headers.get("x-ms-continuationtoken") or payload.get("continuationToken")
        )
        if not continuation_token:
            total = payload.get("totalCount")
            if isinstance(total, int) and len(comments) < total:
                raise RuntimeError("Azure DevOps returned an incomplete comments list.")
            return comments
        if continuation_token in seen_tokens:
            raise RuntimeError("Azure DevOps repeated a comments continuation token.")
        seen_tokens.add(continuation_token)


def comment_fingerprints(comments):
    snapshots = {}
    for comment in comments:
        if not isinstance(comment, dict):
            raise ValueError("Azure DevOps returned an invalid comment.")
        comment_id = comment.get("id") or comment.get("commentId")
        if comment_id is None or "text" not in comment:
            raise ValueError("Azure DevOps returned a comment without an ID or text.")
        snapshot = {
            "id": str(comment_id),
            "text": comment["text"],
            "version": comment.get("version"),
            "modified": comment.get("modifiedDate"),
            "deleted": comment.get("isDeleted", False),
        }
        if snapshot["id"] in snapshots:
            raise ValueError("Azure DevOps returned a duplicate comment ID.")
        data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
        snapshots[snapshot["id"]] = hashlib.sha256(data.encode("utf-8")).hexdigest()
    return snapshots


def get_work_item_status(work_item, work_item_id):
    fields = getattr(work_item, "fields", {}) or {}
    changed_by = fields.get("System.ChangedBy") or "Unknown"
    if isinstance(changed_by, dict):
        changed_by = (
            changed_by.get("displayName")
            or changed_by.get("uniqueName")
            or changed_by.get("id")
            or "Unknown"
        )
    return {
        "work_item_id": work_item_id,
        "state": fields.get("System.State") or "Unknown",
        "changed_by": changed_by,
        "changed_date": fields.get("System.ChangedDate") or "Unknown",
    }


def get_work_item_field_update(organization_url, work_item_id, revision, pat):
    if not revision or int(revision) <= 1:
        return None

    response = RUNTIME.session.get(
        f"{organization_url}/_apis/wit/workItems/{work_item_id}/updates/{revision}",
        params={"api-version": "7.1"},
        auth=("", pat),
        timeout=30,
    )
    response.raise_for_status()
    update = response.json()
    state_change = None
    ignored_fields = {
        "System.AuthorizedAs",
        "System.AuthorizedDate",
        "System.ChangedBy",
        "System.ChangedDate",
        "System.CommentCount",
        "System.History",
        "System.PersonId",
        "System.Rev",
        "System.RevisedDate",
        "System.State",
        "System.StateChangeDate",
        "System.Watermark",
    }
    changed_fields = {}
    revision_fields = update.get("fields", {})
    state = revision_fields.get("System.State")
    if (
        isinstance(state, dict)
        and "oldValue" in state
        and "newValue" in state
        and state["oldValue"] != state["newValue"]
    ):
        state_change = {
            "old_value": state["oldValue"],
            "new_value": state["newValue"],
        }

    for field_name, change in revision_fields.items():
        if (
            field_name in ignored_fields
            or not isinstance(change, dict)
            or "oldValue" not in change
            or "newValue" not in change
            or change["oldValue"] == change["newValue"]
        ):
            continue
        old_display_value = format_ado_field_value(change["oldValue"])
        new_display_value = format_ado_field_value(change["newValue"])
        if old_display_value == new_display_value:
            continue
        changed_fields[field_name] = {
            "old_value": change["oldValue"],
            "new_value": change["newValue"],
        }

    if not changed_fields and not state_change:
        return None

    changed_by = update.get("revisedBy") or {}
    if isinstance(changed_by, dict):
        changed_by = (
            changed_by.get("displayName")
            or changed_by.get("uniqueName")
            or changed_by.get("id")
            or "Unknown"
        )
    changed_date_field = revision_fields.get("System.ChangedDate")
    source_changed_date = (
        changed_date_field.get("newValue")
        if isinstance(changed_date_field, dict)
        else None
    )
    changed_date = update.get("revisedDate") or "Unknown"
    open_ended_date = (
        isinstance(changed_date, str) and changed_date.startswith("9999-01-01T00:00:00")
    )
    if open_ended_date:
        changed_date = source_changed_date
        try:
            if not isinstance(changed_date, str) or "T" not in changed_date:
                raise ValueError("missing timestamp")
            parsed_date = datetime.fromisoformat(changed_date.replace("Z", "+00:00"))
            if parsed_date.year == 9999 or parsed_date.utcoffset() is None:
                raise ValueError("open-ended or timezone-free timestamp")
        except (OverflowError, ValueError) as error:
            raise RuntimeError(
                f"ADO work item {work_item_id} revision {revision} has an open-ended "
                "revisedDate but no valid source changed date; manual review is required."
            ) from error
    result = {
        "work_item_id": work_item_id,
        "revision": update.get("rev") or revision,
        "changed_by": changed_by,
        "changed_date": changed_date,
        "fields": changed_fields,
    }
    if isinstance(source_changed_date, str):
        result["source_changed_date"] = source_changed_date
    if open_ended_date:
        result["open_ended_revised_date"] = True
    if state_change:
        result["state_change"] = state_change
    return redact_value(result)


def get_work_item_attachments(organization_url, work_item_id, pat):
    response = RUNTIME.session.get(
        f"{organization_url}/_apis/wit/workitems/{work_item_id}",
        params={"$expand": "relations", "api-version": "7.1"},
        auth=("", pat),
        timeout=30,
    )
    response.raise_for_status()
    relations = response.json().get("relations", [])
    return [
        {
            "url": relation["url"],
            "name": relation.get("attributes", {}).get("name") or "attachment",
            "work_item_id": work_item_id,
        }
        for relation in relations
        if relation.get("rel") == "AttachedFile" and relation.get("url")
    ]