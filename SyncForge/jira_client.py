import json
import re
import tempfile
import time
import warnings
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from PIL import Image, UnidentifiedImageError
from requests_toolbelt.multipart.encoder import MultipartEncoder

from models import RUNTIME
from transforms import (
    get_attachment_filename, get_jira_comment_text, jira_link_node, jira_text_nodes,
    normalize_ado_work_item_id,
)


def _jira_response_error_details(response):
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        details = {
            key: payload[key]
            for key in ("errorMessages", "errors")
            if key in payload
        }
        if details:
            return json.dumps(details, ensure_ascii=False, sort_keys=True)[:1500]

    response_text = getattr(response, "text", "")
    if isinstance(response_text, str):
        return " ".join(response_text.split())[:1500]
    return ""


def _raise_for_jira_response(response):
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        details = _jira_response_error_details(response)
        if not details:
            raise
        raise requests.HTTPError(
            f"{error}; Jira response details: {details}",
            response=response,
        ) from error


def _raise_for_jira_comment_response(response):
    _raise_for_jira_response(response)


def _post_with_rate_limit_retry(url, data_factory=None, **kwargs):
    for attempt in range(4):
        if data_factory:
            data = data_factory()
            kwargs["data"] = data
            kwargs["headers"] = {
                **kwargs.get("headers", {}),
                "Content-Type": data.content_type,
            }
        response = RUNTIME.session.post(url, **kwargs)
        if response.status_code != 429 or attempt == 3:
            return response
        retry_after = response.headers.get("Retry-After")
        response.close()
        try:
            delay = (
                min(max(float(retry_after), 0), 30)
                if retry_after
                else 0.5 * (2**attempt)
            )
        except (TypeError, ValueError):
            delay = 0.5 * (2**attempt)
        time.sleep(delay)


def get_attachment_size(attachment, pat):
    head_response = RUNTIME.session.head(
        attachment["url"],
        auth=("", pat),
        allow_redirects=not attachment.get("description_image", False),
        timeout=30,
    )
    try:
        if attachment.get("description_image") and 300 <= head_response.status_code < 400:
            raise RuntimeError("ADO image download redirected; manual review is required.")
        if head_response.status_code not in {401, 403, 405, 501}:
            head_response.raise_for_status()
            content_length = head_response.headers.get("Content-Length")
            if content_length:
                try:
                    return int(content_length)
                except (TypeError, ValueError):
                    return None
            return None
    finally:
        head_response.close()

    get_kwargs = {}
    if attachment.get("description_image"):
        get_kwargs["allow_redirects"] = False
    get_response = RUNTIME.session.get(
        attachment["url"],
        auth=("", pat),
        headers={"Range": "bytes=0-0"},
        stream=True,
        timeout=30,
        **get_kwargs,
    )
    try:
        if attachment.get("description_image") and 300 <= get_response.status_code < 400:
            raise RuntimeError("ADO image download redirected; manual review is required.")
        if get_response.status_code in {401, 403, 405, 501}:
            return None
        get_response.raise_for_status()
        content_range = get_response.headers.get("Content-Range")
        if content_range:
            total_marker = content_range.rsplit("/", 1)[-1]
            if total_marker.isdigit():
                return int(total_marker)
        content_length = get_response.headers.get("Content-Length")
        if content_length:
            try:
                return int(content_length)
            except (TypeError, ValueError):
                pass
        return None
    finally:
        get_response.close()


