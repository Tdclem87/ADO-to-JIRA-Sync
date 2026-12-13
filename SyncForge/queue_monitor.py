import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from models import RUNTIME
from network import call_with_retry


DEFAULT_CHECKPOINT_FILE = "queue_checkpoints.json"


def validate_match_pattern(pattern):
    pattern = str(pattern).strip()
    if not pattern:
        raise ValueError("Match pattern cannot be empty.")
    if len(pattern) > 100:
        raise ValueError("Match pattern cannot exceed 100 characters.")
    if pattern.count("*") > 2:
        raise ValueError("A match pattern can contain at most two '*' wildcards.")
    if any(character in pattern for character in ("?", "[", "]")):
        raise ValueError("Only '*' wildcards are supported.")
    if pattern.strip("*") == "":
        raise ValueError("Match pattern must contain text.")
    return pattern


def wildcard_match(value, pattern):
    try:
        pattern = validate_match_pattern(pattern)
    except ValueError:
        return False
    value = str(value or "").strip().casefold()
    pattern = pattern.strip().casefold()
    if "*" not in pattern:
        return pattern in value
    regex = "^" + ".*".join(
        re.escape(part) for part in pattern.split("*")
    ) + "$"
    return re.fullmatch(regex, value) is not None


def _escape_wiql(value):
    """Escape a value for use in a WIQL query by doubling single quotes."""
    return str(value).replace("'", "''")


def _date_from_timestamp(timestamp):
    """Convert an ISO timestamp to a date-only string YYYY-MM-DD for WIQL queries.

    Azure DevOps WIQL [System.ChangedDate] does not accept time components
    when using date precision. This function strips the time portion so the
    WIQL query uses date-only comparison.
    """
    if not timestamp:
        return ""
    # Handle full ISO timestamp with time
    if "T" in timestamp:
        # Take just the date portion: "2026-12-06T06:59:54+00:00" -> "2026-12-06"
        date_part = timestamp.split("T")[0]
        # Remove timezone if present: "2026-12-06+00:00" -> "2026-12-06"
        if "+" in date_part or date_part.count("-") == 2:
            date_part = date_part.split("+")[0]
        return date_part
    # Already a date string or other format
    return str(timestamp)[:10]


def _date_from_timestamp(timestamp):
    """Convert an ISO timestamp to a date-only string YYYY-MM-DD for WIQL queries.

    Azure DevOps WIQL [System.ChangedDate] does not accept time components
    when using date precision. This function strips the time portion so the
    WIQL query uses date-only comparison.
    """
    if not timestamp:
        return ""
    # Handle full ISO timestamp with time
    if "T" in timestamp:
        # Take just the date portion: "2026-12-06T06:59:54+00:00" -> "2026-12-06"
        date_part = timestamp.split("T")[0]
        # Remove timezone if present: "2026-12-06+00:00" -> "2026-12-06"
        if "+" in date_part or date_part.count("-") == 2:
            date_part = date_part.split("+")[0]
        return date_part
    # Already a date string or other format
    return str(timestamp)[:10]


def _url_encode_project(project):
    """URL-encode a project name for use in an Azure DevOps API path.

    Azure DevOps project names can contain spaces and special characters.
    This function encodes the project name for the URL path while the original
    name is used for WIQL queries (which use single-quote quoting).
    """
    return urllib.parse.quote(str(project), safe="")


def _identity(organization_url, project, work_item_id):
    return (
        organization_url.rstrip("/").casefold(),
        str(project).casefold(),
        str(work_item_id),
    )


class QueueCheckpointStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self, organization_url, project):
        data = self.load()
        key = "|".join(_identity(organization_url, project, ""))
        value = data.get(key)
        if isinstance(value, str):
            return value
        return None

    def save_scopes(self, updates):
        data = self.load()
        data.update(updates)
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(self.path)


