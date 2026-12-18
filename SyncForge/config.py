import json
import logging
import os
import re
import subprocess
import sys
from copy import copy
from datetime import datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

from models import AppConfig, RUNTIME
import ado_client
from network import create_http_session
from transforms import normalize_ado_work_item_id, safe_link_url
from notification import validate_notification_config
from redaction import redact_text, redact_value


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "logs"
STATE_PATH = BASE_DIR / "run_state.json"
LEDGER_PATH = BASE_DIR / "sync_ledger.sqlite3"
AUDIT_DIR = BASE_DIR / "audit"
VERSION_PATHS = (BASE_DIR / "VERSION", BASE_DIR.parent / "VERSION")
APP_VERSION = next(
    (path.read_text(encoding="utf-8").strip() for path in VERSION_PATHS if path.is_file()),
    "0+unknown",
)


def set_config_path(path):
    global CONFIG_PATH
    CONFIG_PATH = Path(path).expanduser().resolve()
DEFAULT_MAX_ATTACHMENT_SIZE_MB = 100
ANSI_RED = "\033[31m"
ANSI_GREEN = "\033[32m"
ANSI_RESET = "\033[0m"


def terminal_link(label, url, stream=None, unattended=False, fallback_url=False):
    stream = stream or sys.stdout
    safe_url = safe_link_url(url)
    supported = (
        os.environ.get("WT_SESSION")
        or os.environ.get("TERM_PROGRAM") in {"vscode", "iTerm.app", "WezTerm"}
        or os.environ.get("VTE_VERSION")
    )
    if (
        safe_url and supported and hasattr(stream, "isatty") and stream.isatty()
        and not unattended and not RUNTIME.run_state.get("unattended_mode", False)
        and not any(ord(char) < 32 or ord(char) == 127 for char in label)
    ):
        return f"\033]8;;{safe_url}\033\\{label}\033]8;;\033\\"
    if fallback_url and safe_url:
        return f"{label} ({safe_url})"
    return label


class NavigationBack(Exception):
    """Return to the preceding interactive step."""


class WorkflowCancelled(Exception):
    """Return to the main menu without continuing the workflow."""


def check_navigation(value):
    command = value.strip().casefold()
    if command == "b":
        raise NavigationBack()
    if command in {"0", "q"}:
        raise WorkflowCancelled()
    return value


def print_error(message, stream=None):
    stream = stream or sys.stdout
    if (
        os.environ.get("NO_COLOR") is None
        and hasattr(stream, "isatty")
        and stream.isatty()
    ):
        print(f"{ANSI_RED}{message}{ANSI_RESET}", file=stream)
    else:
        print(message, file=stream)


def get_error_input(prompt):
    stream = sys.stdout
    if (
        os.environ.get("NO_COLOR") is None
        and hasattr(stream, "isatty")
        and stream.isatty()
    ):
        prompt = f"{ANSI_RED}{prompt}{ANSI_RESET}"
    return input(prompt)


def get_prompt_input(prompt):
    stream = sys.stdout
    print("B: back | 0 or Q: cancel")
    if (
        os.environ.get("NO_COLOR") is None
        and hasattr(stream, "isatty")
        and stream.isatty()
    ):
        prompt = f"{ANSI_GREEN}{prompt}{ANSI_RESET}"
    return check_navigation(input(prompt))


class SafeLogFormatter(logging.Formatter):
    def format(self, record):
        record = copy(record)
        if isinstance(record.args, tuple):
            record.args = tuple(
                type(arg).__name__ if isinstance(arg, BaseException) else arg
                for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                key: type(arg).__name__ if isinstance(arg, BaseException) else arg
                for key, arg in record.args.items()
            }
        record.msg = redact_text(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.msg += f" ({record.exc_info[0].__name__})"
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return redact_text(super().format(record))


class ColoredConsoleFormatter(SafeLogFormatter):
    def __init__(self, fmt=None, stream=None):
        super().__init__(fmt)
        self.stream = stream

    def format(self, record):
        rendered = super().format(record)
        stream_supports_color = (
            self.stream is not None
            and os.environ.get("NO_COLOR") is None
            and hasattr(self.stream, "isatty")
            and self.stream.isatty()
        )
        if record.levelno >= logging.ERROR and stream_supports_color:
            return f"{ANSI_RED}{rendered}{ANSI_RESET}"
        return rendered


class SessionLogFilter(logging.Filter):
    def filter(self, record):
        record.session_id = RUNTIME.session_id
        record.run_id = RUNTIME.run_id
        record.jira_issue_key = RUNTIME.run_state.get("jira_issue_key", "-")
        record.source_orgs = ",".join(RUNTIME.run_state.get("source_orgs", [])) or "-"
        record.work_item_ids = ",".join(
            str(item) for item in RUNTIME.run_state.get("work_item_ids", [])
        ) or "-"
        return True


class ConsoleVisibilityFilter(logging.Filter):
    def filter(self, record):
        return getattr(record, "show_console", True)


def update_run_state(status, **updates):
    RUNTIME.run_state.update(
        {
            "status": status,
            "session_id": RUNTIME.session_id,
            "run_id": RUNTIME.run_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **updates,
        }
    )
    temporary_path = STATE_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(redact_value(RUNTIME.run_state), indent=2), encoding="utf-8"
    )
    temporary_path.replace(STATE_PATH)


