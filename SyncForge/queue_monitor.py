import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ado_client
from config import validate_jira_associations
from models import RUNTIME
from network import call_with_retry


DEFAULT_CHECKPOINT_FILE = "queue_checkpoints.json"
DEFAULT_TERMINAL_STATES = ("resolved", "closed", "done", "completed", "removed")
CLASSIFICATIONS = (
    "NEW_CANDIDATE", "TRACKED_UPDATE", "UNCHANGED_TRACKED",
    "EXCLUDED_TERMINAL", "REVIEW_REQUIRED",
)


def classification_summary(candidates, errors, total_evaluated=None):
    summary = {
        "new_candidates": 0, "tracked_updates": 0, "unchanged_tracked": 0,
        "excluded_terminal": 0, "review_required": 0,
    }
    keys = dict(zip(CLASSIFICATIONS, summary))
    for candidate in candidates:
        summary[keys[candidate["classification"]]] += 1
    summary["total_evaluated"] = (
        len(candidates) if total_evaluated is None else total_evaluated
    )
    summary["discovery_failures"] = len(errors)
    return summary


def record_discovery(ledger, run_id, result):
    ledger.record_decision(
        run_id=run_id,
        jira_issue_key="QUEUE",
        event_type="queue_discovery",
        decision="incomplete" if result["errors"] else "completed",
        details={
            "summary": result["summary"],
            "candidates": [
                {
                    "organization_prefix": item["organization_prefix"],
                    "project": item["project"],
                    "work_item_id": item["work_item_id"],
                    "classification": item["classification"],
                    "reasons": item["reason_details"],
                    "jira_issue_keys": item.get("jira_issue_keys", []),
                    "jira_target_states": item.get("jira_target_states", {}),
                }
                for item in result["candidates"]
            ],
        },
    )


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


def _same_timestamp(first, second):
    try:
        values = [
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            for value in (first, second)
        ]
    except ValueError:
        return False
    return all(value.tzinfo is not None for value in values) and values[0] == values[1]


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


def _assignment_name_parts(pattern):
    parts = str(pattern).strip().split()
    if len(parts) == 2 and all(part.isalpha() for part in parts):
        return parts
    return None


