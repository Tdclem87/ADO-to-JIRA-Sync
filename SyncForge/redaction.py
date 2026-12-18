"""Conservative redaction for source content and locally persisted records."""

import html
import re
from html.parser import HTMLParser
from urllib.parse import unquote


REDACTED = "[REDACTED]"
_SENSITIVE_NAME = re.compile(
    r"(?i)(?:^|[._\s-])(?:password|passwd|pwd|passphrase|pin|secret|credential|"
    r"api[._\s-]?key|access[._\s-]?token|refresh[._\s-]?token|"
    r"token|authorization|bank[._\s-]?account|account[._\s-]?(?:number|no)|"
    r"routing[._\s-]?(?:number|no)|iban|credit[._\s-]?card|"
    r"card[._\s-]?(?:number|no)|cvv|ssn|social[._\s-]?security|"
    r"date[._\s-]?of[._\s-]?birth|dob|passport|driver(?:s|['\u2019]s)?[._\s-]?licen[cs]e|"
    r"(?:home|street|mailing|physical)[._\s-]?address|(?:full|customer|patient)[._\s-]?name)"
    r"(?:$|[._\s-])"
)
_LABELED = re.compile(
    r"(?i)\b(password|passwd|pwd|passphrase|secret|credentials?|api[\s_-]?key|"
    r"(?:access|refresh|bearer)[\s_-]?token|token|authorization|"
    r"(?:bank|financial)[\s_-]?account(?:[\s_-]?(?:number|no))?|"
    r"account(?:[\s_-]?(?:number|no))?|routing[\s_-]?(?:number|no)|"
    r"iban|(?:credit|debit|payment)[\s_-]?card(?:[\s_-]?(?:number|no))?|"
    r"card(?:[\s_-]?(?:number|no))?|cvv|ssn|social[\s_-]?security(?:[\s_-]?number)?|"
    r"date[\s_-]?of[\s_-]?birth|dob|passport(?:[\s_-]?(?:number|no))?|"
    r"driver(?:s|['\u2019]s)?[\s_-]?licen[cs]e(?:[\s_-]?(?:number|no))?|"
    r"(?:home|street|mailing|physical)[\s_-]?address|(?:full|customer|patient)[\s_-]?name)"
    r"(\s*[\"']?\s*(?:[:=#]|\bis\b|\bwas\b)\s*[\"']?)([^\r\n,;\"']+)"
)
_WHITESPACE_CREDENTIAL = re.compile(
    r"(?i)\b(password|passwd|pwd|passphrase|secret|credentials?|api[\s_-]?key|"
    r"(?:access|refresh)[\s_-]?token|token)"
    r"([ \t]+)(?!is\b|was\b|has\b|reset\b|expired\b|missing\b)"
    r"([^\[\s,;:\"'<>=]+)"
)
_WHITESPACE_ACCOUNT = re.compile(
    r"(?i)\b((?:bank|financial)[\s_-]+account(?:[\s_-]+(?:number|no))?|"
    r"account(?:[\s_-]+(?:number|no))?|routing[\s_-]+(?:number|no))"
    r"([ \t]+)(\d(?:[ -]?\d){3,33})(?!\d)"
)
_LABELED_PIN = re.compile(
    r"(?i)\b((?:payment[\s_-]?)?pin)"
    r"(\s*[\"']?\s*(?:[:=#]|\bis\b|\bwas\b)\s*[\"']?)"
    r"([^\[\s,;:\"'<>=]+)"
)
_WHITESPACE_PIN = re.compile(
    r"(?i)\b((?:payment[\s_-]+)?pin)([ \t]+)(\d{4,12})(?!\d)"
)
_KNOWN_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,255}|"
    r"github_pat_[A-Za-z0-9_]{20,255}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,})"
    r"(?![A-Za-z0-9_])"
)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])")
_SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
_PHONE = re.compile(r"(?<![\d-])(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}[A-Z0-9]{11,30}(?![A-Za-z0-9])", re.IGNORECASE)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_ATTACHMENT_URL = re.compile(r"(?i)https?://[^\s<>\"']*/attachments/[^\s<>\"']+")