def load_run_state():
    if not STATE_PATH.exists():
        return
    try:
        saved_state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        RUNTIME.logger.warning("Could not load the previous run state: %s", error)
        return
    if isinstance(saved_state, dict):
        RUNTIME.run_state.update(redact_value(saved_state))


def configure_logging(console_level=logging.NOTSET):
    LOG_DIR.mkdir(exist_ok=True)
    logger = RUNTIME.logger
    if logger.handlers:
        return

    handler = TimedRotatingFileHandler(
        LOG_DIR / "activity.log",
        when="midnight",
        interval=1,
        backupCount=89,
        encoding="utf-8",
    )
    handler.setFormatter(
        SafeLogFormatter(
            "%(asctime)s [%(levelname)s] [session=%(session_id)s] "
            "[run=%(run_id)s] [jira=%(jira_issue_key)s] "
            "[orgs=%(source_orgs)s] [items=%(work_item_ids)s] %(message)s"
        )
    )
    handler.addFilter(SessionLogFilter())
    logger.addHandler(handler)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(
        ColoredConsoleFormatter(
            "%(levelname)s: %(message)s",
            stream=sys.stdout,
        )
    )
    console_handler.addFilter(ConsoleVisibilityFilter())
    logger.addHandler(console_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.info("Logging started.")


def get_required_input(prompt):
    while True:
        value = check_navigation(get_prompt_input(prompt)).strip()
        if value:
            return value
        print_error("A value is required. Please try again.")


def get_confirmation(prompt, input_func, default=False):
    while True:
        value = check_navigation(input_func(prompt)).strip().casefold()
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        if not value:
            return default
        print_error("Enter yes or no.")


def get_required_environment_variable(name):
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Required environment variable '{name}' is not set.")
    return value


def validate_controlled_write(unattended):
    controlled = unattended.get("controlled_write", {})
    if not isinstance(controlled, dict):
        raise ValueError("unattended.controlled_write must be an object.")
    enabled = controlled.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("unattended.controlled_write.enabled must be a boolean.")
    limit = controlled.get("max_work_items_per_run", 1)
    if type(limit) is not int or limit < 1:
        raise ValueError("unattended.controlled_write.max_work_items_per_run must be a positive integer.")
    mode = controlled.get("mode", "allowlist")
    if mode not in ("allowlist", "per_organization"):
        raise ValueError("unattended.controlled_write.mode must be allowlist or per_organization.")
    scopes = controlled.get("queue_scopes", [])
    if not isinstance(scopes, list):
        raise ValueError("unattended.controlled_write.queue_scopes must be an array.")
    normalized_scopes = []
    seen_scopes = set()
    for scope in scopes:
        if not isinstance(scope, dict):
            raise ValueError("Each controlled-write queue scope must be an object.")
        organization, project = scope.get("organization"), scope.get("project")
        if not isinstance(organization, str) or organization.strip().upper() not in {"ONSD", "MBSD"}:
            raise ValueError("Controlled-write queue scopes require the ONSD or MBSD prefix.")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("Each controlled-write queue scope requires an ADO project.")
        identity = (organization.strip().upper(), project.strip().casefold())
        if identity in seen_scopes:
            raise ValueError("Controlled-write queue scopes must be unique.")
        seen_scopes.add(identity)
        normalized_scopes.append({"organization": identity[0], "project": project.strip()})
    allowlist = controlled.get("allowlist", [])
    if not isinstance(allowlist, list):
        raise ValueError("unattended.controlled_write.allowlist must be an array.")
    normalized = []
    for entry in allowlist:
        if not isinstance(entry, dict):
            raise ValueError("Each controlled-write allowlist entry must be an object.")
        organization, project, item_id = (
            entry.get("organization"), entry.get("project"), entry.get("work_item_id")
        )
        if not isinstance(organization, str) or not organization.strip():
            raise ValueError("Each controlled-write allowlist entry requires an organization.")
        if "://" in organization:
            parsed = urlparse(organization.strip())
            if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
                raise ValueError("Controlled-write organization URLs must not contain credentials, query strings, or fragments.")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("Each controlled-write allowlist entry requires a project.")
        if isinstance(item_id, bool) or not isinstance(item_id, (int, str)):
            raise ValueError("Each controlled-write allowlist entry requires a positive work_item_id.")
        item_id = str(item_id).strip()
        if not item_id.isascii() or not item_id.isdigit() or int(item_id) < 1:
            raise ValueError("Each controlled-write allowlist entry requires a positive work_item_id.")
        normalized.append({
            "organization": organization.strip(), "project": project.strip(),
            "work_item_id": str(int(item_id)),
        })
    return {
        "enabled": enabled, "max_work_items_per_run": limit, "allowlist": normalized,
        "mode": mode, "queue_scopes": normalized_scopes,
    }


def validate_jira_associations(prefix, entries):
    if not isinstance(entries, list):
        raise ValueError(f"{prefix}.jira_associations must be an array.")
    normalized = []
    seen_items = set()
    pattern = re.compile(rf"{re.escape(prefix)}-[1-9][0-9]*", re.IGNORECASE | re.ASCII)
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each Jira association must be an object.")
        project = entry.get("project")
        item = entry.get("work_item_id")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("Each Jira association requires an ADO project.")
        try:
            item = normalize_ado_work_item_id(item)
        except ValueError as error:
            raise ValueError("Each Jira association requires a positive work_item_id.") from error
        if item in seen_items:
            raise ValueError(f"Duplicate Jira association for {prefix} work item {item}.")
        seen_items.add(item)
        lists = []
        for field in ("jira_issue_keys", "excluded_jira_issue_keys"):
            keys = entry.get(field, [])
            if not isinstance(keys, list) or (field == "jira_issue_keys" and not keys):
                raise ValueError(f"Jira association {field} must be a non-empty array of keys." if field == "jira_issue_keys"
                                 else f"Jira association {field} must be an array.")
            if any(not isinstance(key, str) or not pattern.fullmatch(key) for key in keys):
                raise ValueError(f"Jira association {field} contains an invalid {prefix} issue key.")
            keys = [key.upper() for key in keys]
            if len(set(keys)) != len(keys):
                raise ValueError(f"Jira association {field} contains duplicate keys.")
            lists.append(keys)
        if set(lists[0]) & set(lists[1]):
            raise ValueError("Approved and excluded Jira association keys must not overlap.")
        normalized.append({
            "project": project.strip(), "work_item_id": item,
            "jira_issue_keys": lists[0], "excluded_jira_issue_keys": lists[1],
        })
    return normalized


def load_configuration():
    if not CONFIG_PATH.exists():
        raise RuntimeError(
            f"Configuration file not found: {CONFIG_PATH}. "
            "Copy config.example.json to config.json and update it."
        )

    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise RuntimeError(
            f"Configuration file is not valid JSON: {CONFIG_PATH}"
        ) from error

    try:
        ado_configs = configuration["ado_configs"]
        for prefix, ado_config in ado_configs.items():
            validate_jira_associations(prefix, ado_config.get("jira_associations", []))
        jira_configuration = configuration["jira"]
        jira_base_url = jira_configuration["base_url"].rstrip("/")
        jira_email = jira_configuration["email"]
        max_attachment_size_mb = configuration.get(
            "max_attachment_size_mb", DEFAULT_MAX_ATTACHMENT_SIZE_MB
        )
        failure_mode = configuration.get("failure_mode", "continue")
        if (
            not isinstance(max_attachment_size_mb, (int, float))
            or max_attachment_size_mb <= 0
        ):
            raise ValueError("max_attachment_size_mb must be greater than 0.")
        max_attachment_bytes = int(max_attachment_size_mb * 1024 * 1024)
        if failure_mode not in {"continue", "stop"}:
            raise ValueError("failure_mode must be 'continue' or 'stop'.")
        queue_monitor = configuration.get("queue_monitor", {})
        if not isinstance(queue_monitor, dict):
            raise ValueError("queue_monitor must be an object.")
        update_grouping = configuration.get("update_grouping", {})
        if not update_grouping:
            update_grouping = {
                "enabled": True,
                "window_minutes": 15,
                "manual_mode": "immediate",
                "automated_mode": "grouped",
                "merge_manual_update_categories": True,
                "categories": {
                    "status_assignment": True,
                    "priority_classification": True,
                    "engineering_comments": True,
                    "technical_fields": True,
                    "attachments": True,
                    "critical_events": True,
                },
                "critical": {
                    "field_names": [],
                    "states": [],
                },
            }
        if not isinstance(update_grouping, dict):
            raise ValueError("update_grouping must be an object.")
        unattended = configuration.get("unattended", {})
        if not isinstance(unattended, dict):
            raise ValueError("unattended must be an object.")
        if not isinstance(unattended.get("allow_jira_writes", False), bool):
            raise ValueError("unattended.allow_jira_writes must be a boolean.")
        validate_controlled_write(unattended)
        notifications = configuration.get("notifications", {})
        validate_notification_config(notifications)
    except (KeyError, TypeError, AttributeError) as error:
        raise RuntimeError(
            "Configuration must include ado_configs and jira settings."
        ) from error
    except ValueError as error:
        raise RuntimeError(str(error)) from error

    RUNTIME.config = AppConfig(
        ado_configs=ado_configs,
        jira_base_url=jira_base_url,
        jira_email=jira_email,
        max_attachment_bytes=max_attachment_bytes,
        config_path=CONFIG_PATH,
        log_dir=LOG_DIR,
        state_path=STATE_PATH,
        app_version=APP_VERSION,
        failure_mode=failure_mode,
        queue_monitor=queue_monitor,
        update_grouping=update_grouping,
        unattended=unattended,
        notifications=notifications,
    )
    RUNTIME.logger.info(
        "Loaded configuration for %d Azure DevOps organization(s).",
        len(ado_configs),
    )


def load_notification_config_fallback():
    if not CONFIG_PATH.exists():
        return {}

    try:
        text = CONFIG_PATH.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        RUNTIME.logger.warning(
            "Could not read notification settings from configuration: %s.",
            type(error).__name__,
        )
        return {}

    index = 0
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    if index == len(text) or text[index] != "{":
        return {}

    decoder = json.JSONDecoder()
    containers = ["{"]
    expecting_key = True
    index += 1
    while index < len(text) and containers:
        char = text[index]
        if char == '"':
            try:
                value, end = decoder.raw_decode(text, index)
            except json.JSONDecodeError:
                RUNTIME.logger.warning("Could not recover notification settings from malformed configuration.")
                return {}
            if len(containers) == 1 and expecting_key:
                separator = end
                while separator < len(text) and text[separator] in " \t\r\n":
                    separator += 1
                if separator < len(text) and text[separator] == ":":
                    expecting_key = False
                    if value == "notifications":
                        index = separator + 1
                        while index < len(text) and text[index] in " \t\r\n":
                            index += 1
                        try:
                            notifications, _ = decoder.raw_decode(text, index)
                            validate_notification_config(notifications)
                            return notifications
                        except (ValueError, TypeError) as error:
                            RUNTIME.logger.warning(
                                "Could not recover notification settings from configuration: %s.",
                                type(error).__name__,
                            )
                            return {}
            index = end
            continue
        if char in "{[":
            containers.append(char)
        elif char in "}]":
            if containers[-1] != ("{" if char == "}" else "["):
                return {}
            containers.pop()
        elif char == "," and len(containers) == 1:
            expecting_key = True
        index += 1
    return {}


def set_update_grouping(enabled):
    if not isinstance(enabled, bool):
        raise ValueError("Update grouping enabled value must be true or false.")
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not update grouping settings in {CONFIG_PATH}: {error}"
        ) from error

    grouping = configuration.setdefault("update_grouping", {})
    if not isinstance(grouping, dict):
        grouping = {}
        configuration["update_grouping"] = grouping
    grouping.setdefault("window_minutes", 15)
    grouping.setdefault("manual_mode", "immediate")
    grouping.setdefault("automated_mode", "grouped")
    grouping.setdefault("merge_manual_update_categories", True)
    grouping.setdefault(
        "categories",
        {
            "status_assignment": True,
            "priority_classification": True,
            "engineering_comments": True,
            "technical_fields": True,
            "attachments": True,
            "critical_events": True,
        },
    )
    grouping.setdefault("critical", {"field_names": [], "states": []})
    grouping["enabled"] = enabled

    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()
    RUNTIME.logger.info(
        "Intelligent update grouping %s.",
        "enabled" if enabled else "disabled",
    )


