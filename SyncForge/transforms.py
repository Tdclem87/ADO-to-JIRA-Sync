import json
import mimetypes
import os
import re
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import parse_qs, parse_qsl, unquote, urljoin, urlparse

from redaction import redact_text


def normalize_ado_work_item_id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("ADO work item ID must be a positive integer.")
    value = str(value).strip()
    if not value.isascii() or not value.isdigit() or int(value) < 1:
        raise ValueError("ADO work item ID must be a positive integer.")
    return str(int(value))


def safe_link_url(value):
    """Return a URL only when it is safe to expose as a hyperlink."""
    if not isinstance(value, str) or not value or "\\" in value or any(
        ord(char) <= 32 or ord(char) == 127 for char in unquote(value)
    ):
        return None
    if redact_text(unquote(value)) != unquote(value):
        return None
    try:
        parsed = urlparse(value)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None and not 0 < parsed.port < 65536
        ):
            return None
        sensitive = ("token", "password", "passwd", "secret", "auth", "signature", "sig", "key", "credential")
        if any(
            any(part in name.casefold() for part in sensitive)
            for name, _ in parse_qsl(
                parsed.query + "&" + parsed.fragment, keep_blank_values=True
            )
        ):
            return None
    except ValueError:
        return None
    return value


def jira_link_node(label, url):
    node = {"type": "text", "text": label}
    safe_url = safe_link_url(url)
    if safe_url:
        node["marks"] = [{"type": "link", "attrs": {"href": safe_url}}]
    return node


class CommentTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append("\n")

    def plain_text(self):
        text = "".join(self.parts)
        lines = (line.strip() for line in text.splitlines())
        return "\n".join(line for line in lines if line)


class JiraDescriptionParser(HTMLParser):
    VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "children": []}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1]["children"].append(
            {"tag": tag, "attrs": dict(attrs), "children": []}
        )

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index]["tag"] == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1]["children"].append(data)


_JIRA_BLOCK_TAGS = {
    "blockquote",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "ol",
    "p",
    "pre",
    "table",
    "tr",
    "ul",
}
_JIRA_MARKDOWN_EMPHASIS = re.compile(
    r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|\*\*[^*]+\*\*|\*[^*]+\*"
)


def _jira_adf_text_nodes(text, marks):
    text = re.sub(r"\s+", " ", text)
    if not text:
        return []

    nodes = []
    position = 0
    for match in _JIRA_MARKDOWN_EMPHASIS.finditer(text):
        if match.start() > position:
            nodes.append(
                _jira_adf_text_node(text[position:match.start()], marks)
            )
        matched_text = match.group()
        if match.group(1):
            node = jira_link_node(match.group(1), match.group(2))
            if any(mark["type"] == "link" for mark in marks):
                node.pop("marks", None)
            node_marks = list(marks) + node.get("marks", [])
            if node_marks:
                node["marks"] = node_marks
            nodes.append(node)
            position = match.end()
            continue
        if matched_text.startswith("**"):
            content = matched_text[2:-2]
            mark = {"type": "strong"}
        else:
            content = matched_text[1:-1]
            mark = {"type": "em"}
        matched_marks = list(marks)
        if mark not in matched_marks:
            matched_marks.append(mark)
        nodes.append(_jira_adf_text_node(content, matched_marks))
        position = match.end()
    if position < len(text):
        nodes.append(_jira_adf_text_node(text[position:], marks))
    return [node for node in nodes if node["text"]]