def get_jira_issue_data(issue_key, jira_api_token, include_comments=True):
    config = RUNTIME.config
    response = RUNTIME.session.get(
        f"{config.jira_base_url}/rest/api/3/issue/{issue_key}",
        params={"fields": "summary,attachment"},
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    fields = response.json().get("fields", {})
    summary = fields.get("summary", "")
    attachments = fields.get("attachment", [])
    if not include_comments:
        return summary, attachments, []

    comments = []
    start_at = 0
    max_results = 100
    while True:
        comment_response = RUNTIME.session.get(
            f"{config.jira_base_url}/rest/api/3/issue/{issue_key}/comment",
            params={"startAt": start_at, "maxResults": max_results},
            auth=(config.jira_email, jira_api_token),
            headers={"Accept": "application/json"},
            timeout=30,
        )
        comment_response.raise_for_status()
        comment_page = comment_response.json()
        page_comments = comment_page.get("comments", [])
        comments.extend(page_comments)
        start_at += len(page_comments)
        total = comment_page.get("total")
        if (
            not page_comments
            or comment_page.get("isLast") is True
            or (total is not None and start_at >= int(total))
            or (total is None and len(page_comments) < max_results)
        ):
            break
    return (
        summary,
        attachments,
        comments,
    )


def get_jira_project_issue_types(project_key, jira_api_token):
    config = RUNTIME.config
    project_response = RUNTIME.session.get(
        f"{config.jira_base_url}/rest/api/3/project/{quote(project_key, safe='')}",
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    project_response.raise_for_status()
    project_id = project_response.json().get("id")
    if not project_id:
        raise RuntimeError(f"Jira did not return an ID for project {project_key}.")

    response = RUNTIME.session.get(
        f"{config.jira_base_url}/rest/api/3/issuetype/project",
        params={"projectId": project_id},
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    issue_types = response.json()
    if not isinstance(issue_types, list):
        raise RuntimeError(
            f"Jira returned an invalid issue-type list for project {project_key}."
        )
    return issue_types


def get_jira_issue_create_field_metadata(
    project_key, issue_type_id, jira_api_token
):
    config = RUNTIME.config
    fields = []
    seen_ids = set()
    start_at = 0
    while True:
        has_more = None
        response = RUNTIME.session.get(
            f"{config.jira_base_url}/rest/api/3/issue/createmeta/"
            f"{quote(project_key, safe='')}/issuetypes/{quote(str(issue_type_id), safe='')}",
            params={"startAt": start_at, "maxResults": 100},
            auth=(config.jira_email, jira_api_token),
            headers={"Accept": "application/json"},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, list):
            page_fields = payload
            is_last = True
            total = len(page_fields)
        elif isinstance(payload, dict) and isinstance(payload.get("values"), list):
            page_fields = payload["values"]
            is_last = payload.get("isLast") is True
            has_more = payload.get("isLast") is False
            total = payload.get("total")
        elif isinstance(payload, dict) and isinstance(payload.get("fields"), list):
            page_fields = payload["fields"]
            is_last = payload.get("isLast") is True
            has_more = payload.get("isLast") is False
            total = payload.get("total")
        elif isinstance(payload, dict) and isinstance(payload.get("fields"), dict):
            if not all(isinstance(field_details, dict) for field_details in payload["fields"].values()):
                raise RuntimeError(f"Jira returned invalid create-field metadata for {project_key}.")
            return [
                {"fieldId": field_id, **field_details}
                for field_id, field_details in payload["fields"].items()
            ]
        else:
            raise RuntimeError(
                f"Jira returned invalid create-field metadata for {project_key}."
            )

        if not page_fields and (has_more or (not is_last and total is not None and start_at < int(total))):
            raise RuntimeError(f"Jira returned incomplete create-field metadata for {project_key}.")
        for field in page_fields:
            field_id = (field.get("fieldId") or field.get("id") or field.get("key")) if isinstance(field, dict) else None
            if not isinstance(field_id, str) or not field_id or field_id in seen_ids:
                raise RuntimeError(f"Jira returned invalid or repeated create-field metadata for {project_key}.")
            seen_ids.add(field_id)
        fields.extend(page_fields)
        start_at += len(page_fields)
        if (
            not page_fields
            or is_last
            or (not has_more and total is not None and start_at >= int(total))
            or (total is None and not has_more and len(page_fields) < 100)
        ):
            return fields


def find_jira_issues_by_label(project_key, label, jira_api_token):
    config = RUNTIME.config
    response = RUNTIME.session.get(
        f"{config.jira_base_url}/rest/api/3/search/jql",
        params={
            "jql": f'project = "{project_key}" AND labels = "{label}"',
            "maxResults": 2,
            "fields": "key",
        },
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    issues = response.json().get("issues", [])
    return [issue["key"] for issue in issues if issue.get("key")]


def _contains_authoritative_reference(value, source, work_item_id):
    if isinstance(value, str):
        for match in re.finditer(r"https?://[^\s<>\"']+", value, re.IGNORECASE):
            candidate = urlsplit(match.group(0).rstrip(".,;:!?)]}"))
            parent, separator, item_id = candidate.path.rstrip("/").rpartition("/")
            if (
                separator and candidate.scheme.casefold() == source.scheme.casefold()
                and candidate.netloc.casefold() == source.netloc.casefold()
                and parent.casefold() == source.path.rpartition("/")[0].casefold()
                and re.fullmatch(r"[0-9]+", item_id)
                and item_id.lstrip("0") == work_item_id
            ):
                return True
        return False
    if isinstance(value, dict):
        return any(
            _contains_authoritative_reference(child, source, work_item_id)
            for child in value.values()
        )
    if isinstance(value, list):
        return any(
            _contains_authoritative_reference(child, source, work_item_id)
            for child in value
        )
    return False


def find_jira_issues_by_authoritative_reference(
    project_key,
    durable_marker,
    source_url,
    jira_api_token,
):
    if not isinstance(project_key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", project_key):
        raise ValueError("Invalid Jira project key for duplicate verification.")
    marker_prefix, separator, marker_id = durable_marker.rpartition("-")
    source = urlsplit(source_url)
    if not separator or not marker_prefix or not source.scheme or not source.netloc:
        raise ValueError("Invalid ADO marker or source URL for duplicate verification.")
    work_item_id = normalize_ado_work_item_id(marker_id)
    if normalize_ado_work_item_id(source.path.rpartition("/")[2]) != work_item_id:
        raise ValueError("ADO marker and source URL identify different work items.")
    if RUNTIME.session is None:
        raise RuntimeError("Jira session is unavailable for duplicate verification.")

    marker_pattern = re.compile(re.escape(marker_prefix) + r"-([0-9]+)", re.IGNORECASE | re.ASCII)
    config = RUNTIME.config
    candidate_keys = set()
    seen_keys = set()
    seen_tokens = set()
    next_token = None
    for _ in range(10000):
        params = {
            "jql": f'project = "{project_key}" ORDER BY key ASC',
            "maxResults": 100,
            "fields": "key,labels,description",
        }
        if next_token is not None:
            params["nextPageToken"] = next_token
        response = RUNTIME.session.get(
            f"{config.jira_base_url}/rest/api/3/search/jql",
            params=params,
            auth=(config.jira_email, jira_api_token),
            headers={"Accept": "application/json"},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if (
            not isinstance(payload, dict) or not isinstance(payload.get("issues"), list)
            or not isinstance(payload.get("isLast"), bool)
            or payload.get("warningMessages") or payload.get("errorMessages")
        ):
            raise RuntimeError("Jira duplicate verification returned an incomplete pagination response.")
        for issue in payload["issues"]:
            if not isinstance(issue, dict):
                raise RuntimeError("Jira duplicate verification returned an invalid issue.")
            issue_key = issue.get("key")
            fields = issue.get("fields")
            if (
                not isinstance(issue_key, str)
                or not re.fullmatch(re.escape(project_key) + r"-[1-9][0-9]*", issue_key, re.IGNORECASE | re.ASCII)
                or issue_key.casefold() in seen_keys
                or not isinstance(fields, dict) or "description" not in fields
                or not isinstance(fields.get("labels"), list)
                or any(not isinstance(label, str) for label in fields["labels"])
                or not isinstance(fields["description"], (dict, list, str, type(None)))
            ):
                raise RuntimeError("Jira duplicate verification returned incomplete or repeated issue data.")
            seen_keys.add(issue_key.casefold())
            if any(
                match and match.group(1).lstrip("0") == work_item_id
                for match in (marker_pattern.fullmatch(label) for label in fields["labels"])
            ):
                candidate_keys.add(issue_key)
            elif _contains_authoritative_reference(fields["description"], source, work_item_id):
                candidate_keys.add(issue_key)
        if payload["isLast"]:
            if payload.get("nextPageToken"):
                raise RuntimeError("Jira duplicate verification returned inconsistent pagination.")
            return sorted(candidate_keys)
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
            raise RuntimeError("Jira duplicate verification returned incomplete pagination.")
        seen_tokens.add(next_token)
    raise RuntimeError("Jira duplicate verification exceeded its pagination limit.")


def create_jira_issue(
    project_key,
    issue_type_id,
    summary,
    description,
    label,
    jira_api_token,
    additional_fields=None,
):
    config = RUNTIME.config
    fields = {
        "project": {"key": project_key},
        "issuetype": {"id": str(issue_type_id)},
        "summary": summary,
        "description": description,
        "labels": [label],
    }
    fields.update(additional_fields or {})
    response = RUNTIME.session.post(
        f"{config.jira_base_url}/rest/api/3/issue",
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json={
            "fields": fields
        },
        timeout=30,
    )
    _raise_for_jira_response(response)
    issue_key = response.json().get("key")
    if not issue_key:
        raise RuntimeError("Jira created an issue but did not return its issue key.")
    return issue_key


def _find_new_jira_attachment(
    issue_key, filename, jira_api_token, known_attachment_ids
):
    _, attachments, _ = get_jira_issue_data(
        issue_key, jira_api_token, include_comments=False
    )
    existing = next(
        (
            attachment
            for attachment in attachments
            if attachment.get("filename") == filename
            and attachment.get("id") not in known_attachment_ids
        ),
        None,
    )
    return {**existing, "_reconciled": True} if existing else None


def upload_jira_attachment(
    issue_key, attachment, pat, jira_api_token, known_attachment_ids, *,
    before_description_image_upload=None,
):
    config = RUNTIME.config
    filename = get_attachment_filename(attachment)

    temporary_path = None
    try:
        request_options = {}
        if attachment.get("description_image"):
            request_options["allow_redirects"] = False
        with RUNTIME.session.get(
            attachment["url"],
            auth=("", pat),
            stream=True,
            timeout=30,
            **request_options,
        ) as response:
            if attachment.get("description_image") and 300 <= response.status_code < 400:
                raise RuntimeError("ADO image download redirected; manual review is required.")
            response.raise_for_status()
            content_type = response.headers.get(
                "Content-Type", "application/octet-stream"
            )
            filename = get_attachment_filename(
                attachment,
                content_disposition=response.headers.get("Content-Disposition"),
                content_type=content_type,
            )
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > config.max_attachment_bytes:
                message = (
                    f"Stored link for oversized attachment: {filename} "
                    f"(limit {config.max_attachment_bytes // (1024 * 1024)} MB)"
                )
                return None, message, {"filename": filename, "url": attachment["url"]}

            with tempfile.NamedTemporaryFile(delete=False) as temporary_file:
                temporary_path = temporary_file.name
                total_bytes = 0
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > config.max_attachment_bytes:
                        message = (
                            f"Stored link for oversized attachment: {filename} "
                            f"(limit {config.max_attachment_bytes // (1024 * 1024)} MB)"
                        )
                        return None, message, {
                            "filename": filename,
                            "url": attachment["url"],
                        }
                    temporary_file.write(chunk)
        if attachment.get("description_image"):
            content_type, extension = _validate_description_image(temporary_path, content_type)
            if Path(filename).suffix.lower() not in extension:
                filename = str(Path(filename).with_suffix(extension[0]))
        with open(temporary_path, "rb") as attachment_file:
            if attachment.get("description_image"):
                if before_description_image_upload is None:
                    raise RuntimeError("Description image upload requires a durable claim.")
                before_description_image_upload(filename)
                encoder = MultipartEncoder(
                    fields={"file": (filename, attachment_file, content_type)}
                )
                upload_response = RUNTIME.session.post(
                    f"{config.jira_base_url}/rest/api/3/issue/{issue_key}/attachments",
                    data=encoder,
                    auth=(config.jira_email, jira_api_token),
                    headers={
                        "X-Atlassian-Token": "no-check",
                        "Content-Type": encoder.content_type,
                    },
                    timeout=30,
                )
                upload_response.raise_for_status()
                uploaded_attachment = upload_response.json()[0]
                known_attachment_ids.add(uploaded_attachment.get("id"))
                return uploaded_attachment, f"Uploaded attachment: {filename}", None
            for attempt in range(4):
                def create_encoder():
                    attachment_file.seek(0)
                    return MultipartEncoder(
                        fields={"file": (filename, attachment_file, content_type)}
                    )

                try:
                    upload_response = _post_with_rate_limit_retry(
                        f"{config.jira_base_url}/rest/api/3/issue/{issue_key}/attachments",
                        data_factory=create_encoder,
                        auth=(config.jira_email, jira_api_token),
                        headers={"X-Atlassian-Token": "no-check"},
                        timeout=30,
                    )
                    if 500 <= upload_response.status_code < 600:
                        upload_response.close()
                        time.sleep(min(0.5 * (2**attempt), 8))
                        existing = _find_new_jira_attachment(
                            issue_key,
                            filename,
                            jira_api_token,
                            known_attachment_ids,
                        )
                        if existing:
                            known_attachment_ids.add(existing.get("id"))
                            return (
                                existing,
                                f"Reconciled existing Jira attachment: {filename}",
                                None,
                            )
                        if attempt == 3:
                            upload_response.raise_for_status()
                        continue
                    upload_response.raise_for_status()
                    uploaded_attachment = upload_response.json()[0]
                    break
                except requests.RequestException as error:
                    response = error.response
                    if response is not None and response.status_code < 500:
                        raise
                    time.sleep(min(0.5 * (2**attempt), 8))
                    try:
                        existing = _find_new_jira_attachment(
                            issue_key,
                            filename,
                            jira_api_token,
                            known_attachment_ids,
                        )
                    except requests.RequestException:
                        raise error
                    if existing:
                        known_attachment_ids.add(existing.get("id"))
                        return (
                            existing,
                            f"Reconciled existing Jira attachment: {filename}",
                            None,
                        )
                    if attempt == 3:
                        raise
            else:
                raise RuntimeError(f"Attachment upload did not complete: {filename}")
        known_attachment_ids.add(uploaded_attachment.get("id"))
        return uploaded_attachment, f"Uploaded attachment: {filename}", None
    finally:
        if temporary_path:
            Path(temporary_path).unlink(missing_ok=True)


def _validate_description_image(path, content_type):
    formats = {
        "PNG": ("image/png", (".png",)),
        "JPEG": ("image/jpeg", (".jpg", ".jpeg")),
        "GIF": ("image/gif", (".gif",)),
        "WEBP": ("image/webp", (".webp",)),
    }
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                actual_format = image.format
                if image.width * image.height > 25_000_000:
                    raise ValueError("ADO description image exceeds the 25 million pixel safety limit.")
                image.verify()
            with Image.open(path) as image:
                image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as error:
        raise ValueError("ADO description image is invalid or too large to decode.") from error
    if actual_format not in formats:
        raise ValueError("ADO description image format is not supported.")
    expected_type, extensions = formats[actual_format]
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type not in {expected_type, "application/octet-stream"}:
        raise ValueError("ADO description image type does not match its contents.")
    return expected_type, extensions


def add_jira_comment(
    issue_key,
    comment_header,
    comment_body,
    attachment_links,
    jira_api_token,
    sync_marker=None,
    source_url=None,
    display_title=None,
):
    config = RUNTIME.config
    header_title, separator, header_details = comment_header.partition("\n")
    content = []
    if display_title or header_title:
        content.append(
            {
                "type": "heading",
                "attrs": {"level": 3},
                "content": jira_text_nodes(display_title or header_title),
            }
        )
    metadata = []
    if separator and header_details:
        details = [line for line in header_details.splitlines() if line.strip()]
        if header_title == "Azure DevOps comment":
            author = next(
                (line.partition(": ")[2] for line in details
                 if line.startswith("Created by: ")),
                "Unknown",
            )
            timestamp = next(
                (line.partition(": ")[2] for line in details
                 if line.startswith("Created: ")),
                "Unknown",
            )
            content.append({
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": author, "marks": [{"type": "strong"}]},
                    {"type": "text", "text": f" · {timestamp}",
                     "marks": [{"type": "textColor", "attrs": {"color": "#6B778C"}}]},
                ],
            })
        else:
            metadata.extend(details)
    if isinstance(comment_body, dict):
        content.extend(comment_body["content"])
        metadata.extend(comment_body.get("metadata", []))
    elif comment_body:
        body_lines = comment_body.splitlines()
        metadata_labels = ("Changed by:", "Changed:", "Created by:", "Created:")
        metadata_lines = [
            line for line in body_lines
            if line.startswith(metadata_labels)
        ]
        body_lines = [
            line for line in body_lines
            if not line.startswith(metadata_labels)
        ]

        updated_fields_index = next(
            (
                index
                for index, line in enumerate(body_lines)
                if line.strip().casefold() == "updated fields:"
            ),
            None,
        )
        if updated_fields_index is not None:
            intro_lines = [line for line in body_lines[:updated_fields_index] if line.strip()]
            for intro in intro_lines:
                content.append(
                    {"type": "paragraph", "content": jira_text_nodes(intro)}
                )
            content.append(
                {
                    "type": "heading",
                    "attrs": {"level": 4},
                    "content": [{"type": "text", "text": "Updated fields"}],
                }
            )
            bullets = []
            for field_line in body_lines[updated_fields_index + 1:]:
                if not field_line.strip():
                    continue
                field_name, separator_text, change = field_line.partition(": ")
                item_content = []
                if separator_text:
                    item_content.append(
                        {
                            "type": "text",
                            "text": f"{field_name}:",
                            "marks": [{"type": "strong"}],
                        }
                    )
                    item_content.append({"type": "text", "text": f" {change}"})
                else:
                    item_content.append({"type": "text", "text": field_line})
                bullets.append(
                    {
                        "type": "listItem",
                        "content": [
                            {"type": "paragraph", "content": item_content}
                        ],
                    }
                )
            if bullets:
                content.append({"type": "bulletList", "content": bullets})
        else:
            body_text = "\n".join(body_lines).strip()
            if body_text:
                content.append(
                    {
                        "type": "paragraph",
                        "content": jira_text_nodes(body_text),
                    }
                )

        metadata.extend(line for line in metadata_lines if line.strip())
    if attachment_links:
        content.append(
            {
                "type": "heading",
                "attrs": {"level": 4},
                "content": [{"type": "text", "text": "Attachments:"}],
            }
        )
    for attachment in attachment_links:
        content.append({
            "type": "paragraph",
            "content": [jira_link_node(attachment["filename"], attachment["url"])],
        })
    if source_url:
        work_item_id = source_url.rstrip("/").rsplit("/", 1)[-1]
        label = f"View ADO Work Item {work_item_id}" if work_item_id.isdigit() else "View ADO work item"
        content.append({
            "type": "paragraph",
            "content": [jira_link_node(label, source_url)],
        })
    if metadata:
        content.append({
            "type": "paragraph",
            "content": [{
                "type": "text", "text": " · ".join(metadata),
                "marks": [{"type": "textColor", "attrs": {"color": "#6B778C"}}],
            }],
        })
    if sync_marker:
        content.append({
            "type": "paragraph",
            "content": [{
                "type": "text", "text": f"Sync reference: {sync_marker.strip('[]')}",
                "marks": [{"type": "textColor", "attrs": {"color": "#6B778C"}}],
            }],
        })
    response = _post_with_rate_limit_retry(
        f"{config.jira_base_url}/rest/api/3/issue/{issue_key}/comment",
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json={
            "body": {"type": "doc", "version": 1, "content": content},
            "properties": [
                {"key": "sd.public.comment", "value": {"internal": True}}
            ],
        },
        timeout=30,
    )
    _raise_for_jira_comment_response(response)
    return response.json()


def add_jira_comment_attachments(
    issue_key, jira_comment, attachment_links, jira_api_token
):
    config = RUNTIME.config
    body = jira_comment.get("body", {})
    if not isinstance(body, dict):
        return False

    existing_text = get_jira_comment_text(body)
    missing_attachments = [
        attachment
        for attachment in attachment_links
        if attachment["filename"] not in existing_text
    ]
    if not missing_attachments:
        return False

    updated_body = dict(body)
    content = list(body.get("content", []))
    if "Attachments:" not in existing_text:
        content.append(
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Attachments:"}],
            }
        )
    for attachment in missing_attachments:
        content.append(
            {
                "type": "paragraph",
                "content": [
                    jira_link_node(attachment["filename"], attachment["url"])
                ],
            }
        )
    updated_body["content"] = content

    response = RUNTIME.session.put(
        f"{config.jira_base_url}/rest/api/3/issue/{issue_key}/comment/{jira_comment['id']}",
        auth=(config.jira_email, jira_api_token),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json={"body": updated_body},
        timeout=30,
    )
    response.raise_for_status()
    return True