def set_queue_monitor(enabled):
    if not isinstance(enabled, bool):
        raise ValueError("Queue monitor enabled value must be true or false.")
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not update queue monitor settings in {CONFIG_PATH}: {error}"
        ) from error

    queue_monitor = configuration.setdefault("queue_monitor", {})
    if not isinstance(queue_monitor, dict):
        queue_monitor = {}
        configuration["queue_monitor"] = queue_monitor
    queue_monitor.setdefault("checkpoint_path", "queue_checkpoints.json")
    queue_monitor.setdefault("rules", [])
    queue_monitor["enabled"] = enabled

    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()
    RUNTIME.logger.info(
        "ADO support queue monitor %s.",
        "enabled" if enabled else "disabled",
    )


def set_unattended_writes(enabled):
    if not isinstance(enabled, bool):
        raise ValueError("Unattended writes enabled value must be true or false.")
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not update unattended settings in {CONFIG_PATH}: {error}"
        ) from error

    unattended = configuration.setdefault("unattended", {})
    if not isinstance(unattended, dict):
        unattended = {}
        configuration["unattended"] = unattended
    unattended.setdefault("lock_stale_seconds", 86400)
    unattended["allow_jira_writes"] = enabled

    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()
    RUNTIME.logger.info(
        "Unattended Jira writes %s.",
        "enabled" if enabled else "disabled",
    )