def assignment_matches(value, pattern):
    if any(wildcard_match(item, pattern) for item in QueueMonitor._assigned_identity_values(value)):
        return True
    parts = _assignment_name_parts(pattern)
    if parts is None:
        return False
    display = value.get("displayName", "") if isinstance(value, dict) else value
    match = re.fullmatch(r"\s*([^\W\d_]+),\s*([^\W\d_]+)(?:\s+\([^()]*\))?\s*", str(display or ""))
    return bool(
        match
        and match.group(1).casefold() == parts[1].casefold()
        and match.group(2).casefold() == parts[0].casefold()
    )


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
            if not isinstance(data, dict):
                raise ValueError("Checkpoint file must contain a JSON object.")
            return data
        except (OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(f"Cannot load queue checkpoints from {self.path}: {error}") from error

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
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("workItems"), list):
            raise RuntimeError("Azure DevOps WIQL response is incomplete.")
        rows = payload["workItems"]
        if len(rows) >= 20000 or payload.get("continuationToken") or response.headers.get("x-ms-continuationtoken"):
            raise RuntimeError("Azure DevOps WIQL reached its result limit; narrow the queue rule.")
        if any(not isinstance(row, dict) or row.get("id") is None for row in rows):
            raise RuntimeError("Azure DevOps WIQL response contains an invalid work item.")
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
                "System.Tags,System.ChangedDate,System.Rev,System.WorkItemType"
            )
            try:
                response = call_with_retry(
                    RUNTIME.session.get,
                    url,
                    params={"ids": ",".join(str(item) for item in batch), "fields": fields},
                    auth=("", pat),
                    timeout=30,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("value"), list):
                    raise RuntimeError("Azure DevOps work-item response is incomplete.")
                items = {}
                for row in payload["value"]:
                    if not isinstance(row, dict):
                        raise RuntimeError("Azure DevOps returned an invalid work item.")
                    fields = row.get("fields", {}) or {}
                    work_item_id = row.get("id") or fields.get("System.Id")
                    if work_item_id is not None:
                        items[int(work_item_id)] = {
                            "id": int(work_item_id),
                            "fields": fields,
                        }
                        all_items[int(work_item_id)] = items[int(work_item_id)]
                missing = set(batch) - set(items)
                if missing:
                    raise RuntimeError(
                        f"Azure DevOps omitted {len(missing)} requested work item(s)."
                    )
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
            queue_terminal_states = queue_config.get("terminal_states", DEFAULT_TERMINAL_STATES)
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
                    "_terminal_states_lower": terminal_states,
                }
            )
        return normalized

    def discover(self, ado_configs, queue_config=None, advance_checkpoints=True):
        queue_config = queue_config if isinstance(queue_config, dict) else {}
        if not queue_config.get("enabled", True):
            return {"candidates": [], "errors": [], "checkpoints_advanced": [],
                    "summary": classification_summary([], [])}

        try:
            rules = self._normalized_rules(queue_config, ado_configs)
        except (TypeError, ValueError) as error:
            errors = [f"Invalid queue configuration ({type(error).__name__})."]
            return {"candidates": [], "errors": errors, "checkpoints_advanced": [],
                    "summary": classification_summary([], errors)}
        candidates = {}
        evaluated = set()
        errors = []
        raw_rules = queue_config.get("rules", [])
        enabled_count = (
            sum(1 for rule in raw_rules if isinstance(rule, dict) and rule.get("enabled", True))
            if isinstance(raw_rules, list) else 0
        )
        if (
            not isinstance(raw_rules, list)
            or any(not isinstance(rule, dict) for rule in raw_rules)
            or not rules
            or len(rules) != enabled_count
        ):
            errors.append("Every enabled queue rule must specify at least one ADO project.")
            return {"candidates": [], "errors": errors, "checkpoints_advanced": [],
                    "summary": classification_summary([], errors)}
        scope_success = {}
        tracking_cache = {}
        comment_fingerprints = {}
        discovery_started = datetime.now(timezone.utc)
        checkpoint_updates = {}
        try:
            loaded_checkpoints = self.checkpoint_store.load()
        except RuntimeError as error:
            message = f"Cannot load queue checkpoints ({type(error).__name__})."
            return {
                "candidates": [], "errors": [message], "checkpoints_advanced": [],
                "summary": classification_summary([], [message]),
            }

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
                    checkpoint = loaded_checkpoints.get(scope_key)
                    if checkpoint is None:
                        try:
                            lookback_days = int(rule["initial_lookback_days"])
                            if lookback_days <= 0:
                                raise ValueError("lookback must be positive")
                        except (TypeError, ValueError):
                            scope_success[scope_key] = False
                            errors.append(
                                f"{organization_url}/{project}: initial_lookback_days "
                                "must be a positive integer."
                            )
                            continue
                        changed_since = (
                            discovery_started - timedelta(days=lookback_days)
                        ).isoformat(timespec="seconds")
                    else:
                        if not isinstance(checkpoint, str):
                            scope_success[scope_key] = False
                            errors.append(f"{organization_url}/{project}: invalid discovery checkpoint.")
                            continue
                        try:
                            datetime.fromisoformat(checkpoint.replace("Z", "+00:00"))
                        except ValueError:
                            scope_success[scope_key] = False
                            errors.append(f"{organization_url}/{project}: invalid discovery checkpoint.")
                            continue
                        changed_since = checkpoint

                    base = (
                        "SELECT [System.Id] FROM WorkItems "
                        f"WHERE [System.TeamProject] = '{_escape_wiql(project)}'"
                    )

                    try:
                        for pattern in [*rule["assigned_users"], *rule["tags"]]:
                            validate_match_pattern(pattern)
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
                                    predicate = (
                                        "[System.AssignedTo] CONTAINS "
                                        f"'{_escape_wiql(literal)}'"
                                    )
                                    parts = _assignment_name_parts(user)
                                    if parts:
                                        name_terms = " AND ".join(
                                            "[System.AssignedTo] CONTAINS "
                                            f"'{_escape_wiql(part)}'"
                                            for part in parts
                                        )
                                        predicate = f"({predicate} OR ({name_terms}))"
                                    user_predicates.append(predicate)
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

                        synchronized_by_id = {}
                        if self.ledger:
                            cache_key = (organization_url.casefold(), str(configured).casefold())
                            if cache_key not in tracking_cache:
                                associations = validate_jira_associations(
                                    configured, ado_configs[configured].get("jira_associations", [])
                                )
                                tracking_cache[cache_key] = self.ledger.get_synchronized_work_items(
                                    organization_url, configured, approved_associations=associations
                                )
                            synchronized = tracking_cache[cache_key]
                            synchronized_by_id = {
                                int(item["work_item_id"]): item
                                for item in synchronized
                                if str(item.get("work_item_id", "")).isdigit()
                            }
                            synchronized_ids = sorted(synchronized_by_id)
                            for start in range(0, len(synchronized_ids), 200):
                                batch = synchronized_ids[start:start + 200]
                                ids = self._query_wiql(
                                    organization_url,
                                    project,
                                    pat,
                                    f"SELECT [System.Id] FROM WorkItems "
                                    f"WHERE [System.TeamProject] = '{_escape_wiql(project)}' "
                                    f"AND [System.Id] IN ({','.join(str(item) for item in batch)})",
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
                                raise RuntimeError(
                                    f"Azure DevOps omitted requested work item {work_item_id}."
                                )
                            fields = item["fields"]
                            evaluated.add(_identity(organization_url, project, work_item_id))
                            assignment_match = any(
                                assignment_matches(fields.get("System.AssignedTo"), pattern)
                                for pattern in rule["assigned_users"]
                            )
                            tag_values = self._tags(fields.get("System.Tags"))
                            matched_tags = [
                                tag_value
                                for tag_value in tag_values
                                for pattern in rule["tags"]
                                if (
                                    str(tag_value).casefold() == "i3v"
                                    if str(pattern).strip().casefold() == "i3v"
                                    else wildcard_match(tag_value, pattern)
                                )
                            ]
                            tag_match = bool(matched_tags)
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
                            tracking = (
                                synchronized_by_id.get(work_item_id)
                                if work_item_id in criterion_ids.get("previously_synchronized", set())
                                else None
                            )
                            if not tracking and not assignment_match and not tag_match:
                                continue
                            details = []
                            if assignment_match:
                                details.append("assigned_user")
                            details.extend(f"matching_tag:{tag.casefold()}" for tag in matched_tags)
                            details.extend(
                                reason for reason in reasons
                                if reason in {"previously_synchronized", "changed_since_checkpoint"}
                            )
                            states = None
                            state = str(fields.get("System.State") or "").strip()
                            if not state:
                                classification = "REVIEW_REQUIRED"
                                details.append("missing_state")
                                scope_success[scope_key] = False
                                errors.append(f"{organization_url}/{project}: work item {work_item_id} has no state.")
                            elif tracking:
                                revision = fields.get("System.Rev")
                                changed = fields.get("System.ChangedDate")
                                target_keys = tracking.get("jira_issue_keys") or (
                                    [tracking["jira_issue_key"]] if tracking.get("jira_issue_key") else []
                                )
                                if (
                                    tracking.get("review_required") or not target_keys
                                    or (tracking.get("approved_project") and
                                        tracking["approved_project"].casefold() != project.casefold())
                                ):
                                    classification = "REVIEW_REQUIRED"
                                    details.append("ambiguous_or_missing_jira_mapping")
                                elif revision is None or not changed:
                                    classification = "REVIEW_REQUIRED"
                                    details.append("missing_revision_or_changed_date")
                                    scope_success[scope_key] = False
                                    errors.append(
                                        f"{organization_url}/{project}: work item {work_item_id} "
                                        "has no revision or changed date."
                                    )
                                else:
                                    states = {}
                                    for target in target_keys:
                                        watermark = (
                                            tracking["target_watermarks"].get(target)
                                            if "target_watermarks" in tracking
                                            else tracking.get("watermark")
                                        ) or {}
                                        if not isinstance(watermark.get("comment_fingerprints"), dict):
                                            states[target] = "TRACKED_UPDATE"
                                            continue
                                        if identity not in comment_fingerprints:
                                            comments = ado_client.get_work_item_comments_for_project(
                                                organization_url, project, work_item_id, pat
                                            )
                                            comment_fingerprints[identity] = ado_client.comment_fingerprints(comments)
                                        current_comments = comment_fingerprints[identity]
                                        prior_comments = watermark["comment_fingerprints"]
                                        if any(
                                            current_comments.get(comment_id) != fingerprint
                                            for comment_id, fingerprint in prior_comments.items()
                                        ):
                                            states[target] = "REVIEW_REQUIRED"
                                        elif (
                                            current_comments == prior_comments
                                            and str(revision) == str(watermark.get("revision"))
                                            and _same_timestamp(changed, watermark.get("changed_date"))
                                        ):
                                            states[target] = "UNCHANGED_TRACKED"
                                        else:
                                            states[target] = "TRACKED_UPDATE"
                                    if "REVIEW_REQUIRED" in states.values():
                                        details.append("edited_or_removed_ado_comment")
                                    if "TRACKED_UPDATE" in states.values():
                                        classification = "TRACKED_UPDATE"
                                    elif "REVIEW_REQUIRED" in states.values():
                                        classification = "REVIEW_REQUIRED"
                                    else:
                                        classification = "UNCHANGED_TRACKED"
                            elif state.casefold() in rule["_terminal_states_lower"]:
                                classification = "EXCLUDED_TERMINAL"
                            else:
                                work_item_type = str(fields.get("System.WorkItemType") or "").strip()
                                mappings = ado_configs[configured].get("jira_issue_type_mappings", {})
                                mapped = isinstance(mappings, dict) and any(
                                    str(key).casefold() == work_item_type.casefold() and bool(value)
                                    for key, value in mappings.items()
                                )
                                if not work_item_type or not mapped:
                                    classification = "REVIEW_REQUIRED"
                                    details.append("missing_jira_issue_type_mapping")
                                    if not work_item_type:
                                        scope_success[scope_key] = False
                                        errors.append(
                                            f"{organization_url}/{project}: work item {work_item_id} "
                                            "has no work-item type."
                                        )
                                else:
                                    classification = "NEW_CANDIDATE"
                            existing = candidates.get(identity)
                            if existing:
                                existing["is_terminal"] = existing["is_terminal"] or (
                                    state.casefold() in rule["_terminal_states_lower"]
                                )
                                current_keys = {key.casefold() for key in (
                                    tracking.get("jira_issue_keys") or
                                    ([tracking["jira_issue_key"]] if tracking.get("jira_issue_key") else [])
                                )} if tracking else set()
                                existing_keys = {key.casefold() for key in (
                                    existing.get("jira_issue_keys") or
                                    ([existing["jira_issue_key"]] if existing.get("jira_issue_key") else [])
                                )}
                                if current_keys and existing_keys and current_keys != existing_keys:
                                    classification = "REVIEW_REQUIRED"
                                    details.append("conflicting_jira_mappings")
                                    existing["jira_target_states"] = {}
                                elif current_keys and not existing_keys and tracking.get("jira_issue_keys"):
                                    existing["jira_issue_keys"] = tracking["jira_issue_keys"]
                                    existing["jira_target_states"] = states or {}
                                    existing["organization_prefix"] = configured
                                elif tracking and tracking.get("jira_issue_keys") and existing_keys:
                                    if existing.get("jira_target_states", {}) != (states or {}):
                                        classification = "REVIEW_REQUIRED"
                                        details.append("conflicting_jira_target_states")
                                        existing["jira_target_states"] = {}
                                if tracking and tracking.get("jira_issue_key"):
                                    if (
                                        existing["jira_issue_key"]
                                        and existing["jira_issue_key"].casefold() != tracking["jira_issue_key"].casefold()
                                    ):
                                        classification = "REVIEW_REQUIRED"
                                        details.append("conflicting_jira_mappings")
                                    elif not existing["jira_issue_key"]:
                                        existing["jira_issue_key"] = tracking["jira_issue_key"]
                                        existing["organization_prefix"] = configured
                                existing["discovery_reason"] = sorted(
                                    set(existing["discovery_reason"]) | set(reasons)
                                )
                                if jurisdiction and jurisdiction not in existing["jurisdictions"]:
                                    existing["jurisdictions"].append(jurisdiction)
                                existing["reason_details"] = sorted(
                                    set(existing["reason_details"]) | set(details)
                                )
                                # A review or terminal decision from any rule is safer
                                # than automatically creating an issue.
                                priority = {
                                    "REVIEW_REQUIRED": 5, "TRACKED_UPDATE": 4,
                                    "UNCHANGED_TRACKED": 3, "EXCLUDED_TERMINAL": 2,
                                    "NEW_CANDIDATE": 1,
                                }
                                if priority[classification] > priority[existing["classification"]]:
                                    existing["classification"] = classification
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
                                    "is_terminal": state.casefold() in rule["_terminal_states_lower"],
                                    "tags": self._tags(fields.get("System.Tags")),
                                    "last_modified": fields.get("System.ChangedDate", ""),
                                    "discovery_reason": sorted(reasons),
                                    "reason_details": sorted(set(details)),
                                    "classification": classification,
                                    "jira_issue_key": tracking.get("jira_issue_key") if tracking else None,
                                    "jurisdictions": [jurisdiction] if jurisdiction else [],
                                }
                                if tracking and tracking.get("jira_issue_keys"):
                                    candidates[identity]["jira_issue_keys"] = tracking["jira_issue_keys"]
                                    candidates[identity]["jira_target_states"] = states or {}
                    except Exception as error:
                        scope_success[scope_key] = False
                        errors.append(
                            f"{organization_url}/{project}: "
                            f"Discovery failed ({type(error).__name__})."
                        )

                    if scope_success.get(scope_key, False):
                        checkpoint_updates[scope_key] = (
                            discovery_started.isoformat(timespec="seconds")
                        )

        for candidate in candidates.values():
            scope_key = "|".join(_identity(candidate["organization"], candidate["project"], ""))
            if not scope_success.get(scope_key, False):
                candidate["classification"] = "REVIEW_REQUIRED"
                candidate["reason_details"] = sorted(
                    set(candidate["reason_details"]) | {"incomplete_discovery"}
                )
        checkpoint_updates = {
            key: value
            for key, value in checkpoint_updates.items()
            if scope_success.get(key, False)
        }
        if checkpoint_updates and advance_checkpoints:
            self.checkpoint_store.save_scopes(checkpoint_updates)

        summary = classification_summary(list(candidates.values()), errors, len(evaluated))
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
            "checkpoints_advanced": sorted(checkpoint_updates) if advance_checkpoints else [],
            "summary": summary,
        }
