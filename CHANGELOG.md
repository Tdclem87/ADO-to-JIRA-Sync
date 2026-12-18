# Changelog

Notable user-visible changes are recorded here for each release.

## [1.7.0] - Unreleased

### Added

- Opt-in unattended queue selection for at most one eligible item per ONSD
  and MBSD organization, with explicit project scopes and a shared run limit.
- Pattern-based redaction for synchronized text, new local records, and replayed
  ledger snapshots, including labeled account numbers, PINs, and passphrases;
  redacted legacy comment snapshots may require manual review.
- Attachment and embedded-image transfers are blocked and reported for manual
  review rather than downloaded, uploaded, or linked.
- Opt-in failure-only Microsoft 365 SMTP notification support with STARTTLS and OAuth 2.0.
- Safe SMTP connectivity diagnostics and a separately authorized single-test-email workflow.
- Durable run-ID notification suppression, bounded delivery retries, credential redaction, and grouped failure email formatting.
- Mocked regression coverage for notification success, failure, retry, timeout, and duplicate behavior.
- Opt-in Power Automate JSON-file failure notifications with atomic publication,
  durable duplicate suppression, and a notification-only safe retry command.
- Operator-approved Jira associations support multiple targets per ADO work
  item, with explicit exclusions and manual selection of one target at a time.
- Synchronization watermarks, comment review, and pending failures are tracked
  independently for each approved Jira target; unattended multi-target writes
  remain blocked.

### Fixed

- Uncertain Jira comment writes are reconciled by marker or blocked for manual
  review rather than automatically reposted, including after interrupted runs.
- SMTP failure notifications omit raw failure messages and unvalidated
  identifiers, using fixed summaries instead. Existing local records remain unchanged.
- Guard-aborted runs now record a terminal failure, preserve partial audit
  results, and send configured failure notifications before the abort propagates.
- Controlled-write audits flag potentially incomplete partial results after an
  in-progress run fails or is interrupted.
- Grouped-comment previews and reconciliation exclude attachment-only groups,
  matching the live posting behavior.
- Comment image links accept validated ADO attachment URL variants and preserve
  the first label when the same image is referenced more than once.
- Regression coverage confirms ambiguous tracked mappings remain blocked even
  when the work items are allowlisted for controlled writes.
- ADO work-item IDs are normalized for duplicate checks, and paginated Jira
  scans recognize leading-zero variants of durable labels and source URLs.
  Incomplete verification blocks issue creation or reuse.
- Manual and unattended synchronization share a serialized execution lock.
  Atomic Jira creation claims prevent concurrent local creation attempts and
  retain unresolved claims for review after uncertain outcomes.
- Queue rule documentation clarifies how to include project-specific terminal
  states such as `Deployed` without dropping the existing exclusions.
- Open-ended ADO revision timestamps use the revision's actual changed date;
  unverifiable dates block Jira creation before any issue is created. Creation
  preflights and reuses a fixed revision snapshot for grouped updates.
  Superseded revisions retain verified timestamps, and uncertain retries
  require review instead of risking duplicate updates.

### Security

- Description-image downloads are restricted to attachment URLs in the configured
  HTTPS ADO organization; external and data URLs are not downloaded.
- Notifications remain disabled until explicitly configured.
- SMTP passwords and access tokens are not stored in repository configuration.
- The controlled test workflow is limited to `tclements@i3verticals.com`.

## [1.6.0] - 2026-12-14

### Added

- Validated native ADF links to ADO work items in Jira descriptions and comments, without repeating the destination URL as visible text.
- Clickable OSC 8 ticket references in supported interactive terminals, with plain-text fallback for unattended and unsupported terminals.

### Changed

- Engineering comments preserve source paragraphs and lists, with a context-specific heading, bold author, and muted timestamp.
- Grouped Jira comments distinguish engineering comments, field updates, status changes, and attachments before secondary metadata.
- Jira comment field labels and synchronization metadata use clearer formatting. Formatting changes do not trigger reposts or rewrites of existing comments.
- README documents the ticket-link and comment presentation behavior.