def set_unattended_lock_timeout(seconds):
    if not isinstance(seconds, int) or seconds < 60:
        raise ValueError("Lock stale timeout must be at least 60 seconds.")
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not update unattended settings in {CONFIG_PATH}: {error}"
        ) from error

    unattended = configuration.setdefault("unattended", {})
    if not isinstance(unattended, dict):
        unattended = {}
        configuration["unattended"] = unattended
    unattended.setdefault("allow_jira_writes", False)
    unattended["lock_stale_seconds"] = seconds

    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()


def add_queue_monitor_rule():
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not read {CONFIG_PATH}: {error}"
        ) from error

    ado_configs = configuration.get("ado_configs", {})
    if not isinstance(ado_configs, dict) or not ado_configs:
        raise RuntimeError("Configure at least one Azure DevOps organization first.")

    print("\nAdd Support Queue Rule")
    print("======================")
    print("Each rule defines when an ADO work item belongs in the support queue.")
    print("Rules are read-only discovery rules; no Jira ticket is created here.")
    valid_prefixes = ", ".join(sorted(str(prefix).upper() for prefix in ado_configs))
    print(
        "\nOrganization prefixes are the short names already configured under "
        "ado_configs, such as MBSD or ONSD."
    )
    while True:
        prefix_input = get_required_input(
            f"Organization prefix(es), comma-separated ({valid_prefixes}): "
        )
        prefixes = [
            item.strip().upper()
            for item in prefix_input.split(",")
            if item.strip()
        ]
        prefixes = list(dict.fromkeys(prefixes))
        if prefixes and all(
            any(str(existing).upper() == prefix for existing in ado_configs)
            for prefix in prefixes
        ):
            break
        print_error(
            f"Choose organization prefix(es) from: {valid_prefixes}"
        )

    print(
        "\nADO project names are the exact Azure DevOps Team Project names "
        "that contain the work items."
    )
    projects = []
    for prefix in prefixes:
        configured_name = next(
            (
                name
                for name in ado_configs
                if str(name).upper() == prefix
            ),
            prefix,
        )
        organization_url = ado_configs[configured_name]["organization_url"]
        pat_name = f"AZDO_{prefix}_PAT"
        pat = os.environ.get(pat_name)
        discovered_projects = []
        if pat:
            try:
                if RUNTIME.session is None:
                    RUNTIME.session = create_http_session()
                discovered_projects = ado_client.list_ado_projects(
                    organization_url,
                    pat,
                )
            except Exception as error:
                RUNTIME.logger.warning(
                    "Could not discover ADO projects for %s: %s",
                    organization_url,
                    error,
                )
                print_error(
                    f"Could not list projects for {prefix}; "
                    "you can enter project names manually."
                )
        else:
            print_error(
                f"Environment variable {pat_name} is not set; "
                "project discovery is unavailable."
            )

        if discovered_projects:
            print(f"\nAvailable projects for {prefix}:")
            for index, project_name in enumerate(discovered_projects, start=1):
                print(f"{index}. {project_name}")
            selection = get_prompt_input(
                "Select project numbers or enter project names, "
                "comma-separated: "
            ).strip()
            selected = []
            for item in selection.split(","):
                value = item.strip()
                if value.isdigit():
                    position = int(value)
                    if 1 <= position <= len(discovered_projects):
                        selected.append(discovered_projects[position - 1])
                elif value:
                    selected.append(value)
            projects.extend(selected)
        else:
            projects_input = get_required_input(
                f"ADO project name(s) for {prefix}, comma-separated: "
            )
            projects.extend(
                item.strip()
                for item in projects_input.split(",")
                if item.strip()
            )
    projects = list(dict.fromkeys(projects))
    if not projects:
        raise RuntimeError("At least one ADO project is required.")

    print(
        "\nJurisdiction is an optional review label, such as MBSD or LTC, "
        "used to identify which rule matched the work item."
    )
    jurisdiction = get_prompt_input(
        "Jurisdiction label (optional, press Enter for none): "
    ).strip()
    print(
        "\nAssigned ADO users are exact ADO identity/display names. "
        "Matching is case-insensitive and partial. Use * for a wildcard "
        "(up to two * characters per value), for example: Tim*, *Clements."
    )
    while True:
        assigned_input = get_prompt_input(
            "Assigned ADO users, comma-separated (optional): "
        ).strip()
        assigned_users = list(dict.fromkeys(
            item.strip()
            for item in assigned_input.split(",")
            if item.strip()
        ))
        invalid_patterns = [
            pattern for pattern in assigned_users
            if pattern.count("*") > 2
            or any(character in pattern for character in ("?", "[", "]"))
            or len(pattern) > 100
            or pattern.strip("*") == ""
        ]
        if not invalid_patterns:
            break
        print_error(
            "Assigned-user patterns support only text and up to two '*'; "
            "remove unsupported wildcard characters."
        )
    print(
        "\nSupport tags are exact Azure DevOps tag names matched by "
        "case-insensitive partial matching. Use * for a wildcard "
        "(up to two * characters per tag), for example i3* or *verticals."
    )
    while True:
        tags_input = get_prompt_input(
            "Support tags, comma-separated (optional): "
        ).strip()
        tags = list(dict.fromkeys(
            item.strip()
            for item in tags_input.split(",")
            if item.strip()
        ))
        invalid_patterns = [
            pattern for pattern in tags
            if pattern.count("*") > 2
            or any(character in pattern for character in ("?", "[", "]"))
            or len(pattern) > 100
            or pattern.strip("*") == ""
        ]
        if not invalid_patterns:
            break
        print_error(
            "Tag patterns support only text and up to two '*'; "
            "remove unsupported wildcard characters."
        )
    if not assigned_users and not tags:
        raise RuntimeError(
            "Add at least one assigned user or support tag."
        )

    while True:
        print(
            "\nInitial lookback is used only before this organization/project "
            "scope has a successful discovery checkpoint."
        )
        print(
            "Example: 30 searches for relevant changed work items from the "
            "past 30 days on the first discovery. After the first successful "
            "run, the saved checkpoint replaces this lookback."
        )
        lookback_input = get_prompt_input(
            "Initial changed-item lookback in days [30]: "
        ).strip()
        if not lookback_input:
            lookback_days = 30
            break
        if lookback_input.isdigit() and int(lookback_input) > 0:
            lookback_days = int(lookback_input)
            break
        print_error("Enter a positive number of days.")

    print(
        "\nCheckpoint monitoring searches for work items whose ADO changed "
        "date is newer than this organization/project's last successful run."
    )
    print(
        "The checkpoint is saved atomically only after discovery succeeds; "
        "failed API queries do not advance it."
    )
    monitor_changed_since_checkpoint = get_confirmation(
        "Monitor items changed since the discovery checkpoint? (yes/no) [yes]: ",
        get_prompt_input,
        default=True,
    )
    print(
        "\nInclude previously synchronized work items causes the monitor "
        "to add items already mapped to Jira if they also match a changed "
        "date, assignment, or tag criterion."
    )
    include_synchronized = get_confirmation(
        "Include previously synchronized work items? (yes/no) [yes]: ",
        get_prompt_input,
        default=True,
    )

    rule = {
        "enabled": True,
        "organization_prefixes": prefixes,
        "projects": projects,
        "assigned_users": assigned_users,
        "tags": tags,
        "monitor_changed_since_checkpoint": monitor_changed_since_checkpoint,
        "include_synchronized": include_synchronized,
        "initial_lookback_days": lookback_days,
    }
    if jurisdiction:
        rule["jurisdiction"] = jurisdiction

    queue_monitor = configuration.setdefault("queue_monitor", {})
    if not isinstance(queue_monitor, dict):
        queue_monitor = {}
        configuration["queue_monitor"] = queue_monitor
    queue_monitor.setdefault("checkpoint_path", "queue_checkpoints.json")
    rules = queue_monitor.setdefault("rules", [])
    if not isinstance(rules, list):
        rules = []
        queue_monitor["rules"] = rules
    rules.append(rule)

    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()
    RUNTIME.logger.info(
        "Added support queue rule for organizations %s and projects %s.",
        ", ".join(prefixes),
        ", ".join(projects),
    )
    print(
        f"Added support queue rule for "
        f"{', '.join(prefixes)} / {', '.join(projects)}."
    )


