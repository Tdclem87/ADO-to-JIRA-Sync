import json
import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from redaction import redact_value
from transforms import normalize_ado_work_item_id


def _safe_details(details):
    return redact_value(details or {})


class SyncLedger:
    def __init__(self, database_path, audit_dir):
        self.database_path = Path(database_path)
        self.audit_dir = Path(audit_dir)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database_path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_events (
                source_org TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                jira_issue_key TEXT NOT NULL,
                status TEXT NOT NULL,
                target_id TEXT,
                details_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                run_id TEXT NOT NULL,
                PRIMARY KEY (
                    source_org, work_item_id, event_type, source_id, jira_issue_key
                )
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                jira_issue_key TEXT NOT NULL,
                source_org TEXT,
                work_item_id TEXT,
                event_type TEXT NOT NULL,
                source_id TEXT,
                decision TEXT NOT NULL,
                target_id TEXT,
                details_json TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS created_issues (
                source_org TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                project_key TEXT NOT NULL,
                jira_issue_key TEXT NOT NULL,
                marker TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_org, work_item_id, project_key)
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS grouped_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_org TEXT NOT NULL,
                project_key TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                jira_issue_key TEXT NOT NULL,
                marker TEXT NOT NULL,
                category TEXT NOT NULL,
                time_window TEXT NOT NULL,
                status TEXT NOT NULL,
                target_id TEXT,
                details_json TEXT NOT NULL,
                run_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (
                    source_org, project_key, work_item_id,
                    jira_issue_key, marker
                )
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS event_comment_mappings (
                source_org TEXT NOT NULL,
                project_key TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                jira_issue_key TEXT NOT NULL,
                event_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                group_marker TEXT NOT NULL,
                status TEXT NOT NULL,
                target_id TEXT,
                details_json TEXT NOT NULL,
                run_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (
                    source_org, project_key, work_item_id,
                    jira_issue_key, event_type, source_id, group_marker
                )
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS matching_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                source_org TEXT NOT NULL,
                ado_project TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                jira_issue_key TEXT,
                decision TEXT NOT NULL,
                authoritative_reference TEXT NOT NULL,
                candidates_json TEXT NOT NULL,
                details_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS jira_creation_claims (
                source_org TEXT NOT NULL,
                ado_project TEXT NOT NULL,
                work_item_id TEXT NOT NULL,
                jira_project TEXT NOT NULL,
                durable_marker TEXT NOT NULL,
                status TEXT NOT NULL,
                jira_issue_key TEXT,
                run_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (
                    source_org, ado_project, work_item_id, jira_project
                )
            )
            """
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_queue_events_org "
            "ON sync_events (rtrim(lower(source_org), '/'), status)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_queue_decisions_org "
            "ON sync_decisions (rtrim(lower(source_org), '/'), event_type)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_queue_matching_org "
            "ON matching_decisions (rtrim(lower(source_org), '/'))"
        )
        self.connection.commit()

    def get_created_issue(self, source_org, work_item_id, project_key):
        rows = self.connection.execute(
            """
            SELECT jira_issue_key, marker FROM created_issues
            WHERE source_org = ? AND ltrim(work_item_id, '0') = ? AND project_key = ? COLLATE NOCASE
            """,
            (source_org, normalize_ado_work_item_id(work_item_id), project_key),
        ).fetchall()
        if len({row["jira_issue_key"].casefold() for row in rows}) > 1:
            raise RuntimeError(
                f"Conflicting Jira mappings for ADO item {work_item_id}; manual review is required."
            )
        return dict(rows[0]) if rows else None

    def record_matching_decision(
        self,
        run_id,
        source_org,
        ado_project,
        work_item_id,
        jira_issue_key,
        decision,
        authoritative_reference,
        candidates=None,
        details=None,
    ):
        self.connection.execute(
            """
            INSERT INTO matching_decisions (
                run_id, source_org, ado_project, work_item_id, jira_issue_key,
                decision, authoritative_reference, candidates_json,
                details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                source_org,
                ado_project,
                str(work_item_id),
                jira_issue_key,
                decision,
                authoritative_reference,
                json.dumps(candidates or [], ensure_ascii=False),
                json.dumps(_safe_details(details), ensure_ascii=False, default=str),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.connection.commit()

    def set_creation_claim(
        self,
        source_org,
        ado_project,
        work_item_id,
        jira_project,
        durable_marker,
        status,
        jira_issue_key=None,
        run_id="",
    ):
        self.connection.execute(
            """
            INSERT INTO jira_creation_claims (
                source_org, ado_project, work_item_id, jira_project,
                durable_marker, status, jira_issue_key, run_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (
                source_org, ado_project, work_item_id, jira_project
            ) DO UPDATE SET
                durable_marker = excluded.durable_marker,
                status = excluded.status,
                jira_issue_key = excluded.jira_issue_key,
                run_id = excluded.run_id,
                updated_at = excluded.updated_at
            """,
            (
                source_org,
                ado_project,
                str(work_item_id),
                jira_project,
                durable_marker,
                status,
                jira_issue_key,
                run_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.connection.commit()

    def try_begin_creation(
        self, source_org, ado_project, work_item_id, jira_project, durable_marker,
        run_id, stale_claim=None,
    ):
        work_item_id = normalize_ado_work_item_id(work_item_id)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(
                """
                SELECT * FROM jira_creation_claims
                WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
                  AND lower(ado_project) = lower(?)
                  AND ltrim(work_item_id, '0') = ?
                  AND lower(jira_project) = lower(?)
                """,
                (source_org, ado_project, work_item_id, jira_project),
            ).fetchall()
            if rows:
                if len(rows) != 1 or stale_claim is None or dict(rows[0]) != stale_claim:
                    return False
                row = rows[0]
                self.connection.execute(
                    """
                    UPDATE jira_creation_claims
                    SET source_org = ?, ado_project = ?, work_item_id = ?, jira_project = ?,
                        durable_marker = ?, status = 'creating', jira_issue_key = NULL,
                        run_id = ?, updated_at = ?
                    WHERE source_org = ? AND ado_project = ? AND work_item_id = ?
                      AND jira_project = ?
                    """,
                    (source_org, ado_project, work_item_id, jira_project, durable_marker,
                     run_id, datetime.now(timezone.utc).isoformat(),
                     row["source_org"], row["ado_project"], row["work_item_id"], row["jira_project"]),
                )
            else:
                if stale_claim is not None:
                    return False
                self.connection.execute(
                    """
                    INSERT INTO jira_creation_claims (
                        source_org, ado_project, work_item_id, jira_project,
                        durable_marker, status, jira_issue_key, run_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'creating', NULL, ?, ?)
                    """,
                    (source_org, ado_project, work_item_id, jira_project, durable_marker,
                     run_id, datetime.now(timezone.utc).isoformat()),
                )
        return True

    def get_creation_claim(
        self,
        source_org,
        ado_project,
        work_item_id,
        jira_project,
    ):
        rows = self.connection.execute(
            """
            SELECT * FROM jira_creation_claims
            WHERE source_org = ? AND ado_project = ? AND ltrim(work_item_id, '0') = ?
              AND jira_project = ?
            """,
            (
                source_org,
                ado_project,
                normalize_ado_work_item_id(work_item_id),
                jira_project,
            ),
        ).fetchall()
        if len(rows) > 1:
            raise RuntimeError(
                f"Conflicting creation claims for ADO item {work_item_id}; manual review is required."
            )
        return dict(rows[0]) if rows else None

    def get_synchronized_work_items(self, source_org, project_key=None, approved_associations=None):
        if approved_associations and not project_key:
            raise ValueError("Approved Jira associations require a Jira project key.")
        where = "WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')"
        parameters = [source_org]
        if project_key and not approved_associations:
            where += " AND project_key = ? COLLATE NOCASE"
            parameters.append(project_key)
        rows = self.connection.execute(
            f"""
            SELECT work_item_id, project_key, jira_issue_key
            FROM created_issues
            {where}
            """,
            parameters,
        ).fetchall()
        items = {}
        approved_ids = {
            normalize_ado_work_item_id(association["work_item_id"])
            for association in approved_associations or []
        }
        foreign_evidence = set()

        def add_mapping(work_item_id, key, jira_issue_key, authoritative=False):
            work_item_id = normalize_ado_work_item_id(work_item_id)
            if project_key and str(key).casefold() != str(project_key).casefold():
                if str(work_item_id) in approved_ids:
                    foreign_evidence.add(str(work_item_id))
                return
            identity = (str(work_item_id), str(key).casefold())
            entry = items.setdefault(identity, {
                "work_item_id": str(work_item_id),
                "project_key": key,
                "jira_issue_keys": {},
                "authoritative_keys": set(),
                "weak_jira_issue_keys": {},
                "review_required": False,
                "target_watermarks": {},
            })
            if jira_issue_key:
                normalized = jira_issue_key.casefold()
                existing = entry["jira_issue_keys"].get(normalized)
                if (
                    existing is None
                    or (authoritative and normalized not in entry["authoritative_keys"])
                    or (
                        normalized not in entry["authoritative_keys"]
                        and jira_issue_key.isupper() and not existing.isupper()
                    )
                ):
                    entry["jira_issue_keys"][normalized] = jira_issue_key
                if authoritative:
                    entry["authoritative_keys"].add(normalized)
            return entry

        for row in rows:
            add_mapping(row["work_item_id"], row["project_key"], row["jira_issue_key"], True)
        event_rows = self.connection.execute(
            """
            SELECT DISTINCT work_item_id, jira_issue_key, status
            FROM sync_events
            WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
              AND status IN ('posted', 'reconciled', 'existing', 'no_changes',
                             'uploaded', 'uploaded_existing', 'linked')
            """,
            (source_org,),
        ).fetchall()
        for row in event_rows:
            jira_key = row["jira_issue_key"]
            key, separator, _ = jira_key.rpartition("-")
            if separator:
                if row["status"] == "no_changes":
                    entry = add_mapping(row["work_item_id"], key, None)
                    if entry is not None:
                        entry["weak_jira_issue_keys"].setdefault(jira_key.casefold(), jira_key)
                else:
                    add_mapping(row["work_item_id"], key, jira_key)
        claim_rows = self.connection.execute(
            """
            SELECT work_item_id, jira_project, jira_issue_key, status
            FROM jira_creation_claims
            WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
              AND status IN ('creating', 'created_ledger_pending', 'created')
            """,
            (source_org,),
        ).fetchall()
        for row in claim_rows:
            entry = add_mapping(
                row["work_item_id"], row["jira_project"], row["jira_issue_key"], True
            )
            if entry is not None and (not row["jira_issue_key"] or row["status"] != "created"):
                entry["review_required"] = True
        matching_rows = self.connection.execute(
            """
            SELECT m.work_item_id, m.ado_project, m.jira_issue_key,
                   m.decision, m.candidates_json
            FROM matching_decisions AS m
            JOIN (
                SELECT MAX(id) AS id FROM matching_decisions
                WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
                GROUP BY ltrim(work_item_id, '0'), lower(ado_project)
            ) AS latest ON latest.id = m.id
            """,
            (source_org,),
        ).fetchall()
        for row in matching_rows:
            if row["decision"] not in {"ambiguous_match", "matching_failure"}:
                continue
            keys = json.loads(row["candidates_json"])
            if row["jira_issue_key"]:
                keys.append(row["jira_issue_key"])
            prefixes = {
                key.rpartition("-")[0] for key in keys
                if isinstance(key, str) and "-" in key
            }
            if normalize_ado_work_item_id(row["work_item_id"]) in approved_ids and any(
                key.casefold() != project_key.casefold() for key in prefixes
            ):
                foreign_evidence.add(normalize_ado_work_item_id(row["work_item_id"]))
            if project_key and (not prefixes or any(
                key.casefold() == project_key.casefold() for key in prefixes
            )):
                entry = add_mapping(row["work_item_id"], project_key, None)
                if entry is not None:
                    candidate_keys = {
                        key.casefold() for key in keys if isinstance(key, str)
                    }
                    case_only_match = (
                        row["decision"] == "ambiguous_match"
                        and len(candidate_keys) == 1
                        and candidate_keys == set(entry["jira_issue_keys"])
                    )
                    if not case_only_match:
                        entry["review_required"] = True
        for association in approved_associations or []:
            entry = add_mapping(association["work_item_id"], project_key, None)
            if entry is not None:
                entry["approved_association"] = association
        watermark_rows = self.connection.execute(
            """
            SELECT d.work_item_id, d.jira_issue_key, d.decision, d.details_json,
                   latest.was_completed
            FROM sync_decisions AS d
            JOIN (
                SELECT MAX(id) AS id,
                       MAX(CASE WHEN decision = 'completed' THEN 1 ELSE 0 END) AS was_completed
                FROM sync_decisions
                WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
                  AND event_type = 'queue_watermark'
                GROUP BY ltrim(work_item_id, '0'), lower(jira_issue_key)
            ) AS latest ON latest.id = d.id
            ORDER BY d.id
            """,
            (source_org,),
        ).fetchall()
        for row in watermark_rows:
            key, separator, _ = row["jira_issue_key"].rpartition("-")
            if separator:
                if (
                    project_key and key.casefold() != project_key.casefold()
                    and normalize_ado_work_item_id(row["work_item_id"]) in approved_ids
                ):
                    foreign_evidence.add(normalize_ado_work_item_id(row["work_item_id"]))
                identity = (normalize_ado_work_item_id(row["work_item_id"]), key.casefold())
                entry = (
                    add_mapping(row["work_item_id"], key, row["jira_issue_key"])
                    if row["decision"] == "completed" or row["was_completed"]
                    else items.get(identity)
                )
                if entry is None and (not project_key or key.casefold() == project_key.casefold()):
                    entry = add_mapping(row["work_item_id"], key, None)
                    entry["review_required"] = True
                if entry is not None:
                    entry["weak_jira_issue_keys"].setdefault(
                        row["jira_issue_key"].casefold(), row["jira_issue_key"]
                    )
                    watermark = (
                        json.loads(row["details_json"]) if row["decision"] == "completed" else None
                    )
                    entry["watermark"] = watermark
                    entry["target_watermarks"][row["jira_issue_key"].casefold()] = watermark

        pending_rows = self.connection.execute(
            """
            SELECT DISTINCT work_item_id, jira_issue_key
            FROM (
                SELECT work_item_id, jira_issue_key, status,
                       ROW_NUMBER() OVER (
                           PARTITION BY ltrim(work_item_id, '0'), event_type, source_id, lower(jira_issue_key)
                           ORDER BY updated_at DESC, rowid DESC
                       ) AS event_rank
                FROM sync_events
                WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
            )
            WHERE event_rank = 1
              AND status NOT IN ('posted', 'reconciled', 'existing', 'no_changes',
                                 'uploaded', 'uploaded_existing', 'linked')
            """,
            (source_org,),
        ).fetchall()
        for row in pending_rows:
            key, separator, _ = row["jira_issue_key"].rpartition("-")
            if (
                separator and project_key and key.casefold() != project_key.casefold()
                and normalize_ado_work_item_id(row["work_item_id"]) in approved_ids
            ):
                foreign_evidence.add(normalize_ado_work_item_id(row["work_item_id"]))
            entry = items.get((normalize_ado_work_item_id(row["work_item_id"]), key.casefold()))
            if separator and entry is not None:
                entry["watermark"] = None
                entry["target_watermarks"][row["jira_issue_key"].casefold()] = None
                entry["weak_jira_issue_keys"].setdefault(
                    row["jira_issue_key"].casefold(), row["jira_issue_key"]
                )

        results = []
        for entry in items.values():
            keys = entry.pop("jira_issue_keys")
            authoritative_keys = entry.pop("authoritative_keys")
            weak_keys = entry.pop("weak_jira_issue_keys")
            target_watermarks = entry.pop("target_watermarks")
            association = entry.pop("approved_association", None)
            if association is None:
                entry["jira_issue_key"] = next(iter(keys.values())) if len(keys) == 1 else None
                entry["review_required"] = (
                    entry["review_required"] or len(keys) != 1
                    or bool(set(weak_keys) - set(keys))
                )
            else:
                approved = association["jira_issue_keys"]
                known = {key.casefold() for key in approved}
                excluded = {key.casefold() for key in association["excluded_jira_issue_keys"]}
                entry["review_required"] = entry["review_required"] or bool(
                    (set(keys) | set(weak_keys)) - known - excluded
                ) or bool(authoritative_keys & excluded) or (
                    entry["work_item_id"] in foreign_evidence
                )
                entry["jira_issue_keys"] = approved
                entry["approved_project"] = association["project"]
                entry["jira_issue_key"] = approved[0] if len(approved) == 1 else None
                entry["target_watermarks"] = {
                    key: target_watermarks.get(key.casefold()) for key in approved
                }
                if len(approved) == 1:
                    entry["watermark"] = entry["target_watermarks"][approved[0]]
            results.append(entry)
        return results

    def save_created_issue(
        self, source_org, work_item_id, project_key, jira_issue_key, marker
    ):
        self.connection.execute(
            """
            INSERT INTO created_issues (
                source_org, work_item_id, project_key, jira_issue_key, marker, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (source_org, work_item_id, project_key) DO UPDATE SET
                jira_issue_key = excluded.jira_issue_key,
                marker = excluded.marker,
                updated_at = excluded.updated_at
            """,
            (
                source_org,
                str(work_item_id),
                project_key,
                jira_issue_key,
                marker,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.connection.commit()

    def save_verified_mapping(
        self,
        source_org,
        work_item_id,
        project_key,
        jira_issue_key,
        marker,
    ):
        existing = self.get_created_issue(
            source_org,
            work_item_id,
            project_key,
        )
        if existing:
            if existing["jira_issue_key"].casefold() != jira_issue_key.casefold():
                raise RuntimeError(
                    f"Conflicting Jira mapping for ADO {source_org}/{work_item_id}: "
                    f"ledger has {existing['jira_issue_key']} but found "
                    f"{jira_issue_key}."
                )
            return
        self.save_created_issue(
            source_org,
            work_item_id,
            project_key,
            jira_issue_key,
            marker,
        )

    def delete_created_issue(
        self, source_org, work_item_id, project_key, jira_issue_key
    ):
        self.connection.execute(
            """
            DELETE FROM created_issues
            WHERE source_org = ? AND ltrim(work_item_id, '0') = ? AND project_key = ?
              AND jira_issue_key = ?
            """,
            (source_org, normalize_ado_work_item_id(work_item_id), project_key, jira_issue_key),
        )
        self.connection.commit()

    def _legacy_grouped_marker(self, marker):
        """Derive the legacy ADO_TO_JIRA_GROUP marker from a SYNCFORGE_GROUP marker."""
        if "SYNCFORGE_GROUP" in marker:
            return marker.replace("SYNCFORGE_GROUP", "ADO_TO_JIRA_GROUP")
        return None

    def get_grouped_comment(
        self, source_org, project_key, work_item_id, jira_issue_key, marker
    ):
        row = self.connection.execute(
            """
            SELECT * FROM grouped_comments
            WHERE source_org = ? AND project_key = ? AND work_item_id = ?
              AND jira_issue_key = ? COLLATE NOCASE AND marker = ?
            """,
            (
                source_org,
                project_key,
                str(work_item_id),
                jira_issue_key,
                marker,
            ),
        ).fetchone()
        if row is None:
            # Backward compatibility: look up legacy ADO_TO_JIRA_GROUP markers
            # written by prior versions before the SyncForge rebrand.
            legacy_marker = self._legacy_grouped_marker(marker)
            if legacy_marker:
                row = self.connection.execute(
                    """
                    SELECT * FROM grouped_comments
                    WHERE source_org = ? AND project_key = ? AND work_item_id = ?
                      AND jira_issue_key = ? COLLATE NOCASE AND marker = ?
                    """,
                    (
                        source_org,
                        project_key,
                        str(work_item_id),
                        jira_issue_key,
                        legacy_marker,
                    ),
                ).fetchone()
        if row is None:
            return None
        group = dict(row)
        group["details"] = redact_value(json.loads(group.pop("details_json")))
        return group

    def get_issue_group_history(self, jira_issue_key):
        groups = []
        for row in self.connection.execute(
            "SELECT * FROM grouped_comments WHERE jira_issue_key = ? COLLATE NOCASE",
            (jira_issue_key,),
        ):
            group = dict(row)
            group["details"] = redact_value(json.loads(group.pop("details_json")))
            groups.append(group)
        mappings = [
            dict(row) for row in self.connection.execute(
                "SELECT * FROM event_comment_mappings WHERE jira_issue_key = ? COLLATE NOCASE",
                (jira_issue_key,),
            )
        ]
        return groups, mappings

    def get_work_item_sync_events(self, source_org, work_item_id, jira_issue_key):
        events = []
        for row in self.connection.execute(
                """
                SELECT event_type, source_id, status, target_id, details_json
                FROM sync_events
                WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
                  AND work_item_id = ? AND jira_issue_key = ? COLLATE NOCASE
                ORDER BY updated_at DESC, rowid DESC
                """,
                (source_org, str(work_item_id), jira_issue_key),
        ):
            event = dict(row)
            event["details"] = redact_value(json.loads(event.pop("details_json")))
            events.append(event)
        return events

    def complete_grouped_comment(
        self,
        source_org,
        project_key,
        work_item_id,
        jira_issue_key,
        marker,
        category,
        time_window,
        status,
        target_id=None,
        details=None,
        run_id="",
    ):
        now = datetime.now(timezone.utc).isoformat()
        self.connection.execute(
            """
            INSERT INTO grouped_comments (
                source_org, project_key, work_item_id, jira_issue_key, marker,
                category, time_window, status, target_id, details_json, run_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (
                source_org, project_key, work_item_id, jira_issue_key, marker
            ) DO UPDATE SET
                category = excluded.category,
                time_window = excluded.time_window,
                status = excluded.status,
                target_id = excluded.target_id,
                details_json = excluded.details_json,
                run_id = excluded.run_id,
                updated_at = excluded.updated_at
            """,
            (
                source_org,
                project_key,
                str(work_item_id),
                jira_issue_key,
                marker,
                category,
                time_window,
                status,
                target_id,
                json.dumps(_safe_details(details), ensure_ascii=False, default=str),
                run_id,
                now,
            ),
        )
        self.connection.commit()

    def map_group_event(
        self,
        source_org,
        project_key,
        work_item_id,
        jira_issue_key,
        event_type,
        source_id,
        group_marker,
        status,
        target_id=None,
        details=None,
        run_id="",
    ):
        self.connection.execute(
            """
            INSERT INTO event_comment_mappings (
                source_org, project_key, work_item_id, jira_issue_key,
                event_type, source_id, group_marker, status, target_id,
                details_json, run_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (
                source_org, project_key, work_item_id, jira_issue_key,
                event_type, source_id, group_marker
            ) DO UPDATE SET
                status = excluded.status,
                target_id = excluded.target_id,
                details_json = excluded.details_json,
                run_id = excluded.run_id,
                updated_at = excluded.updated_at
            """,
            (
                source_org,
                project_key,
                str(work_item_id),
                jira_issue_key,
                event_type,
                str(source_id),
                group_marker,
                status,
                target_id,
                json.dumps(_safe_details(details), ensure_ascii=False, default=str),
                run_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.connection.commit()

    def get_event(
        self, source_org, work_item_id, event_type, source_id, jira_issue_key
    ):
        row = self.connection.execute(
            """
            SELECT * FROM sync_events
            WHERE source_org = ? AND work_item_id = ? AND event_type = ?
              AND source_id = ? AND jira_issue_key = ? COLLATE NOCASE
            ORDER BY updated_at DESC
            """,
            (source_org, str(work_item_id), event_type, str(source_id), jira_issue_key),
        ).fetchone()
        if row is None:
            return None
        event = dict(row)
        event["details"] = redact_value(json.loads(event.pop("details_json")))
        return event

    def get_comment_events_with_missing_targets(
        self, source_org, work_item_id, jira_issue_key, existing_target_ids
    ):
        rows = self.connection.execute(
            """
            SELECT event_type, source_id, status, target_id, details_json
            FROM sync_events
            WHERE source_org = ? AND work_item_id = ? AND jira_issue_key = ? COLLATE NOCASE
              AND event_type IN ('fields', 'state')
              AND status IN ('posted', 'reconciled', 'existing')
            """,
            (source_org, str(work_item_id), jira_issue_key),
        ).fetchall()
        existing_target_ids = {str(target_id) for target_id in existing_target_ids}
        missing_events = []
        for row in rows:
            event = dict(row)
            if (
                event["target_id"]
                and str(event["target_id"]) in existing_target_ids
            ):
                continue
            event["details"] = redact_value(json.loads(event.pop("details_json")))
            missing_events.append(event)
        return missing_events

    def complete_event(
        self,
        source_org,
        work_item_id,
        event_type,
        source_id,
        jira_issue_key,
        status,
        target_id=None,
        details=None,
        run_id="",
    ):
        self.connection.execute(
            """
            INSERT INTO sync_events (
                source_org, work_item_id, event_type, source_id, jira_issue_key,
                status, target_id, details_json, updated_at, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (
                source_org, work_item_id, event_type, source_id, jira_issue_key
            ) DO UPDATE SET
                status = excluded.status,
                target_id = excluded.target_id,
                details_json = excluded.details_json,
                updated_at = excluded.updated_at,
                run_id = excluded.run_id
            """,
            (
                source_org,
                str(work_item_id),
                event_type,
                str(source_id),
                jira_issue_key,
                status,
                target_id,
                json.dumps(_safe_details(details), ensure_ascii=False, default=str),
                datetime.now(timezone.utc).isoformat(),
                run_id,
            ),
        )
        self.connection.commit()

    def claim_description_image_upload(
        self, source_org, work_item_id, source_id, jira_issue_key, filename, run_id
    ):
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                """
                SELECT jira_issue_key, status FROM sync_events
                WHERE source_org = ? AND work_item_id = ? AND event_type = 'attachment'
                  AND source_id = ? AND jira_issue_key = ? COLLATE NOCASE
                """,
                (source_org, str(work_item_id), str(source_id), jira_issue_key),
            ).fetchone()
            if row and row["status"] != "failed":
                self.connection.rollback()
                return False
            if row:
                self.connection.execute(
                    """
                    DELETE FROM sync_events
                    WHERE source_org = ? AND work_item_id = ? AND event_type = 'attachment'
                      AND source_id = ? AND jira_issue_key = ?
                    """,
                    (source_org, str(work_item_id), str(source_id), row["jira_issue_key"]),
                )
            self.connection.execute(
                """
                INSERT INTO sync_events
                (source_org, work_item_id, event_type, source_id, jira_issue_key,
                 status, target_id, details_json, updated_at, run_id)
                VALUES (?, ?, 'attachment', ?, ?, 'upload_pending', NULL, ?, ?, ?)
                """,
                (
                    source_org, str(work_item_id), str(source_id), jira_issue_key,
                    json.dumps(_safe_details({"filename": filename})), datetime.now(timezone.utc).isoformat(),
                    run_id,
                ),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def record_decision(
        self,
        run_id,
        jira_issue_key,
        event_type,
        decision,
        source_org=None,
        work_item_id=None,
        source_id=None,
        target_id=None,
        details=None,
    ):
        self.connection.execute(
            """
            INSERT INTO sync_decisions (
                run_id, created_at, jira_issue_key, source_org, work_item_id,
                event_type, source_id, decision, target_id, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                datetime.now(timezone.utc).isoformat(),
                jira_issue_key,
                source_org,
                str(work_item_id) if work_item_id is not None else None,
                event_type,
                str(source_id) if source_id is not None else None,
                decision,
                target_id,
                json.dumps(_safe_details(details), ensure_ascii=False, default=str),
            ),
        )
        self.connection.commit()

    def get_prepared_revision_timestamp(self, source_org, work_item_id, project_key, revision):
        row = self.connection.execute(
            """
            SELECT details_json FROM sync_decisions
            WHERE rtrim(lower(source_org), '/') = rtrim(lower(?), '/')
              AND work_item_id = ? AND lower(target_id) = lower(?)
              AND event_type = 'creation_revision_timestamp'
              AND source_id = ? AND decision = 'prepared'
            ORDER BY id DESC LIMIT 1
            """,
            (source_org, str(work_item_id), project_key, str(revision)),
        ).fetchone()
        return json.loads(row["details_json"]).get("changed_date") if row else None

    def get_field_revisions_to_check(
        self, source_org, work_item_id, jira_issue_key, latest_revision
    ):
        latest_revision = int(latest_revision or 0)
        if latest_revision <= 1:
            return []

        rows = self.connection.execute(
            """
            SELECT source_id, status FROM sync_events
            WHERE source_org = ? AND work_item_id = ? AND event_type = 'fields'
              AND jira_issue_key = ? COLLATE NOCASE
            ORDER BY updated_at DESC, rowid DESC
            """,
            (source_org, str(work_item_id), jira_issue_key),
        ).fetchall()
        completed_revisions = set()
        seen_revisions = set()
        completed_statuses = {"posted", "reconciled", "existing", "no_changes"}
        for row in rows:
            try:
                revision = int(row["source_id"])
            except (TypeError, ValueError):
                continue
            if revision in seen_revisions:
                continue
            seen_revisions.add(revision)
            if row["status"] in completed_statuses:
                completed_revisions.add(revision)

        for revision in range(2, latest_revision + 1):
            if revision not in completed_revisions:
                return list(range(revision, latest_revision + 1))
        return []

    def summarize_run(self, run_id):
        rows = self.connection.execute(
            """
            SELECT event_type, decision, COUNT(*) AS total
            FROM sync_decisions WHERE run_id = ?
            GROUP BY event_type, decision
            """,
            (run_id,),
        ).fetchall()
        counts = {
            (row["event_type"], row["decision"]): row["total"] for row in rows
        }

        def count(event_type, decisions):
            return sum(counts.get((event_type, decision), 0) for decision in decisions)

        return {
            "posted_comments": count("comment", {"posted", "reconciled"}),
            "posted_status_comments": count("state", {"posted", "reconciled"}),
            "skipped_status_updates": count(
                "state", {"skipped_existing", "skipped_ledger"}
            ),
            "posted_field_update_comments": count("fields", {"posted", "reconciled"}),
            "skipped_field_revisions": count(
                "fields", {"skipped_existing", "skipped_ledger"}
            ),
            "uploaded_attachments": count("attachment", {"uploaded"}),
            "existing_attachments": count("attachment", {"uploaded_existing"}),
            "linked_attachments": count("attachment", {"linked"}),
            "skipped_duplicates": count(
                "comment", {"skipped_existing", "skipped_ledger"}
            ),
        }

    def export_run(self, run_id):
        rows = self.connection.execute(
            """
            SELECT created_at, jira_issue_key, source_org, work_item_id,
                   event_type, source_id, decision, target_id, details_json
            FROM sync_decisions WHERE run_id = ? ORDER BY id
            """,
            (run_id,),
        ).fetchall()
        decisions = []
        for row in rows:
            decision = dict(row)
            decision["details"] = redact_value(json.loads(decision.pop("details_json")))
            decisions.append(decision)

        attachment_rows = self.connection.execute(
            """
            SELECT source_org, work_item_id, source_id, status, target_id,
                   details_json
            FROM sync_events
            WHERE run_id = ? AND event_type = 'attachment'
              AND status IN ('uploaded', 'uploaded_existing', 'linked')
            ORDER BY updated_at
            """,
            (run_id,),
        ).fetchall()
        attachment_url_mapping = []
        for row in attachment_rows:
            attachment = dict(row)
            details = redact_value(json.loads(attachment.pop("details_json")))
            attachment_url_mapping.append(
                {
                    "source_url": attachment["source_id"],
                    "jira_url": details.get("content_url")
                    or attachment["source_id"],
                    "filename": details.get("filename"),
                    "delivery": attachment["status"],
                    "jira_target_id": attachment["target_id"],
                    "source_org": attachment["source_org"],
                    "work_item_id": attachment["work_item_id"],
                }
            )

        run_summary = next(
            (
                decision["details"]
                for decision in reversed(decisions)
                if decision["event_type"] == "run"
            ),
            {},
        )
        queue_discovery = next(
            (
                decision["details"]
                for decision in reversed(decisions)
                if decision["event_type"] == "queue_discovery"
            ),
            None,
        )
        controlled_write = next(
            (
                deepcopy(decision["details"])
                for decision in reversed(decisions)
                if decision["event_type"] == "controlled_write"
            ),
            None,
        )
        if controlled_write is not None:
            created_claims = self.connection.execute(
                """
                SELECT jira_issue_key FROM jira_creation_claims
                WHERE run_id = ? AND status IN ('created', 'created_ledger_pending')
                  AND jira_issue_key IS NOT NULL
                """,
                (run_id,),
            ).fetchall()
            created = controlled_write["issues_created"]
            for claim in created_claims:
                if claim["jira_issue_key"] not in created:
                    created.append(claim["jira_issue_key"])
            controlled_write["grouped_comment_results"] = [
                dict(row) for row in self.connection.execute(
                    """
                    SELECT jira_issue_key, work_item_id, marker, status, target_id
                    FROM grouped_comments WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchall()
            ]
            final_run = next(
                (decision for decision in reversed(decisions)
                 if decision["event_type"] == "run" and decision["jira_issue_key"] in
                 {"UNATTENDED", "FAILED", "INTERRUPTED"}),
                None,
            )
            if final_run is not None:
                controlled_write["final_status"] = final_run["decision"]
                if (
                    controlled_write["status"] in {"started", "processing"}
                    and final_run["decision"] in {"failed", "interrupted"}
                ):
                    controlled_write["status"] = final_run["decision"]
                    controlled_write["partial_results_may_be_incomplete"] = True
            else:
                controlled_write["final_status"] = controlled_write["status"]

        export_path = self.audit_dir / f"sync-{run_id}.json"
        temporary_path = export_path.with_suffix(".tmp")
        temporary_path.write_text(
            json.dumps(
                redact_value({
                    "run_id": run_id,
                    "summary": run_summary,
                    "decisions": decisions,
                    "attachment_url_mapping": attachment_url_mapping,
                    "queue_discovery": queue_discovery,
                    "controlled_write": controlled_write,
                }),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        temporary_path.replace(export_path)
        return export_path

    def close(self):
        self.connection.close()