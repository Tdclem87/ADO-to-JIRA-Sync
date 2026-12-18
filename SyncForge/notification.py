import base64
import json
import logging
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from redaction import redact_text


OAUTH_SCOPE = "https://outlook.office.com/SMTP.Send"
RECOMMENDED_ACTION = (
    "Review the activity log and audit file, correct the failing prerequisite, "
    "and rerun only after confirming no duplicate Jira writes occurred."
)
FAILURE_SUMMARIES = {
    "Execution-lock conflict": "Another unattended run is active; review the execution lock.",
    "Authentication failure": "Authentication failed; review the audit and activity log.",
    "Incomplete discovery": "Queue discovery did not complete; review the audit and activity log.",
    "Configuration error": "Configuration prevented execution; review the activity log.",
    "Unrecoverable application exception": "The run failed; review the audit and activity log.",
    "Synchronization failure": "The run failed; review the audit and activity log.",
}


def redact_sensitive(text):
    if text is None:
        return ""
    return redact_text(text)


def validate_notification_config(configuration):
    if not isinstance(configuration, dict):
        raise ValueError("notifications must be an object.")
    enabled = configuration.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("notifications.enabled must be a boolean.")
    provider = configuration.get("provider", "microsoft365_smtp")
    if provider not in {"microsoft365_smtp", "power_automate_file"}:
        raise ValueError("notifications.provider must be 'microsoft365_smtp' or 'power_automate_file'.")
    failure_only = configuration.get("failure_only", True)
    if not isinstance(failure_only, bool):
        raise ValueError("notifications.failure_only must be a boolean.")
    if provider == "microsoft365_smtp":
        smtp = configuration.get("smtp", {})
        if not isinstance(smtp, dict):
            raise ValueError("notifications.smtp must be an object.")
        if smtp.get("port", 587) != 587:
            raise ValueError("notifications.smtp.port must be 587.")
        if smtp.get("starttls", True) is not True:
            raise ValueError("notifications.smtp.starttls must be true.")
        if smtp.get("authentication", "oauth2") not in {"oauth2", "none"}:
            raise ValueError("notifications.smtp.authentication must be 'oauth2'.")
        for name in ("recipient", "sender"):
            value = configuration.get(name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"notifications.{name} must be a string.")
    else:
        file_config = configuration.get("file", {})
        if not isinstance(file_config, dict):
            raise ValueError("notifications.file must be an object.")
        if not isinstance(file_config.get("output_directory", ""), str):
            raise ValueError("notifications.file.output_directory must be a string.")
    return configuration


def smtp_diagnostics(host="smtp.office365.com", port=587, timeout=10):
    result = {
        "dns": {"status": "not_checked"},
        "tcp": {"status": "not_checked"},
        "greeting": {"status": "not_checked"},
        "starttls": {"status": "not_checked"},
        "tls": {"status": "not_checked"},
        "auth": {"status": "not_checked", "mechanisms": []},
        "oauth": {"status": "not_configured"},
    }
    try:
        addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})
        result["dns"] = {"status": "ok", "addresses": addresses}
    except (socket.gaierror, OSError) as error:
        result["dns"] = {"status": "failed", "error": type(error).__name__}
        return result

    smtp = None
    try:
        smtp = smtplib.SMTP(host=host, port=port, timeout=timeout)
        result["tcp"] = {"status": "ok"}
        code, greeting = smtp.ehlo()
        result["greeting"] = {"status": "ok" if code == 250 else "failed", "code": code}
        if code != 250:
            return result
        if smtp.has_extn("starttls"):
            result["starttls"] = {"status": "available"}
            context = ssl.create_default_context()
            code, _ = smtp.starttls(context=context)
            if code == 220:
                result["tls"] = {"status": "ok"}
                smtp.ehlo()
            else:
                result["tls"] = {"status": "failed", "code": code}
                return result
        else:
            result["starttls"] = {"status": "unavailable"}
            result["tls"] = {"status": "not_attempted"}
            return result

        mechanisms = smtp.esmtp_features.get("auth", "").replace("=", " ").split()
        result["auth"]["mechanisms"] = sorted(set(mechanisms))
        result["auth"]["status"] = "reported" if mechanisms else "not_reported"
        result["oauth"] = {"status": "configuration_required"}
    except smtplib.SMTPException as error:
        result["tcp"]["status"] = "failed" if result["tcp"]["status"] == "not_checked" else result["tcp"]["status"]
        result["auth"] = {"status": "failed", "error": type(error).__name__, "mechanisms": []}
    except (socket.timeout, TimeoutError, OSError) as error:
        result["tcp"] = {"status": "failed", "error": type(error).__name__}
    finally:
        if smtp is not None:
            try:
                smtp.close()
            except Exception:
                pass
    return result