def save_jira_issue_type_mapping(prefix, ado_work_item_type, jira_issue_type, field_defaults=None):
    try:
        configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        ado_configs = configuration["ado_configs"]
        configured_prefix = next(
            key for key in ado_configs if key.casefold() == prefix.casefold()
        )
    except (OSError, json.JSONDecodeError, KeyError, StopIteration) as error:
        raise RuntimeError(
            f"Could not save the Jira issue-type mapping for {prefix}."
        ) from error

    prefix_config = ado_configs[configured_prefix]
    mappings = prefix_config.setdefault("jira_issue_type_mappings", {})
    if not isinstance(mappings, dict):
        raise RuntimeError(
            f"jira_issue_type_mappings for {configured_prefix} must be an object."
        )
    existing_types = [
        key for key in mappings if isinstance(key, str) and key.casefold() == ado_work_item_type.casefold()
    ]
    if len(existing_types) > 1:
        raise RuntimeError(f"Ambiguous Jira issue-type mappings for {ado_work_item_type}.")
    existing_type = existing_types[0] if existing_types else ado_work_item_type
    mappings[existing_type] = jira_issue_type
    if field_defaults is not None:
        defaults = prefix_config.setdefault("jira_create_field_defaults", {})
        if not isinstance(defaults, dict):
            raise RuntimeError(f"jira_create_field_defaults for {configured_prefix} must be an object.")
        ado_keys = [key for key in defaults if isinstance(key, str) and key.casefold() == ado_work_item_type.casefold()]
        if len(ado_keys) > 1:
            raise RuntimeError(f"Ambiguous Jira field defaults for {ado_work_item_type}.")
        ado_key = ado_keys[0] if ado_keys else ado_work_item_type
        type_defaults = defaults.setdefault(ado_key, {})
        if not isinstance(type_defaults, dict):
            raise RuntimeError(f"Jira field defaults for {ado_work_item_type} must be an object.")
        jira_keys = [key for key in type_defaults if isinstance(key, str) and key.casefold() == jira_issue_type.casefold()]
        if len(jira_keys) > 1:
            raise RuntimeError(f"Ambiguous Jira field defaults for {jira_issue_type}.")
        jira_key = jira_keys[0] if jira_keys else jira_issue_type
        type_defaults[jira_key] = field_defaults
    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    RUNTIME.config.ado_configs[configured_prefix]["jira_issue_type_mappings"] = mappings
    if field_defaults is not None:
        RUNTIME.config.ado_configs[configured_prefix]["jira_create_field_defaults"] = defaults