### Testing

- All 216 offline regression tests pass. Generated description and comment ADF was validated against Atlassian's published schema.
- CLI startup verified with `--help`; no production Jira or ADO writes were performed.
- Confirmation prompt tests strip ANSI formatting before comparing text; green CLI prompt behavior is unchanged.

## [1.5.0] - 2026-12-13

### Added

- Jira metadata-driven issue-type and required-field configuration with explicitly approved, scoped field defaults and unattended create validation.
- Controlled unattended writes require an explicit organization/project/work-item allowlist, a per-run item limit, and fresh eligibility checks.
- Queue candidate classification, conservative synchronization watermarks, and discovery audit counts.

### Changed

- The Jira mapping wizard discovers ADO projects and work-item types and requires a listed type instead of accepting a work-item ID as free text.
- Assignment discovery recognizes two-word names in reversed ADO display-name format while retaining existing wildcard behavior.
- Unattended write approval requires a JSON boolean; preview reports writes disabled, and quiet unattended runs suppress routine console output.
- Rebranded the application from "ADO-to-JIRA-Sync" to "SyncForge". The app name, launcher header, logger, lock file, sync reference markers, scripts, and documentation now use the SyncForge brand. Product names (Azure DevOps, Jira) and existing configuration/ledger data are unchanged.
- Tracked work items remain monitored regardless of state, assignment, tags, or the legacy `include_synchronized` setting. The `i3v` tag matches exactly unless a wildcard is configured.
- Synchronization reconciles standalone and grouped event history before posting, including legacy markers and interrupted groups. Case-only Jira issue-key differences no longer create mapping conflicts.

### Migration

- Existing installations must copy `config.json`, `sync_ledger.sqlite3`, `queue_checkpoints.json`, `audit/`, `logs/`, `run_state.json`, and `work_item_comments.csv` from the old `ADO to JIRA` folder to the new `SyncForge` folder. No file contents need to be edited; environment variables and durable Jira labels are unchanged.
- Windows scheduled tasks and shortcuts pointing to `.\ADO to JIRA\clean_ado_to_jira_sync.py` must be updated to `.\SyncForge\syncforge.py`.

### Known issues

- Queue preview does not validate Jira create-field metadata; missing or invalid defaults are flagged at unattended creation preflight. Unsupported required-field schemas need manual review.
- Unknown historical group membership and conflicting mappings require manual review. Do not run concurrent writers against the same Jira issue.

## [1.4.0] - 2026-12-12

### Added

- Numbered command-line main menu with settings, help, recent results, bulk synchronization, and queue discovery.
- Bulk ADO work-item synchronization with comma-separated IDs and text-file input.
- Read-only ADO support queue discovery using WIQL rules, assignments, tags, synchronized items, checkpoints, and duplicate removal.
- Interactive support-queue rule builder and project discovery from configured Azure DevOps organizations.
- Case-insensitive assignment/tag matching with limited `*` wildcard patterns.
- A UI status check for support queue rules, credentials, organization/project scopes, and read-only test discovery.
- Support for opening local activity logs after queue or recent-sync errors.
- Intelligent Jira update grouping for comments, status, priority, field changes, attachments, and critical events.
- Ledger mappings for grouped comments and event-to-comment relationships.
- Jira ticket matching by ledger mapping and authoritative ADO label/source URL, including ambiguity and interrupted-creation recovery.
- Direct Azure DevOps work-item URLs in creation, reuse, synchronization, and bulk summary output.
- Unattended CLI preview and automated monitoring modes for Windows Task Scheduler or later VM/server deployment.
- Execution locking with stale-lock recovery and meaningful process exit codes.
- Explicit unattended Jira write approval in both configuration and the command line.
- Attachment size range-GET fallback after HEAD 401/403 or unsupported HEAD responses.

### Changed