class QueueMonitor:
    def __init__(self, ledger=None, checkpoint_path=None):
        self.ledger = ledger
        self.checkpoint_store = QueueCheckpointStore(
            checkpoint_path or (
                Path(__file__).resolve().parent / DEFAULT_CHECKPOINT_FILE
            )
        )

    def _query_wiql(self, organization_url, project, pat, wiql):
        encoded_project = _url_encode_project(project)
        url = (
            f"{organization_url.rstrip('/')}/{encoded_project}/_apis/wit/wiql"
            "?api-version=7.1"
        )
        response = call_with_retry(
            RUNTIME.session.post,
            url,
            json={"query": wiql},
            auth=("", pat),
            timeout=30,
        )
        try:
            response.raise_for_status()
        except Exception as error:
            # Capture the response body for debugging without exposing tokens
            response_body = ""
            if hasattr(error, "response") and error.response is not None:
                try:
                    # Strip sensitive data from the response body
                    body = error.response.text
                    # Remove any authorization headers or token-like patterns
                    response_body = body[:2000]  # Limit size
                except Exception:
                    response_body = "<unable to read response body>"
            raise RuntimeError(
                f"Azure DevOps WIQL query failed: {error}\n"
                f"Response: {response_body}"
            ) from error
        payload = response.json()
        rows = payload.get("workItems", []) if isinstance(payload, dict) else []
        return [
            int(row["id"])
            for row in rows
            if isinstance(row, dict) and row.get("id") is not None
        ]

    def _fetch_work_items(self, organization_url, project, pat, work_item_ids):
        if not work_item_ids:
            return {}
        encoded_project = _url_encode_project(project)
        # Azure DevOps API supports batch fetching; split into chunks to avoid
        # excessively long query-string URLs. Use 200 as the batch size, which
        # is well within typical URL/query limits and Azure DevOps limits.
        batch_size = 200
        all_items = {}
        # Process in batches
        for i in range(0, len(work_item_ids), batch_size):
            batch = work_item_ids[i : i + batch_size]
            url = (
                f"{organization_url.rstrip('/')}/{encoded_project}/_apis/wit/workitems"
                "?api-version=7.1"
            )
            fields = (
                "System.Id,System.Title,System.AssignedTo,System.State,"
                "System.Tags,System.ChangedDate"
            )
            try:
                response = call_with_retry(
                    RUNTIME.session.get,
                    url,
                    params={"ids": ",".join(str(item) for item in batch), "fields": fields},
                    auth=("", pat),
                    timeout=30,
                )
                try:
                    response.raise_for_status()
                except Exception as error:
                    # Capture the response body for debugging without exposing tokens
                    response_body = ""
                    if hasattr(error, "response") and error.response is not None:
                        try:
                            body = error.response.text
                            response_body = body[:2000]  # Limit size
                        except Exception:
                            response_body = "<unable to read response body>"
                    raise RuntimeError(
                        f"Azure DevOps work items fetch failed (batch {i // batch_size + 1}): {error}\n"
                        f"Response: {response_body}"
                    ) from error
                payload = response.json()
                items = {}
                for row in payload.get("value", []) if isinstance(payload, dict) else []:
                    fields = row.get("fields", {}) or {}
                    work_item_id = row.get("id") or fields.get("System.Id")
                    if work_item_id is not None:
                        items[int(work_item_id)] = {
                            "id": int(work_item_id),
                            "fields": fields,
                        }
                        all_items[int(work_item_id)] = items[int(work_item_id)]
            except RuntimeError:
                # Re-raise to be handled by the caller, but don't advance checkpoint
                raise
        return all_items

    @staticmethod
    def _assigned_name(value):
        if isinstance(value, dict):
            return (
                value.get("displayName")
                or value.get("uniqueName")
                or value.get("id")
                or ""
            )
        return str(value or "")

    @staticmethod
    def _assigned_identity_values(value):
        if isinstance(value, dict):
            return [
                str(item).strip()
                for item in (
                    value.get("displayName"),
                    value.get("uniqueName"),
                    value.get("id"),
                )
                if item is not None and str(item).strip()
            ]
        return [str(value).strip()] if value is not None and str(value).strip() else []

    @staticmethod
    def _tags(value):
        if not value:
            return []
        return [
            tag.strip()
            for tag in str(value).split(";")
            if tag.strip()
        ]

    def _normalized_rules(self, queue_config, ado_configs):
        rules = queue_config.get("rules", [])
        if not isinstance(rules, list):
            return []

        normalized = []
        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("enabled", True):
                continue

            prefixes = rule.get("organization_prefixes")
            if prefixes is None:
                prefixes = [rule.get("organization_prefix")]
            if isinstance(prefixes, str):
                prefixes = [prefixes]
            prefixes = [item for item in (prefixes or []) if item]
            if not prefixes:
                prefixes = list(ado_configs)

            projects = rule.get("projects")
            if projects is None:
                projects = [rule.get("project")]
            if isinstance(projects, str):
                projects = [projects]
            projects = [item for item in (projects or []) if item]
            if not projects:
                continue

            # Get terminal states filter (queue-level default, per-rule override)
            queue_terminal_states = queue_config.get("terminal_states", []) if isinstance(queue_config, dict) else []
            if isinstance(queue_terminal_states, str):
                queue_terminal_states = [queue_terminal_states]
            rule_terminal_states = rule.get("terminal_states", [])
            if isinstance(rule_terminal_states, str):
                rule_terminal_states = [rule_terminal_states]
            # Use rule-specific terminal_states if configured, otherwise queue-level default
            terminal_states = rule_terminal_states if rule_terminal_states else queue_terminal_states
            # Normalize to lowercase for comparison
            terminal_states = [str(s).lower().strip() for s in (terminal_states or []) if str(s).strip()]
            # Store the original case for reference but use lowercase for matching
            rule["_terminal_states_lower"] = terminal_states

            prefixes = [item for item in (prefixes or []) if item]
            if not projects:
                continue

            assigned_users = rule.get("assigned_users", [])
            if isinstance(assigned_users, str):
                assigned_users = [assigned_users]
            tags = rule.get("tags", [])
            if isinstance(tags, str):
                tags = [tags]
            normalized.append(
                {
                    "prefixes": prefixes,
                    "projects": projects,
                    "jurisdiction": rule.get("jurisdiction"),
                    "assigned_users": assigned_users,
                    "tags": tags,
                    "monitor_changed_since_checkpoint": bool(
                        rule.get("monitor_changed_since_checkpoint", True)
                    ),
                    "include_synchronized": bool(
                        rule.get("include_synchronized", True)
                    ),
                    "initial_lookback_days": rule.get("initial_lookback_days", 30),
                    "_terminal_states_lower": rule.get("_terminal_states_lower", []),
                }
            )
        return normalized

    def discover(self, ado_configs, queue_config=None):
        queue_config = queue_config if isinstance(queue_config, dict) else {}
        if not queue_config.get("enabled", True):
            return {"candidates": [], "errors": [], "checkpoints_advanced": []}

        rules = self._normalized_rules(queue_config, ado_configs)
        candidates = {}
        errors = []
        scope_success = {}
        discovery_started = datetime.now(timezone.utc)
        checkpoint_updates = {}
        loaded_checkpoints = self.checkpoint_store.load()

        for rule in rules:
            jurisdiction = rule["jurisdiction"]
            for prefix in rule["prefixes"]:
                configured = next(
                    (
                        item
                        for item in ado_configs
                        if str(item).casefold() == str(prefix).casefold()
                    ),
                    None,
                )
                if configured is None:
                    errors.append(
                        f"Organization prefix '{prefix}' is not configured."
                    )
                    continue
                organization_url = ado_configs[configured]["organization_url"].rstrip("/")
                pat = os.environ.get(f"AZDO_{str(configured).upper()}_PAT")
                if not pat:
                    errors.append(
                        f"Missing Azure DevOps PAT environment variable "
                        f"AZDO_{str(configured).upper()}_PAT."
                    )
                    continue

                for project in rule["projects"]:
                    scope_key = "|".join(
                        _identity(organization_url, project, "")
                    )
                    scope_success.setdefault(scope_key, True)

                    criterion_ids = {}
                    checkpoint = self.checkpoint_store.get(
                        organization_url,
                        project,
                    )
                    if checkpoint is None:
                        try:
                            lookback_days = max(
                                1,
                                int(rule["initial_lookback_days"]),
                            )
                        except (TypeError, ValueError):
                            lookback_days = 30
                        changed_since = (
                            discovery_started - timedelta(days=lookback_days)
                        ).isoformat(timespec="seconds")
                    else:
                        changed_since = checkpoint

                    base = (
                        "SELECT [System.Id] FROM WorkItems "
                        f"WHERE [System.TeamProject] = '{_escape_wiql(project)}'"
                        + ((
                            " AND [System.State] NOT IN "
                            + str(tuple(rule["_terminal_states_lower"]))
                            if rule.get("_terminal_states_lower")
                            else ""
                        ))
                    )

                    try:
                        if rule["assigned_users"]:
                            user_predicates = []
                            for user in rule["assigned_users"]:
                                try:
                                    validate_match_pattern(user)
                                except ValueError:
                                    continue
                                literal = max(
                                    (part for part in str(user).split("*") if part),
                                    key=len,
                                    default="",
                                )
                                if literal:
                                    user_predicates.append(
                                        "[System.AssignedTo] CONTAINS "
                                        f"'{_escape_wiql(literal)}'"
                                    )
                            if not user_predicates:
                                ids = []
                            else:
                                ids = self._query_wiql(
                                    organization_url,
                                    project,
                                    pat,
                                    f"{base} AND ({' OR '.join(user_predicates)})",
                                )
                            criterion_ids.setdefault("assignment", set()).update(ids)

                        if rule["tags"]:
                            for tag in rule["tags"]:
                                try:
                                    validate_match_pattern(tag)
                                except ValueError:
                                    continue
                                literal = max(
                                    (part for part in str(tag).split("*") if part),
                                    key=len,
                                    default="",
                                )
                                if not literal:
                                    continue
                                ids = self._query_wiql(
                                    organization_url,
                                    project,
                                    pat,
                                    f"{base} AND [System.Tags] CONTAINS "
                                    f"'{_escape_wiql(literal)}'",
                                )
                                criterion_ids.setdefault("tag", set()).update(ids)

                        if rule["monitor_changed_since_checkpoint"]:
                            ids = self._query_wiql(
                                organization_url,
                                project,
                                pat,
                                f"{base} AND [System.ChangedDate] >= "
                                f"'{_date_from_timestamp(changed_since)}'",
                            )
                            criterion_ids.setdefault(
                                "changed_since_checkpoint",
                                set(),
                            ).update(ids)

                        if rule["include_synchronized"] and self.ledger:
                            synchronized = self.ledger.get_synchronized_work_items(
                                organization_url,
                                configured,
                            )
                            synchronized_ids = [
                                int(item["work_item_id"])
                                for item in synchronized
                                if str(item["work_item_id"]).isdigit()
                            ]
                            if synchronized_ids:
                                # Build WIQL without state filter so previously synchronized
                                # items remain eligible regardless of current ADO state
                                ids = self._query_wiql(
                                    organization_url,
                                    project,
                                    pat,
                                    f"SELECT [System.Id] FROM WorkItems "
                                    f"WHERE [System.TeamProject] = '{_escape_wiql(project)}' "
                                    f"AND [System.Id] IN ({','.join(str(item) for item in synchronized_ids)})",
                                )
                                criterion_ids.setdefault(
                                    "previously_synchronized",
                                    set(),
                                ).update(ids)

                        discovered_ids = sorted(
                            set().union(*(criterion_ids.values()))
                            if criterion_ids
                            else set()
                        )
                        work_items = self._fetch_work_items(
                            organization_url,
                            project,
                            pat,
                            discovered_ids,
                        )
                        for work_item_id in discovered_ids:
                            item = work_items.get(work_item_id)
                            if not item:
                                continue
                            fields = item["fields"]
                            assigned_values = self._assigned_identity_values(
                                fields.get("System.AssignedTo")
                            )
                            assignment_match = any(
                                wildcard_match(assigned_value, pattern)
                                for assigned_value in assigned_values
                                for pattern in rule["assigned_users"]
                            )
                            tag_values = self._tags(fields.get("System.Tags"))
                            tag_match = any(
                                wildcard_match(tag_value, pattern)
                                for tag_value in tag_values
                                for pattern in rule["tags"]
                            )
                            identity = _identity(
                                organization_url,
                                project,
                                work_item_id,
                            )
                            reasons = []
                            for reason, ids in criterion_ids.items():
                                if work_item_id not in ids:
                                    continue
                                if reason == "assignment" and not assignment_match:
                                    continue
                                if reason == "tag" and not tag_match:
                                    continue
                                reasons.append(reason)
                            if not reasons:
                                continue
                            existing = candidates.get(identity)
                            if existing:
                                existing["discovery_reason"] = sorted(
                                    set(existing["discovery_reason"]) | set(reasons)
                                )
                                if jurisdiction and jurisdiction not in existing["jurisdictions"]:
                                    existing["jurisdictions"].append(jurisdiction)
                            else:
                                assigned_to = self._assigned_name(
                                    fields.get("System.AssignedTo")
                                )
                                candidates[identity] = {
                                    "organization": organization_url,
                                    "organization_prefix": configured,
                                    "project": project,
                                    "work_item_id": work_item_id,
                                    "title": fields.get("System.Title", ""),
                                    "assigned_user": assigned_to,
                                    "state": fields.get("System.State", ""),
                                    "tags": self._tags(fields.get("System.Tags")),
                                    "last_modified": fields.get("System.ChangedDate", ""),
                                    "discovery_reason": sorted(reasons),
                                    "jurisdictions": [jurisdiction] if jurisdiction else [],
                                }
                    except Exception as error:
                        scope_success[scope_key] = False
                        errors.append(
                            f"{organization_url}/{project}: "
                            f"{type(error).__name__}: {error}"
                        )

                    if scope_success.get(scope_key, False):
                        checkpoint_updates[scope_key] = (
                            discovery_started.isoformat(timespec="seconds")
                        )

        checkpoint_updates = {
            key: value
            for key, value in checkpoint_updates.items()
            if scope_success.get(key, False)
        }
        if checkpoint_updates:
            self.checkpoint_store.save_scopes(checkpoint_updates)

        return {
            "candidates": sorted(
                candidates.values(),
                key=lambda item: (
                    item["organization"].casefold(),
                    item["project"].casefold(),
                    item["work_item_id"],
                ),
            ),
            "errors": errors,
            "checkpoints_advanced": sorted(checkpoint_updates),
        }