def view_readme():
    readme_path = BASE_DIR.parent / "README.md"
    if not readme_path.exists():
        print(f"README not found: {readme_path}")
        return

    print("\n" + readme_path.read_text(encoding="utf-8"))
    get_prompt_input("Press Enter to continue...")


def view_changelog():
    changelog_path = BASE_DIR.parent / "CHANGELOG.md"
    if not changelog_path.exists():
        print(f"Changelog not found: {changelog_path}")
        return

    print("\n" + changelog_path.read_text(encoding="utf-8"))
    get_prompt_input("Press Enter to continue...")


def read_console_input_or_function_key(prompt, previous_value=None):
    if os.name != "nt":
        return get_prompt_input(prompt).strip()

    import msvcrt

    print("B: back | 0 or Q: cancel")
    if (
        os.environ.get("NO_COLOR") is None
        and hasattr(sys.stdout, "isatty")
        and sys.stdout.isatty()
    ):
        prompt = f"{ANSI_GREEN}{prompt}{ANSI_RESET}"
    print(prompt, end="", flush=True)
    characters = []
    while True:
        character = msvcrt.getwch()
        if character in {"\x00", "\xe0"}:
            scan_code = ord(msvcrt.getwch())
            if scan_code == 59:
                print()
                return "F1"
            if scan_code == 60:
                print()
                return "F2"
            if scan_code == 61:
                print()
                return "F3"
            if scan_code == 62:
                print()
                return "F4"
            if scan_code == 72 and previous_value:
                while characters:
                    characters.pop()
                    print("\b \b", end="", flush=True)
                characters.extend(previous_value)
                print(previous_value, end="", flush=True)
            continue
        if character in {"\r", "\n"}:
            print()
            return check_navigation("".join(characters).strip())
        if character == "\x03":
            raise KeyboardInterrupt
        if character == "\b":
            if characters:
                characters.pop()
                print("\b \b", end="", flush=True)
            continue
        if character.isprintable():
            characters.append(character)
            print(character, end="", flush=True)