def oauth_environment_status(environment):
    tenant_id = environment.get("MS365_TENANT_ID")
    client_id = environment.get("MS365_SMTP_CLIENT_ID")
    secret = environment.get("MS365_SMTP_CLIENT_SECRET")
    cache = environment.get("MS365_SMTP_TOKEN_CACHE")
    return {
        "tenant_id_configured": bool(tenant_id),
        "client_id_configured": bool(client_id),
        "client_secret_configured": bool(secret),
        "token_cache_configured": bool(cache),
        "supported": bool(tenant_id and client_id),
    }


def acquire_oauth_token(environment, allow_interactive=False):
    try:
        import msal
    except ImportError as error:
        return None, "MSAL is not installed"

    tenant_id = environment.get("MS365_TENANT_ID")
    client_id = environment.get("MS365_SMTP_CLIENT_ID")
    secret = environment.get("MS365_SMTP_CLIENT_SECRET")
    cache_path = environment.get("MS365_SMTP_TOKEN_CACHE")
    if not tenant_id or not client_id:
        return None, "Missing MS365_TENANT_ID or MS365_SMTP_CLIENT_ID"

    cache = msal.SerializableTokenCache()
    cache_file = Path(cache_path).expanduser() if cache_path else None
    if cache_file and cache_file.exists():
        try:
            cache.deserialize(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = msal.SerializableTokenCache()

    authority = f"https://login.microsoftonline.com/{tenant_id}"
    if secret:
        app = msal.ConfidentialClientApplication(
            client_id,
            authority=authority,
            client_credential=secret,
            token_cache=cache,
        )
        result = app.acquire_token_silent([OAUTH_SCOPE], account=None)
        if not result:
            result = app.acquire_token_for_client(scopes=["https://outlook.office.com/.default"])
    else:
        app = msal.PublicClientApplication(
            client_id,
            authority=authority,
            token_cache=cache,
        )
        accounts = app.get_accounts()
        result = app.acquire_token_silent([OAUTH_SCOPE], account=accounts[0] if accounts else None)
        if not result and allow_interactive:
            flow = app.initiate_device_flow(scopes=[OAUTH_SCOPE])
            if "user_code" not in flow:
                return None, "Microsoft OAuth device flow could not be started"
            print(flow["message"])
            result = app.acquire_token_by_device_flow(flow)

    if cache_file and getattr(cache, "has_state_changed", lambda: False)():
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(cache.serialize(), encoding="utf-8")
        try:
            cache_file.chmod(0o600)
        except (AttributeError, OSError):
            pass

    if result and result.get("access_token"):
        return result["access_token"], None
    return None, "OAuth token acquisition failed."


def _smtp_auth(mechanisms):
    return "XOAUTH2" in mechanisms or "xoauth2" in mechanisms


def send_message(configuration, message, timeout=30, retries=2, smtp_factory=smtplib.SMTP,
                 environment=None):
    smtp_config = configuration["smtp"]
    host = smtp_config.get("host", "smtp.office365.com")
    port = smtp_config.get("port", 587)
    authentication = smtp_config.get("authentication", "oauth2")
    last_error = None

    for attempt in range(retries + 1):
        smtp = None
        try:
            smtp = smtp_factory(host=host, port=port, timeout=timeout)
            smtp.ehlo()
            if smtp_config.get("starttls", True):
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if authentication == "oauth2":
                env = environment if environment is not None else __import__("os").environ
                token, oauth_error = acquire_oauth_token(dict(env), allow_interactive=False)
                if not token:
                    raise smtplib.SMTPAuthenticationError(
                        535,
                        f"OAuth authentication unavailable: {oauth_error}".encode("ascii", "replace"),
                    )
                auth_string = f"user={configuration['sender']}\x01auth=Bearer {token}\x01\x01"
                smtp.auth(
                    "XOAUTH2",
                    lambda _challenge=b"", auth_string=auth_string:
                    base64.b64encode(auth_string.encode("utf-8")),
                )
            smtp.send_message(message)
            smtp.quit()
            return {"status": "accepted", "attempt": attempt + 1}
        except smtplib.SMTPAuthenticationError as error:
            return {
                "status": "authentication_rejected",
                "attempt": attempt + 1,
                "error": type(error).__name__,
            }
        except smtplib.SMTPConnectError as error:
            last_error = {"status": "connection_failed", "error": type(error).__name__}
        except (smtplib.SMTPException, socket.timeout, TimeoutError, OSError, ssl.SSLError) as error:
            last_error = {"status": "delivery_failed", "error": type(error).__name__}
        finally:
            if smtp is not None:
                try:
                    smtp.close()
                except Exception:
                    pass
        if attempt < retries:
            time.sleep(1)
    return {**last_error, "attempt": retries + 1} if last_error else {"status": "delivery_failed"}


def _notification_state_path(config_path):
    return config_path.parent / "notification_state.json"


def has_delivered_notification(config_path, run_id):
    path = _notification_state_path(config_path)
    if not path.exists():
        return False
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return run_id in state.get("delivered_run_ids", [])


def mark_notification_delivered(config_path, run_id, outcome):
    path = _notification_state_path(config_path)
    state = {"delivered_run_ids": [], "deliveries": {}}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    delivered = state.setdefault("delivered_run_ids", [])
    if run_id not in delivered:
        delivered.append(run_id)
    if len(delivered) > 500:
        delivered[:] = delivered[-500:]
    state.setdefault("deliveries", {})[run_id] = {
        "delivered_at": datetime.now(timezone.utc).isoformat(),
        "outcome": outcome,
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(path)


def format_failure_message(configuration, run_id, timestamp, category, failures,
                           work_items=None, jira_keys=None, audit_path=None):
    message = EmailMessage()
    message["From"] = configuration["sender"]
    message["To"] = configuration["recipient"]
    safe_category = category if isinstance(category, str) and category in FAILURE_SUMMARIES else "Synchronization failure"
    message["Subject"] = f"[SyncForge] Scheduled Run Failed - {safe_category}"
    affected_items = ", ".join(_safe_identifiers(work_items, r"[0-9]{1,20}")) or "None identified"
    affected_keys = ", ".join(_safe_identifiers(jira_keys, r"[A-Za-z][A-Za-z0-9_]{0,49}-[0-9]{1,20}")) or "None identified"
    safe_run_id = run_id if isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id) else "Unavailable"
    safe_timestamp = "Unavailable"
    if isinstance(timestamp, str):
        try:
            parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed_timestamp.utcoffset() is not None:
                safe_timestamp = parsed_timestamp.isoformat()
        except ValueError:
            pass
    safe_audit = "Unavailable"
    if safe_run_id != "Unavailable" and audit_path:
        expected = f"sync-{safe_run_id}.json"
        if Path(audit_path).name == expected:
            safe_audit = f"audit\\{expected}"
    body = (
        f"Run ID: {safe_run_id}\n"
        f"Execution timestamp: {safe_timestamp}\n"
        f"Failure category: {safe_category}\n"
        f"Affected ADO work items: {affected_items}\n"
        f"Relevant Jira issue keys: {affected_keys}\n\n"
        f"Error details: [REDACTED] ({len(failures or [])} failure(s))\n"
        + FAILURE_SUMMARIES[safe_category]
        + "\n\nRecommended next action:\n"
        + RECOMMENDED_ACTION + "\n\n"
        f"Audit file: {safe_audit}\n"
    )
    message.set_content(body)
    return message


def _safe_identifiers(values, pattern):
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        logging.getLogger("syncforge").warning("Invalid notification identifier collection was omitted.")
        return []
    result = []
    for value in values:
        text = str(value)
        if not isinstance(value, bool) and re.fullmatch(pattern, text):
            if text not in result:
                result.append(text)
        else:
            logging.getLogger("syncforge").warning("An invalid notification identifier was omitted.")
    return result


def build_failure_alert(run_id, timestamp, category, work_items=None, jira_keys=None, audit_path=None):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("File notification requires a lowercase 32-character hexadecimal run ID.")
    if not isinstance(timestamp, str):
        raise ValueError("File notification timestamp must be an ISO 8601 string.")
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("File notification timestamp must be an ISO 8601 string.") from error
    if parsed_timestamp.utcoffset() is None:
        raise ValueError("File notification timestamp must include a timezone.")
    category = category if isinstance(category, str) and category in FAILURE_SUMMARIES else "Synchronization failure"
    audit_reference = ""
    if audit_path:
        expected = f"sync-{run_id}.json"
        if Path(audit_path).name == expected:
            audit_reference = f"audit\\{expected}"
        else:
            logging.getLogger("syncforge").warning("Unrecognized audit path was omitted from the notification.")
    return {
        "schema_version": "1.0",
        "run_id": run_id,
        "timestamp": parsed_timestamp.isoformat(),
        "status": "failed",
        "failure_category": category,
        "summary": FAILURE_SUMMARIES[category],
        "affected_work_items": _safe_identifiers(work_items, r"[0-9]{1,20}"),
        "jira_issues": _safe_identifiers(jira_keys, r"[A-Za-z][A-Za-z0-9_]{0,49}-[0-9]{1,20}"),
        "recommended_action": RECOMMENDED_ACTION,
        "audit_path": audit_reference,
    }


def _file_outbox(config_path):
    connection = sqlite3.connect(Path(config_path).parent / "notification_file_outbox.sqlite3", timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """CREATE TABLE IF NOT EXISTS file_alerts (
            run_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            output_directory TEXT NOT NULL,
            status TEXT NOT NULL
        )"""
    )
    connection.commit()
    return connection


def _alert_file_matches(path, payload):
    try:
        return path.read_bytes() == payload.encode("utf-8")
    except FileNotFoundError:
        return False


def publish_failure_alert(configuration, payload, config_path):
    output_directory = configuration.get("file", {}).get("output_directory", "")
    if output_directory:
        output_directory = str(Path(output_directory).expanduser())
    run_id = payload["run_id"]
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with closing(_file_outbox(config_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        record = connection.execute(
            "SELECT payload, output_directory, status FROM file_alerts WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if record:
            if record["status"] == "published":
                connection.commit()
                return {"status": "duplicate_suppressed"}
            serialized = record["payload"]
            if record["status"] == "pending":
                previous = record["output_directory"]
                target = Path(previous) / f"syncforge-failure-{run_id}.json" if previous else None
                if target and target.is_file() and _alert_file_matches(target, serialized):
                    connection.execute("UPDATE file_alerts SET status = 'published' WHERE run_id = ?", (run_id,))
                    connection.commit()
                    return {"status": "duplicate_suppressed"}
                connection.commit()
                return {"status": "uncertain", "error": "ManualReviewRequired"}
            if record["status"] != "retryable":
                connection.commit()
                return {"status": "conflict", "error": "ManualReviewRequired"}
            connection.execute(
                "UPDATE file_alerts SET status = 'pending', output_directory = ? WHERE run_id = ?",
                (output_directory, run_id),
            )
        else:
            connection.execute(
                "INSERT INTO file_alerts VALUES (?, ?, ?, 'pending')",
                (run_id, serialized, output_directory),
            )
        connection.commit()

        output = Path(output_directory).expanduser() if output_directory else None
        if not output or not output.is_absolute() or not output.is_dir() or output.parent == output:
            connection.execute("UPDATE file_alerts SET status = 'retryable' WHERE run_id = ?", (run_id,))
            connection.commit()
            return {"status": "write_failed", "error": "OutputDirectoryUnavailable"}
        destination = output / f"syncforge-failure-{run_id}.json"
        temporary_path = None
        try:
            try:
                fd, temporary_name = tempfile.mkstemp(
                    prefix=".syncforge-alert-", suffix=".tmp", dir=str(output.parent)
                )
                temporary_path = Path(temporary_name)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(serialized.encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as error:
                connection.execute("UPDATE file_alerts SET status = 'retryable' WHERE run_id = ?", (run_id,))
                connection.commit()
                return {"status": "write_failed", "error": type(error).__name__}

            try:
                if os.name == "nt":
                    os.rename(temporary_path, destination)
                else:
                    os.link(temporary_path, destination)
            except FileExistsError:
                if not _alert_file_matches(destination, serialized):
                    connection.execute("UPDATE file_alerts SET status = 'conflict' WHERE run_id = ?", (run_id,))
                    connection.commit()
                    return {"status": "conflict", "error": "ExistingFileMismatch"}
            except OSError as error:
                return {"status": "uncertain", "error": type(error).__name__}
            connection.execute("UPDATE file_alerts SET status = 'published' WHERE run_id = ?", (run_id,))
            connection.commit()
            return {"status": "published"}
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as error:
                    logging.getLogger("syncforge").warning(
                        "Could not remove notification staging file: %s", type(error).__name__
                    )


def retry_file_notification(configuration, run_id, config_path):
    if not configuration.get("enabled", False):
        return {"status": "disabled"}
    if configuration.get("provider") != "power_automate_file":
        raise ValueError("Retry requires the power_automate_file notification provider.")
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Retry requires a lowercase 32-character hexadecimal run ID.")
    with closing(_file_outbox(config_path)) as connection:
        record = connection.execute("SELECT payload FROM file_alerts WHERE run_id = ?", (run_id,)).fetchone()
    if not record:
        return {"status": "not_found"}
    return publish_failure_alert(configuration, json.loads(record["payload"]), config_path)


def send_failure_notification(configuration, run_id, timestamp, category, failures,
                              work_items=None, jira_keys=None, audit_path=None,
                              config_path=None, retries=2, environment=None,
                              smtp_factory=smtplib.SMTP):
    if not configuration or not configuration.get("enabled", False):
        return {"status": "disabled"}
    if not configuration.get("failure_only", True):
        raise ValueError("Only failure-only notifications are supported.")
    if configuration.get("provider", "microsoft365_smtp") == "power_automate_file":
        payload = build_failure_alert(
            run_id, timestamp, category, work_items, jira_keys, audit_path
        )
        return publish_failure_alert(configuration, payload, config_path or Path("config.json"))
    if configuration.get("provider", "microsoft365_smtp") != "microsoft365_smtp":
        raise ValueError("Unsupported notification provider.")
    if not configuration.get("recipient") or not configuration.get("sender"):
        return {"status": "configuration_missing"}
    path = config_path or Path("config.json")
    if has_delivered_notification(path, run_id):
        return {"status": "duplicate_suppressed"}
    message = format_failure_message(
        configuration,
        run_id,
        timestamp,
        category,
        failures,
        work_items,
        jira_keys,
        audit_path,
    )
    result = send_message(
        configuration,
        message,
        retries=retries,
        smtp_factory=smtp_factory,
        environment=environment,
    )
    if result["status"] == "accepted":
        mark_notification_delivered(path, run_id, "smtp_accepted")
    return result