def _jira_adf_text_node(text, marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = marks
    return node


def _jira_adf_inline_content(children, marks=None, trim=True):
    marks = list(marks or [])
    content = []
    mark_types = {
        "b": "strong",
        "strong": "strong",
        "i": "em",
        "em": "em",
        "u": "underline",
        "del": "strike",
        "s": "strike",
        "strike": "strike",
        "code": "code",
    }
    for child in children:
        if isinstance(child, str):
            content.extend(_jira_adf_text_nodes(child, marks))
            continue

        tag = child["tag"]
        if tag == "br":
            content.append({"type": "hardBreak"})
            continue
        if tag == "img":
            content.extend(
                _jira_adf_text_nodes(child["attrs"].get("alt", ""), marks)
            )
            continue

        child_marks = list(marks)
        mark_type = mark_types.get(tag)
        if mark_type:
            mark = {"type": mark_type}
            if mark not in child_marks:
                child_marks.append(mark)
        elif tag == "a" and safe_link_url(child["attrs"].get("href")):
            child_marks = [mark for mark in child_marks if mark["type"] != "link"]
            child_marks.append(
                {"type": "link", "attrs": {"href": child["attrs"]["href"]}}
            )
        content.extend(_jira_adf_inline_content(child["children"], child_marks, trim=False))

    if trim and content and content[0]["type"] == "text":
        content[0]["text"] = content[0]["text"].lstrip()
    if trim and content and content[-1]["type"] == "text":
        content[-1]["text"] = content[-1]["text"].rstrip()
    return [node for node in content if node["type"] != "text" or node["text"]]


def _jira_adf_blocks(children):
    blocks = []
    inline_children = []

    def flush_inline():
        inline_content = _jira_adf_inline_content(inline_children)
        if inline_content:
            blocks.append({"type": "paragraph", "content": inline_content})
        inline_children.clear()

    for child in children:
        if isinstance(child, str):
            if child.strip():
                inline_children.append(child)
            continue
        if child["tag"] in _JIRA_BLOCK_TAGS:
            flush_inline()
            blocks.extend(_jira_adf_node_blocks(child))
        else:
            inline_children.append(child)
    flush_inline()
    return blocks


def _jira_adf_node_blocks(node):
    tag = node["tag"]
    children = node["children"]
    if tag in {"ul", "ol"}:
        items = []
        for child in children:
            if isinstance(child, str):
                if child.strip():
                    item_blocks = _jira_adf_blocks([child])
                    items.append({"type": "listItem", "content": item_blocks})
            elif child["tag"] == "li":
                item_blocks = _jira_adf_blocks(child["children"])
                if item_blocks:
                    items.append({"type": "listItem", "content": item_blocks})
        if items:
            list_type = "bulletList" if tag == "ul" else "orderedList"
            return [{"type": list_type, "content": items}]
        return []
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        content = _jira_adf_inline_content(children)
        if content:
            return [
                {
                    "type": "heading",
                    "attrs": {"level": int(tag[1])},
                    "content": content,
                }
            ]
        return []
    if tag == "blockquote":
        blocks = _jira_adf_blocks(children)
        return [{"type": "blockquote", "content": blocks}] if blocks else []
    if tag == "pre":
        text = "".join(_jira_adf_plain_text(child) for child in children)
        return [{"type": "codeBlock", "content": [{"type": "text", "text": text}]}] if text else []

    if tag in {"p", "div"} and not any(
        not isinstance(child, str) and child["tag"] in _JIRA_BLOCK_TAGS
        for child in children
    ):
        content = _jira_adf_inline_content(children)
        return [{"type": "paragraph", "content": content}] if content else []
    return _jira_adf_blocks(children)


def _jira_adf_plain_text(node):
    if isinstance(node, str):
        return node
    return "".join(_jira_adf_plain_text(child) for child in node["children"])


def ado_html_to_jira_adf_content(value, *, image_organization_url=None):
    text = str(value or "")
    if not text.strip():
        return []
    if not re.search(r"</?[A-Za-z][^>]*>", text):
        return [
            {"type": "paragraph", "content": _jira_adf_inline_content([line])}
            for line in text.splitlines()
            if line.strip()
        ]

    parser = JiraDescriptionParser()
    parser.feed(text)
    parser.close()
    if image_organization_url:
        image_number = 0

        def link_images(node):
            nonlocal image_number
            for index, child in enumerate(node["children"]):
                if isinstance(child, str):
                    continue
                if child["tag"] != "img":
                    link_images(child)
                    continue
                image_number += 1
                attrs = child["attrs"]
                source = attrs.get("src") or attrs.get("data-src") or attrs.get("data-original")
                if source and ado_image_attachment_identity(source, image_organization_url):
                    source_url = urljoin(image_organization_url.rstrip("/") + "/", source)
                    url = urlparse(source_url)._replace(query="", fragment="").geturl()
                    if safe_link_url(url):
                        name = get_attachment_filename({
                            "url": source_url, "name": attrs.get("alt") or "Image",
                        })
                        node["children"][index] = {
                            "tag": "a", "attrs": {"href": url},
                            "children": [f"[ADO image {image_number}: {name}]"],
                        }
                        continue
                node["children"][index] = f"[Image {image_number} unavailable: unsupported source]"

        link_images(parser.root)
    return _jira_adf_blocks(parser.root["children"])


class AttachmentLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls = {}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "img":
            image_url = (
                attributes.get("src")
                or attributes.get("data-src")
                or attributes.get("data-original")
            )
            if image_url:
                self.urls.setdefault(
                    image_url,
                    attributes.get("alt") or "screenshot.png",
                )
        elif tag == "a" and attributes.get("href"):
            self.urls.setdefault(attributes["href"], None)


def ado_image_attachment_identity(url, organization_url):
    """Identify an attachment only within the configured HTTPS ADO organization."""
    try:
        base = urlparse(organization_url)
        candidate = urlparse(urljoin(organization_url.rstrip("/") + "/", url))
        if (
            base.scheme.lower() != "https"
            or candidate.scheme.lower() != "https"
            or candidate.hostname != base.hostname
            or candidate.port != base.port
            or candidate.username is not None
            or candidate.password is not None
            or candidate.fragment
            or "\\" in candidate.geturl()
            or any(ord(char) < 32 or ord(char) == 127 for char in unquote(candidate.geturl()))
            or re.search(r"%2f|%5c", candidate.path, re.IGNORECASE)
        ):
            return None
        if any(key.casefold() not in {"filename", "api-version"}
               for key, _ in parse_qsl(candidate.query, keep_blank_values=True)):
            return None
        path = unquote(candidate.path)
        base_path = unquote(base.path).rstrip("/")
        if any(part in {".", ".."} for part in path.split("/")):
            return None
        if not path.casefold().startswith(base_path.casefold() + "/"):
            return None
        suffix = path[len(base_path):]
        if not re.fullmatch(
            r"/(?:[^/]+/)?_apis/wit/attachments/"
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            suffix, re.IGNORECASE,
        ):
            return None
        return (candidate.hostname.casefold(), candidate.port, path.casefold())
    except (TypeError, ValueError):
        return None


def get_description_image_attachments(description, organization_url):
    class ImageParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.images = []

        def handle_starttag(self, tag, attrs):
            if tag.lower() == "img":
                self.images.append(dict(attrs))

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

    parser = ImageParser()
    parser.feed(str(description or ""))
    parser.close()
    images = []
    seen = set()
    unsupported = 0
    for image in parser.images:
        source = image.get("src") or image.get("data-src") or image.get("data-original")
        identity = ado_image_attachment_identity(source, organization_url) if source else None
        if identity is None:
            unsupported += 1
            continue
        if identity not in seen:
            seen.add(identity)
            source_url = urljoin(organization_url.rstrip("/") + "/", source)
            images.append({
                "url": urlparse(source_url)._replace(query="", fragment="").geturl(),
                "name": get_attachment_filename({
                    "url": source_url, "name": image.get("alt") or "Image",
                }),
            })
    return images, unsupported


def _html_entity_decode(text):
    """Decode common HTML entities to their plain text equivalents."""
    entities = {
        "&nbsp;": " ",
        "&amp;": "&",
        "&quot;": '"',
        "&#39;": "'",
        "&lt;": "<",
        "&gt;": ">",
        "&deg;": "°",
        "&ordm;": "º",
        "&raquo;": "»",
        "&laquo;": "«",
        "&mdash;": "—",
        "&ndash;": "–",
        "&hellip;": "...",
        "&bull;": "•",
        "&hellip;": "...",
    }
    for entity, char in entities.items():
        text = text.replace(entity, char)
    return text


def _strip_html_tags(text):
    """Remove all remaining HTML tags while preserving content.

    This is a fallback for any tags not handled by the CommentTextParser.
    """
    # Remove HTML comments
    text = re.sub(r"<!--.*?-->", "", text)
    # Remove all remaining angle-bracket tags (preserving content)
    # This regex matches <tag>...</tag> or <tag/> and keeps the inner text
    while re.search(r"<[^>]+>", text):
        text = re.sub(r"<[^>]+>", "", text)
    return text


def remove_html_formatting(comment_text):
    """Convert HTML field values to readable plain text.

    Handles:
    - HTML entities (&nbsp; -> space, &amp; -> &, etc.)
    - Specific tags: <br>, <p>, <div>, <li> -> newlines
    - Nested structures
    - Malformed HTML safely
    - Existing plain-text descriptions remain unchanged
    """
    if not comment_text:
        return ""

    text = _html_entity_decode(comment_text)

    # Use the existing parser for structured handling
    parser = CommentTextParser()
    parser.feed(text)
    parser.close()
    text = parser.plain_text()

    # Fallback: strip any remaining HTML tags
    if re.search(r"<[^>]+>", text):
        text = _strip_html_tags(text)

    # Normalize whitespace: multiple newlines to single, strip lines
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    text = "\n".join(lines)

    return text if text.strip() else ""


def format_ado_field_value(value):
    if value is None:
        text = "(empty)"
    elif isinstance(value, dict):
        text = (
            value.get("displayName")
            or value.get("uniqueName")
            or value.get("name")
            or json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
    elif isinstance(value, list):
        text = ", ".join(format_ado_field_value(item) for item in value)
    elif isinstance(value, str):
        text = remove_html_formatting(value)
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    else:
        text = str(value)

    if len(text) > 500:
        return text[:497] + "..."

    return text
    comment_text = comment_text or ""
    parser = AttachmentLinkParser()
    parser.feed(comment_text)
    parser.close()
    for match in re.finditer(r"!\[([^\]]*)\]\(\s*(<[^>]+>|[^)\s]+)", comment_text):
        url = match.group(2).strip("<>")
        parser.urls.setdefault(url, match.group(1) or "screenshot.png")

    attachments = []
    for url, name in parser.urls.items():
        parsed_url = urlparse(url)
        if parsed_url.scheme and parsed_url.scheme not in {"http", "https"}:
            continue
        if "/attachments/" not in parsed_url.path.lower():
            continue
        if not parsed_url.scheme and not parsed_url.netloc:
            url = urljoin(organization_url.rstrip("/") + "/", url.lstrip("/"))
        elif not parsed_url.scheme:
            url = urljoin(organization_url, url)
        if urlparse(url).scheme in {"http", "https"}:
            attachments.append({"url": url, "name": name})
    return attachments


def get_comment_attachment_urls(comment_text, organization_url):
    comment_text = comment_text or ""
    parser = AttachmentLinkParser()
    parser.feed(comment_text)
    parser.close()
    for match in re.finditer(
        r"!\[([^\]]*)\]\(\s*(<[^>]+>|[^)\s]+)\s*\)",
        comment_text,
    ):
        url = match.group(2).strip("<>")
        parser.urls.setdefault(
            url,
            match.group(1) or "screenshot.png"
        )

    attachments = []
    for url, name in parser.urls.items():

        parsed_url = urlparse(url)
        if parsed_url.scheme and parsed_url.scheme not in {"http", "https"}:
            continue
        if "/attachments/" not in parsed_url.path.lower():
            continue
        if not parsed_url.scheme and not parsed_url.netloc:
            url = urljoin(organization_url.rstrip("/") + "/", url.lstrip("/"))
        elif not parsed_url.scheme:
            url = urljoin(organization_url, url)
        if urlparse(url).scheme in {"http", "https"}:
            if ado_image_attachment_identity(url, organization_url) is None:
                continue
            attachments.append({"url": url, "name": name})
    return attachments


def get_attachment_filename(
    attachment, content_disposition=None, content_type=None
):
    candidates = []
    if content_disposition:
        disposition = Message()
        disposition["Content-Disposition"] = content_disposition
        candidates.append(disposition.get_filename())

    query = parse_qs(urlparse(attachment["url"]).query)
    for key, values in query.items():
        if key.casefold() == "filename" and values:
            candidates.append(values[0])

    name = attachment.get("name")
    if name and name.strip().casefold() not in {"image", "attachment"}:
        candidates.append(name)

    candidates.append(unquote(os.path.basename(urlparse(attachment["url"]).path)))
    filename = ""
    for candidate in candidates:
        if not candidate:
            continue
        candidate = os.path.basename(str(candidate).replace("\\", "/").strip())
        if not candidate or candidate.casefold() in {"image", "attachment"}:
            continue
        if re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            candidate,
            re.IGNORECASE,
        ):
            continue
        filename = candidate
        break

    extension = None
    if content_type:
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/octet-stream":
            extension = mimetypes.guess_extension(media_type)
    if not filename:
        return f"attachment{extension or '.bin'}"
    if not os.path.splitext(filename)[1] and extension:
        return filename + extension
    return filename


def format_ado_timestamp(timestamp):
    if not timestamp:
        return "Unknown"
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        return parsed_timestamp.strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return timestamp


def comment_timestamp_sort_key(comment):
    timestamp = comment["CommentCreatedDate"]
    if not timestamp:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed_timestamp.tzinfo is None:
            parsed_timestamp = parsed_timestamp.replace(tzinfo=timezone.utc)
        return parsed_timestamp.astimezone(timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def get_comment_author(comment):
    created_by = comment.get("createdBy", {})
    return (
        created_by.get("displayName")
        or created_by.get("uniqueName")
        or created_by.get("id")
        or "Unknown"
    )


def format_ado_field_value(value, max_length=500):
    if value is None:
        text = "(empty)"
    elif isinstance(value, dict):
        text = (
            value.get("displayName")
            or value.get("uniqueName")
            or value.get("name")
            or json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
    elif isinstance(value, list):
        text = ", ".join(format_ado_field_value(item, max_length=None) for item in value)
    elif isinstance(value, str):
        text = remove_html_formatting(value)
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    else:
        text = str(value)

    if max_length is not None and len(text) > max_length:
        return text[:max_length - 3] + "..."
    return text


def format_ado_field_name(field_name):
    label = field_name.rsplit(".", 1)[-1].replace("_", " ")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", label)


def extract_ado_work_item_ids(summary):
    match = re.search(r"(?<!\d)\d{4,}(?!\d)", summary or "")
    if not match:
        raise ValueError(
            "No ADO work item number was found in the Jira issue summary."
        )
    return [match.group(0)]


def jira_text_nodes(text):
    return [{"type": "text", "text": text}] if text else []


def jira_body_contains_marker(body, marker):
    if isinstance(body, dict):
        return any(jira_body_contains_marker(value, marker) for value in body.values())
    if isinstance(body, list):
        return any(jira_body_contains_marker(value, marker) for value in body)
    return isinstance(body, str) and marker in body


def get_jira_comment_text(body):
    if isinstance(body, dict):
        if body.get("type") == "text":
            return body.get("text", "")
        return "".join(get_jira_comment_text(value) for value in body.values())
    if isinstance(body, list):
        return "".join(get_jira_comment_text(value) for value in body)
    return ""


def jira_comment_matching_text(header, body):
    title, separator, details = header.partition("\n")
    return title + (details if separator else "") + body


def comment_fingerprint(comment):
    return "\n".join(
        [
            comment["CommentCreatedBy"],
            comment["CommentCreatedDate"],
            comment["PlainText"],
        ]
    )