def add_organization_configuration():
    print("\nAdd an Azure DevOps organization for Jira issue matching.")
    print("The Jira project-key prefix maps Jira issues to this Azure DevOps organization.")
    while True:
        while True:
            prefix = get_required_input(
                "Jira project-key prefix (for example NEWORG): "
            ).upper()
            if not re.fullmatch(r"[A-Z][A-Z0-9]*", prefix):
                print_error("Use letters and numbers, starting with a letter.")
                continue
            if any(existing.upper() == prefix for existing in RUNTIME.config.ado_configs):
                print_error(f"The prefix {prefix} is already configured.")
                continue
            break
        try:
            while True:
                organization_url = get_required_input(
                    "Azure DevOps organization URL (for example https://dev.azure.com/your-org): "
                ).rstrip("/")
                parsed_url = urlparse(organization_url)
                if parsed_url.scheme in {"http", "https"} and parsed_url.netloc:
                    break
                print_error("Enter a valid URL beginning with http:// or https://.")
            break
        except NavigationBack:
            continue

    configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    ado_configs = configuration.setdefault("ado_configs", {})
    if any(existing.upper() == prefix for existing in ado_configs):
        print_error(f"The prefix {prefix} is already configured.")
        load_configuration()
        return

    ado_configs[prefix] = {"organization_url": organization_url}
    temporary_path = CONFIG_PATH.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(configuration, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)
    load_configuration()

    pat_variable = f"AZDO_{prefix}_PAT"
    print(f"Organization {prefix} was added to {CONFIG_PATH}.")
    print(f"Set its Azure DevOps PAT as the Windows environment variable {pat_variable}.")
    if not os.environ.get(pat_variable):
        print("Restart the launcher after setting the PAT so it can read the new variable.")


def parse_bulk_work_item_ids(input_value):
    input_value = input_value.strip()
    candidates = []
    file_path = Path(input_value).expanduser()
    if file_path.is_file():
        try:
            text = file_path.read_text(encoding="utf-8")
        except OSError as error:
            raise RuntimeError(f"Could not read work-item ID file {file_path}: {error}") from error
        candidates.extend(re.split(r"[,\s]+", text))
    else:
        candidates.extend(re.split(r"[,\s]+", input_value))

    work_item_ids = []
    seen = set()
    invalid = []
    for candidate in candidates:
        value = candidate.strip().strip("\"'")
        if not value:
            continue
        if re.fullmatch(r"[0-9]{4,}", value) and int(value) > 0:
            value = normalize_ado_work_item_id(value)
            if value not in seen:
                seen.add(value)
                work_item_ids.append(value)
        else:
            invalid.append(value)
    if invalid:
        print_error(
            "Ignored invalid work-item IDs (use numeric IDs with at least four digits): "
            + ", ".join(invalid)
        )
    return work_item_ids