- Intelligent update grouping is enabled by default for manual runs and merges status, priority, and technical-field updates for the same work item.
- Normal application startup checks Git and pip updates while preserving local tracked files.
- Existing local configuration files remain supported through optional configuration defaults.

### Fixed

- Startup now loads configuration before presenting the target prompt and no longer repeats the historical `RUNTIME.config` startup loop.
- Conflicting Jira mappings are not silently overwritten.
- Scheduled preview, write, overlap, interruption, and stale-lock behavior is covered by offline tests.

## [1.3.0] - 2026-12-11

### Changed

- Interactive prompt text is displayed in green, while validation and error text remains red.
- Required Jira field prompts use green text and remain visually separate from red Jira validation errors.
- Jira status and field-update comments now lead with the useful state or field changes.
- Field names are bold in bulleted "Updated fields" sections, while work item, revision, author, and timestamp metadata is displayed in muted gray.
- ADO comment bodies remain prominent, with created-by and created-date metadata displayed in muted gray.
- Legacy Jira comment formats remain supported for reconciliation so existing comments are not posted twice.

## [1.2.0] - 2026-12-11

### Added

- Opt-in Jira ticket creation from one Azure DevOps work item, with per-project issue-type mappings and ADO custom fields in the description.
- Duplicate detection for created tickets and a review/confirmation step before Jira issue creation.

### Changed

- Confirmation prompts display `yes/no` and accept `y` or `n` as well as the full words.
- Missing required Jira fields during ticket creation display available options in red and prompt for a value before retrying.
- Required-field error messages avoid repeating a field name already included by Jira.
- Required-field recovery supports Jira's documented `fields`-list create-metadata response.
- The Jira issue prompt no longer advertises the Up-arrow retry shortcut.
- ADO description and acceptance-criteria formatting is preserved when creating Jira tickets.

### Fixed

- Stale local mappings to deleted Jira tickets are removed so the linked ADO work item can be recreated.

## [1.1.1] - 2026-12-11

### Added

- The Jira issue prompt can restore the previous ticket with the Up arrow, including across launcher restarts.
- README instructions explain how to replace an expired Azure DevOps PAT.

### Changed

- Console failure messages are displayed in red, and Azure DevOps authentication failures now identify the relevant PAT variable and point to the README instructions.
- Windows launchers create a local Python environment, check for pip updates, and install requirements automatically.
- First-run setup collects organization prefixes and URLs until `F4` is pressed instead of asking for an organization count.
- Jira issue summaries and ADO work-item matches display automatically, followed by the preflight and a clear post-to-Jira confirmation.
- Generated Jira comments use clear headings, regular-weight details, and a muted sync-reference footer; older bracketed markers remain supported.
- Attachment uploads preserve original ADO filenames when available and infer missing extensions from the response content type.
- Sync rechecks recorded Jira comment IDs and restores deleted field or status comments when their ADO revision snapshot is available; missing ADO comments are reimported from ADO.
- Jira comment failures now include Jira's validation details in the run log and audit export.
- Jira sync-reference footers use the ADF `textColor` mark, avoiding Jira `INVALID_INPUT` errors when posting comments.

## [1.1.0] - 2026-10-09

### Added

- Replay-safe SQLite ledger records with source snapshots, Jira target IDs, and incremental recovery of pending field revisions.
- Bounded retries for transient Azure DevOps and Jira API failures, with reconciliation before retrying uncertain Jira writes.
- Per-run audit exports with sync decisions, run summaries, attachment URL mappings, and partial progress on failures.
- Detailed preflight listing planned comments, state and field changes, attachment outcomes, and large-payload warnings before requiring explicit `YES` confirmation.
- Run-correlated activity logs and configurable continue-on-error or stop-on-error reporting.
- Offline regression tests for retries, ledger exports, and revision recovery.

## [1.0.0] - 2026-10-09

### Added

- Automatic Git fast-forward updates from the Windows launcher.
- F1 README and F2 organization registration shortcuts.
- Jira comments for non-status Azure DevOps field updates, with duplicate detection.
- Plain-text formatting for HTML field values in update comments.