def _luhn(number):
    digits = [int(char) for char in number if char.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    for index in range(len(digits) - 2, -1, -2):
        digits[index] *= 2
        if digits[index] > 9:
            digits[index] -= 9
    return sum(digits) % 10 == 0


def _iban(value):
    value = value.upper()
    remainder = 0
    for char in value[4:] + value[:4]:
        for digit in (str(ord(char) - 55) if char.isalpha() else char):
            remainder = (remainder * 10 + int(digit)) % 97
    return remainder == 1


def redact_text(value):
    text = str(value)
    text = _ATTACHMENT_URL.sub("[Attachment blocked: manual review required]", text)
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _BEARER.sub(REDACTED, text)
    text = _LABELED.sub(lambda match: match.group(1) + match.group(2) + REDACTED, text)
    text = _LABELED_PIN.sub(lambda match: match.group(1) + match.group(2) + REDACTED, text)
    text = _KNOWN_TOKENS.sub(REDACTED, text)
    text = _WHITESPACE_CREDENTIAL.sub(
        lambda match: match.group(1) + match.group(2) + REDACTED, text
    )
    text = _WHITESPACE_ACCOUNT.sub(
        lambda match: match.group(1) + match.group(2) + REDACTED, text
    )
    text = _WHITESPACE_PIN.sub(
        lambda match: match.group(1) + match.group(2) + REDACTED, text
    )
    text = _EMAIL.sub(REDACTED, text)
    text = _SSN.sub(REDACTED, text)
    text = _PHONE.sub(REDACTED, text)
    text = _IBAN.sub(lambda match: REDACTED if _iban(match.group()) else match.group(), text)
    text = _CARD.sub(lambda match: REDACTED if _luhn(match.group()) else match.group(), text)
    return text


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")
        elif tag == "img" or (
            tag == "a" and any(
                name == "href" and value and "/attachments/" in value.lower()
                for name, value in attrs
            )
        ):
            self.parts.append("[Attachment blocked: manual review required]")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")


def redact_content(value):
    if not isinstance(value, str):
        return value
    if not re.search(r"<\s*/?\s*[A-Za-z][^>]*>", value):
        decoded = unquote(html.unescape(value))
        safe = redact_text(decoded)
        return safe if safe != decoded else redact_text(value)
    parser = _PlainText()
    parser.feed(value)
    parser.close()
    plain = "".join(parser.parts)
    safe = redact_text(plain)
    if safe != plain or re.search(r"(?i)<\s*img\b|/attachments/", value):
        return html.escape(safe)
    cleaned = redact_text(value)
    decoded = unquote(html.unescape(cleaned))
    if redact_text(decoded) != decoded:
        return html.escape(safe)
    return cleaned


def _adf_text(value):
    if isinstance(value, dict):
        if value.get("type") == "text" and isinstance(value.get("text"), str):
            return value["text"]
        return "".join(_adf_text(item) for item in value.get("content", []))
    if isinstance(value, list):
        return "".join(_adf_text(item) for item in value)
    return ""


def redact_field(name, value):
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name))
    return redact_value(value, bool(_SENSITIVE_NAME.search(normalized)))


def redact_value(value, sensitive=False):
    if isinstance(value, dict):
        if value.get("type") == "doc" and isinstance(value.get("content"), list):
            text = _adf_text(value)
            safe = redact_text(text)
            if safe != text:
                return {
                    "type": "doc", "version": 1,
                    "content": [{"type": "paragraph", "content": [
                        {"type": "text", "text": safe}
                    ]}],
                }
        return {
            redact_text(str(key)): redact_value(
                item, sensitive or bool(_SENSITIVE_NAME.search(
                    re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key))
                ))
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item, sensitive) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, sensitive) for item in value)
    if sensitive and value is not None:
        return REDACTED
    if isinstance(value, str):
        return redact_content(value)
    return value