def get_sync_target():
    load_run_state()
    while True:
        valid_prefixes = " / ".join(
            sorted(prefix.upper() for prefix in RUNTIME.config.ado_configs.keys())
        )
        previous_value = RUNTIME.run_state.get("jira_issue_key")
        previous_issue_key = (
            previous_value
            if isinstance(previous_value, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*-\d+", previous_value)
            else None
        )
        value = read_console_input_or_function_key(
            f"Jira issue key ({valid_prefixes}; F1 README; F2 add organization; "
            f"F3 changelog; C create ticket): ",
            previous_value=previous_issue_key,
        )
        if value.upper() == "F1":
            view_readme()
            continue
        if value.upper() == "F2":
            add_organization_configuration()
            continue
        if value.upper() == "F3":
            view_changelog()
            continue
        if value.upper() == "F4":
            continue
        check_navigation(value)
        if value.upper() == "C":
            while True:
                prefix = get_required_input(
                    f"Azure DevOps prefix ({valid_prefixes}): "
                ).upper()
                configured_prefix = next(
                    (
                        item
                        for item in RUNTIME.config.ado_configs
                        if item.upper() == prefix
                    ),
                    None,
                )
                if configured_prefix:
                    break
                print_error(f"Choose one of the configured prefixes: {valid_prefixes}.")

            input_value = get_required_input(
                "ADO work item IDs (comma-separated) or text file path: "
            )
            work_item_ids = parse_bulk_work_item_ids(input_value)
            if not work_item_ids:
                print_error("No valid ADO work item IDs were found.")
                continue
            print(
                "Validated work item IDs: "
                + ", ".join(work_item_ids)
            )
            if len(work_item_ids) == 1:
                return {
                    "mode": "create",
                    "prefix": configured_prefix,
                    "work_item_id": work_item_ids[0],
                }
            return {
                "mode": "bulk_create",
                "prefix": configured_prefix,
                "work_item_ids": work_item_ids,
            }
        if not value:
            print_error("A Jira issue key is required.")
            continue
        return {"mode": "sync", "jira_issue_key": value}


def launch_windows_environment_variables():
    if os.name != "nt":
        print_error("Windows environment variables can only be opened on Windows.")
        return

    try:
        subprocess.run(
            ["rundll32.exe", "sysdm.cpl,EditEnvironmentVariables"],
            check=False,
        )
        print("Opened the Windows Environment Variables window.")
    except OSError as error:
        print_error(f"Could not open the environment variables editor: {error}")


def prompt_for_configuration():
    RUNTIME.logger.info("Initial configuration setup started.")
    print("\nInitial setup is required.")
    print("This will create a local config file and save it next to this script.")
    print("Your PATs and Jira token will stay in Windows environment variables.")

    ado_configs = {}
    while True:
        while True:
            while True:
                prefix = read_console_input_or_function_key(
                    "Azure DevOps Jira project-key prefix "
                    "(for example MBSD; F4 to save and continue): "
                ).strip().upper()
                check_navigation(prefix)
                if prefix == "F4":
                    if ado_configs:
                        break
                    print_error("Configure at least one organization before continuing.")
                    continue
                if not re.fullmatch(r"[A-Z][A-Z0-9]*", prefix):
                    print_error("Use letters and numbers, starting with a letter.")
                    continue
                if prefix in ado_configs:
                    print_error(f"The prefix {prefix} is already configured.")
                    continue
                break
            if prefix == "F4":
                break
            try:
                while True:
                    organization_url = get_required_input(
                        "Azure DevOps organization URL "
                        "(for example https://dev.azure.com/your-org): "
                    ).rstrip("/")
                    parsed_url = urlparse(organization_url)
                    if parsed_url.scheme in {"http", "https"} and parsed_url.netloc:
                        break
                    print_error("Enter a valid URL beginning with http:// or https://.")
            except NavigationBack:
                continue
            ado_configs[prefix] = {"organization_url": organization_url}
            print(
                f"Added {prefix}. Enter another organization or press F4 "
                "to save and continue."
            )
        try:
            while True:
                jira_base_url = get_required_input(
                    "Jira base URL (for example https://your-company.atlassian.net): "
                )
                try:
                    jira_email = get_required_input("Jira email address: ")
                    break
                except NavigationBack:
                    continue
            break
        except NavigationBack:
            continue

    configuration = {
        "ado_configs": ado_configs,
        "jira": {"base_url": jira_base_url, "email": jira_email},
    }
    CONFIG_PATH.write_text(json.dumps(configuration, indent=2), encoding="utf-8")
    RUNTIME.logger.info("Initial configuration saved.")
    print(f"Configuration saved to: {CONFIG_PATH}")


def ensure_environment_variables():
    required_vars = {"JIRA_API_TOKEN": "Jira API token"}
    for prefix in RUNTIME.config.ado_configs:
        required_vars[f"AZDO_{prefix.upper()}_PAT"] = f"{prefix} Azure DevOps PAT"

    missing = [name for name in required_vars if not os.environ.get(name)]
    if not missing:
        RUNTIME.logger.info("All required environment variables are available.")
        return

    RUNTIME.logger.warning("Missing %d required environment variable(s).", len(missing))
    print("\nMissing environment variables:")
    for name in missing:
        print(f"- {name} ({required_vars[name]})")

    print("\nCreate the required tokens if you do not already have them:")
    print("Jira API token:")
    print("1. Open https://id.atlassian.com/manage-profile/security/api-tokens")
    print("2. Select Create API token, enter a label, and create the token.")
    print("3. Copy it immediately; Atlassian will not show it again.")
    print("4. Store it as JIRA_API_TOKEN in Windows environment variables.")
    print("Azure DevOps PAT, once for each organization:")
    print("1. Sign in to the Azure DevOps organization.")
    print("2. Select your profile icon, then User settings > Personal access tokens.")
    print("3. Select New Token, enter a name and expiration date.")
    print("4. Choose the organization and use the minimum Work Items read access needed by this tool.")
    print("5. Create the PAT and copy it immediately; Azure DevOps will not show it again.")
    print("6. Store it as AZDO_<PREFIX>_PAT, using each configured prefix.")

    print("\nAdd the missing values in Windows:")
    print("1. Press the Windows key and search for 'environment variables'.")
    print("2. Open 'Edit the system environment variables'.")
    print("3. Select 'Environment Variables'.")
    print("4. Under User variables, select 'New'.")
    print("5. Enter each missing variable name exactly as listed above.")
    print("6. Enter the matching Jira API token or Azure DevOps PAT as its value.")
    print("7. Select OK on each window to save the changes.")
    print("8. Close and reopen PowerShell, Command Prompt, or VS Code.")

    if get_confirmation(
        "Open Windows Environment Variables now to add them? (yes/no): ",
        get_prompt_input,
    ):
        launch_windows_environment_variables()

    get_prompt_input("After you add the missing values, press Enter to continue...")


def ensure_setup():
    if not CONFIG_PATH.exists():
        RUNTIME.logger.info("Configuration file is missing; starting guided setup.")
        prompt_for_configuration()
        load_configuration()
        return

    try:
        load_configuration()
    except RuntimeError as error:
        RUNTIME.logger.error("Configuration check failed: %s", error)
        print(f"Configuration check failed: {error}")
        prompt_for_configuration()
        load_configuration()