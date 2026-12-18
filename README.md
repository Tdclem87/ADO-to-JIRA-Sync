# SyncForge

This project copies Azure DevOps work item comments and attachments into Jira issues.

## Repository layout

This repo is intentionally split into public-safe and local-only files:

- `syncforge.py` - launcher-compatible CLI entry point
- `cli.py` - command-line startup and top-level error handling
- `config.py` - configuration, first-run setup, logging, and run-state persistence
- `ado_client.py` and `jira_client.py` - Azure DevOps and Jira API operations
- `transforms.py` - comment, attachment, and field-value transformations
- `models.py` - application configuration and shared runtime state
- `sync_service.py` - synchronization workflow and posting orchestration
- `menu.py` - numbered command-line menu and Settings workflows
- `queue_monitor.py` - read-only ADO WIQL queue discovery
- `update_grouper.py` - fixed-window Jira update grouping
- `run_lock.py` - unattended execution locking and stale-lock recovery
- `config.example.json` - example configuration template
- `README.md` - public documentation
- `Run SyncForge.cmd` - Windows launcher and Command Prompt fallback
- `SyncForge.ps1` - preferred persistent PowerShell launcher
- `Update SyncForge.cmd` and `Update SyncForge.ps1` - update a checkout without replacing local configuration or runtime data
- `VERSION` - current application version
- `CHANGELOG.md` - user-visible changes by release
- `config.json` - local configuration file with your actual org URLs and Jira email

Keep the local working script and local config file off Git. The public repo should only contain the safe, shareable versions.

## Requirements

- Python 3.9 or newer
- Access to the Azure DevOps organizations you want to sync
- Jira Cloud access
- One Jira API token
- One Azure DevOps PAT per configured organization prefix
- Optional Power Automate file or Microsoft 365 SMTP failure notifications

## Install

On Windows, double-click [`Run SyncForge.cmd`](./SyncForge/Run%20SyncForge.cmd). The launcher creates a local Python environment, checks for pip updates at startup, and installs the required packages automatically on first start or when `requirements.txt` changes. If the pip update check fails, the launcher warns and continues; a failed requirements install is retried at the next start. You do not need to run a package-install command. Python 3.9 or newer must be installed.

Run the offline regression tests from the repository root with:

```powershell
python -m unittest discover -s ".\SyncForge\tests"
```

## What the sync does

- Reads comments and attachments from Azure DevOps work items.
- Posts each work item's current state, last changed-by identity, and last changed timestamp into a Jira status comment.
- Posts a separate Jira comment with before-and-after values when non-status fields change in the latest Azure DevOps revision.
- Converts HTML descriptions and engineering comments into Jira-native formatting, preserving paragraphs and lists.
- Uploads work item attachments and comment-linked screenshots to Jira using ADO's original filenames when available, adding an extension from the response content type when needed.
- Streams attachment downloads and uploads instead of loading entire files into memory.
- Optionally transfers supported ADO description images as Jira attachments after approval.
- Reuses one HTTP session per run for connection pooling.
- Stores a clickable Jira link when an attachment exceeds the configured size limit.
- Uses sync markers and ledger records to reconcile existing posts, reimports ADO comments still present in ADO but missing from Jira, and checks recorded Jira IDs to restore deleted status/field comments. Attachment uploads are tracked by ADO source URL.
- Supports multiple Azure DevOps organizations using configurable Jira prefixes.
- Writes the retrieved comments to `work_item_comments.csv` for review.

Jira descriptions and newly posted comments link back to the ADO work item using
the recognizable link text `View ADO Work Item <id>`; the destination URL is not
repeated as visible text. New engineering comments preserve source paragraphs
and lists, show the author in bold, and display the timestamp as secondary
metadata. Grouped comments distinguish comments, field changes, and status
changes before sync metadata. Formatting changes do not trigger reposts
or rewrites of existing comments, and synchronization markers are preserved.
Interactive Windows Terminal, PowerShell hosted in Windows Terminal, and VS Code
terminals display clickable ticket references. Other terminals and unattended
runs use plain text. Links open only when activated; SyncForge does not launch a
browser for them. URLs containing credentials or authentication parameters
are not made clickable.

## Power Automate failure notifications

Notifications are disabled by default. To use Power Automate instead of SMTP,
set the following in a local configuration file, replacing the example with an
existing absolute path to the OneDrive-synchronized folder watched by the flow:

```json
"notifications": {
  "enabled": true,
  "provider": "power_automate_file",
  "file": { "output_directory": "C:\\Path\\To\\OneDrive\\SyncForgeAlerts" },
  "failure_only": true
}
```

Successful runs, including successful previews, and ordinary `REVIEW_REQUIRED`
candidates do not generate alerts. Failed previews can generate alerts. This
provider does not use SMTP. The process must be able to write to the output
folder, its parent (for temporary staging), and the configuration file's
directory (for a local notification outbox). Use a dedicated watched folder;
do not watch its parent recursively. Temporary files are written and flushed in
the parent, then published atomically without overwriting an existing file.
The parent and output folder must be on the same filesystem. The local outbox
is `notification_file_outbox.sqlite3` beside the selected configuration file;
keep it private and retain it to prevent duplicate alerts, even if the flow
moves or deletes the published JSON. Do not put it in Git or reset it to retry.

Point the existing OneDrive for Business **When a file is created** trigger at
the output folder. Pass **Get file content** to **Parse JSON**, using this schema:

```json
{
  "type": "object",
  "properties": {
    "schema_version": { "type": "string" },
    "run_id": { "type": "string" },
    "timestamp": { "type": "string" },
    "status": { "type": "string" },
    "failure_category": { "type": "string" },
    "summary": { "type": "string" },
    "affected_work_items": { "type": "array", "items": { "type": "string" } },
    "jira_issues": { "type": "array", "items": { "type": "string" } },
    "recommended_action": { "type": "string" },
    "audit_path": { "type": "string" }
  },
  "required": [
    "schema_version", "run_id", "timestamp", "status", "failure_category",
    "summary", "affected_work_items", "jira_issues", "recommended_action",
    "audit_path"
  ],
  "additionalProperties": false
}
```

All fields are present. Unavailable identifiers default to empty arrays and an
unavailable audit path to an empty string. Identifiers are included only when
available in run state and valid; the arrays are not a complete audit. A
nonempty `audit_path` is relative to the installed `SyncForge` application
directory, not the OneDrive folder, and is not itself uploaded. Failure
descriptions are selected from fixed safe summaries instead of raw exception
messages. Example, using synthetic data:

```json
{
  "schema_version": "1.0",
  "run_id": "0123456789abcdef0123456789abcdef",
  "timestamp": "2026-12-16T12:00:00+00:00",
  "status": "failed",
  "failure_category": "Incomplete discovery",
  "summary": "Queue discovery did not complete; review the audit and activity log.",
  "affected_work_items": ["208108"],
  "jira_issues": ["PROJ-123"],
  "recommended_action": "Review the activity log and audit file, correct the failing prerequisite, and rerun only after confirming no duplicate Jira writes occurred.",
  "audit_path": ""
}
```

The local notification outcome is logged separately from the sync outcome.
Publishing a file does not confirm OneDrive synchronization, flow execution, or
email delivery. Verify those separately with an explicitly approved controlled
test; no live flow or email test is performed automatically. The OneDrive
connector's file-created trigger may miss events during high change volumes;
monitor the folder and flow and make the flow idempotent by `run_id`. If startup
configuration fails, SyncForge attempts to recover the top-level notification
settings. An alert cannot be generated if those settings or their location cannot
be safely recovered, including when the file is not UTF-8. Audit and activity
logs may contain more sensitive details than the alert.

If staging fails before publication, correct the folder or permissions and retry
only the stored notification (using the same `--config` if applicable):

```powershell
python .\SyncForge\syncforge.py --retry-file-notification <run_id>
```

This command does not run synchronization or connect to ADO/Jira. It retries
only a known pre-publication failure. A `published` or `duplicate_suppressed`
result succeeds. An `uncertain` or `conflict` result requires manual review of
the destination, OneDrive and flow history; a file may already have been
consumed, so it is not automatically recreated. Do not delete the outbox or
rerun synchronization merely to resend an alert. If the outbox itself could not
be written, there may be no stored alert to retry.

## Microsoft 365 SMTP failure notifications

SyncForge can send one failure-only email per run through Microsoft 365 SMTP.
Successful runs, zero-candidate runs, and ordinary manual-review candidates
remain silent.

The example configuration is:

```json
"notifications": {
  "enabled": false,
  "provider": "microsoft365_smtp",
  "recipient": "tclements@i3verticals.com",
  "sender": "tclements@i3verticals.com",
  "smtp": {
    "host": "smtp.office365.com",
    "port": 587,
    "starttls": true,
    "authentication": "oauth2"
  },
  "failure_only": true
}
```

Microsoft 365 SMTP AUTH must be authorized for the tenant and mailbox. Configure
the OAuth application using the existing organization's Microsoft Entra process.
Do not store passwords or access tokens in `config.json` or Git.

Optional environment variables:

- `MS365_TENANT_ID` - Microsoft Entra tenant ID
- `MS365_SMTP_CLIENT_ID` - registered OAuth application/client ID
- `MS365_SMTP_CLIENT_SECRET` - confidential-client secret, only when approved
- `MS365_SMTP_TOKEN_CACHE` - optional local token-cache path

Run the safe connectivity diagnostic; it does not send email or transmit
credentials:

```powershell
python .\SyncForge\syncforge.py --smtp-diagnostic
```

After OAuth authorization and tenant SMTP AUTH permission are verified, perform
one explicit controlled test:

```powershell
python .\SyncForge\syncforge.py --smtp-test-email
```

The test workflow only permits the configured test recipient
`tclements@i3verticals.com`. It does not enable recurring notifications.
SMTP acceptance is reported separately from confirmed mailbox receipt.

If administrator consent, application registration, SMTP AUTH, conditional
access, or mailbox policy is unavailable, leave notifications disabled and use
the approved organizational fallback. Do not bypass policy or retry blocked
authentication repeatedly.

## Versioning

The current development version is **1.7.0** (unreleased), stored in the
repository-root `VERSION` file and shown in the startup log. Versions follow Semantic Versioning
(`MAJOR.MINOR.PATCH`): increase MAJOR for incompatible changes, MINOR for
backward-compatible features, and PATCH for backward-compatible fixes. Add
user-visible changes to `CHANGELOG.md` under the matching version before
releasing it.

## First-time setup

When you run the script for the first time, it will detect whether a configuration file is missing and prompt you to set it up.

The script asks for the following organization information repeatedly, without asking for an organization count:

- the Jira project-key prefix for each organization, such as `MBSD` or `ONSD`
- the Azure DevOps URL for each organization

Press `F4` after entering the last organization to continue to the Jira settings. On non-Windows terminals, enter `F4` as text.

The script then asks for:

- the Jira base URL
- the Jira email address

It then creates a local `config.json` file next to the script.

Example format:

```json
{
  "ado_configs": {
    "MBSD": {
      "organization_url": "https://dev.azure.com/your-org"
    },
    "ONSD": {
      "organization_url": "https://dev.azure.com/another-org"
    }
  },
  "jira": {
    "base_url": "https://your-company.atlassian.net",
    "email": "you@example.com"
  }
}
```

The optional `max_attachment_size_mb` setting controls the upload limit. It defaults to `100` when omitted. Attachments larger than this limit are not uploaded; their Azure DevOps links are posted to Jira instead.

Attachment size preflight first uses a HEAD request. If ADO rejects HEAD with 401/403 or does not support it, the application retries with a small streamed range GET and reads `Content-Range` or `Content-Length` when available. If both methods are blocked or omit size information, the app reports the size as unknown and continues to the normal upload step. The upload itself downloads the attachment in streamed chunks and enforces `max_attachment_size_mb` independently, so a successful download can still be uploaded or linked without relying on the preflight warning.

The organization prefix is used to build the expected environment variable name for that PAT.

### ADO description images

Description-image transfer is disabled by default. To opt in for an ADO
organization, add `"sync_description_images": true` to that organization's
configuration. Preview a sync first and explicitly approve the subsequent Jira
write. Normal unattended-write and allowlist safeguards still apply.

Only HTTPS ADO attachment URLs within the configured organization are
downloaded. PNG, JPEG, GIF, and WebP images are decoded and validated; external
URLs, data URLs, redirects, unsupported formats, and images exceeding 25 million
pixels are not transferred. Existing attachment size limits still apply.
Newly created Jira descriptions retain image positions as numbered, clickable
**ADO source** links. These links require the reader to have ADO access; they
are not inline images or Jira attachment links. With transfer enabled, supported
images are also added as Jira attachments. Existing Jira descriptions are not
edited automatically.

Uploads are recorded in the synchronization ledger. An interrupted or uncertain
upload is not retried automatically: inspect the Jira issue's attachments and
the audit/ledger with an administrator before deciding how to recover. Do not
reset the ledger. An uploaded file may share a filename with a different image;
filenames alone are not proof that the files match.

After an approved upload, or in a later preview, SyncForge prints ordered Jira
attachment links only when the ledger mapping agrees with the upload response or
an attachment returned for the issue. For an existing issue, review the original
description and insert these links at the appropriate positions manually;
SyncForge does not overwrite the description. A normal sync can make other Jira
changes, so preview those changes and obtain approval before proceeding.

Example:

- `MBSD` => `AZDO_MBSD_PAT`
- `ONSD` => `AZDO_ONSD_PAT`

## Add credentials to Windows

After creating or loading `config.json`, the script checks whether the required environment variables are available. If any are missing, it displays:

1. Press the Windows key and search for `environment variables`.
2. Open **Edit the system environment variables**.
3. Select **Environment Variables**.
4. Under User variables, select **New**.
5. Enter each missing variable name exactly as shown by the script.
6. Enter the matching Jira API token or Azure DevOps PAT as the value.
7. Select **OK** on each window to save the changes.
8. Close and reopen PowerShell, Command Prompt, or VS Code.

The script then asks whether it should open the Windows Environment Variables editor automatically. Answer `yes` or `no`; `y` and `n` are also accepted.

### Create a Jira API token

1. Open the [Atlassian API token page](https://id.atlassian.com/manage-profile/security/api-tokens).
2. Select **Create API token**.
3. Enter a label and create the token.
4. Copy the token immediately. Atlassian will not show it again.
5. Save it as `JIRA_API_TOKEN` in Windows environment variables.

### Create an Azure DevOps PAT

Create one PAT for each configured Azure DevOps organization:

1. Sign in to the Azure DevOps organization.
2. Select your profile icon, then **User settings** > **Personal access tokens**.
3. Select **New Token**, then enter a name and expiration date.
4. Choose the organization and grant the minimum **Work Items** read access needed by this tool.
5. Create the PAT and copy it immediately. Azure DevOps will not show it again.
6. Save it as `AZDO_<PREFIX>_PAT`, replacing `<PREFIX>` with the configured organization prefix.

For example, an organization configured with the prefix `MBSD` uses `AZDO_MBSD_PAT`.

Add these values in Windows as user or system environment variables:

- `JIRA_API_TOKEN` - your Jira API token
- `AZDO_<PREFIX>_PAT` - one PAT for each configured organization prefix

### Update an expired Azure DevOps PAT

Use this process when Azure DevOps reports `Access Denied`, `Unauthorized`, or that the Personal Access Token has expired:

1. Sign in to the Azure DevOps organization.
2. Select your profile icon, then **User settings** > **Personal access tokens**.
3. Open the expired PAT and use **Regenerate** if available, or select **New Token** to create a replacement.
4. Give the replacement the same organization and the minimum **Work Items** read access required by the sync.
5. Copy the replacement immediately. Azure DevOps will not show it again.
6. Press the Windows key and search for `environment variables`.
7. Open **Edit the system environment variables**, select **Environment Variables**, and find the variable named for the Jira prefix, such as `AZDO_MBSD_PAT` or `AZDO_ONSD_PAT`.
8. Edit that variable and replace its value with the new PAT. Do not add a second variable with the same name.
9. Select **OK** on each window to save the change.
10. Close and reopen PowerShell, Command Prompt, or VS Code so the new value is loaded.
11. Restart the sync launcher and run the sync again.

For temporary verification from PowerShell, you can set the variable for the current window:

```powershell
$env:AZDO_MBSD_PAT = "your-new-azure-devops-pat"
```

Temporary values apply only to the current window. Restart the window or use the Windows Environment Variables UI for a permanent update.

Example:

```powershell
$env:JIRA_API_TOKEN = "your-jira-token"
$env:AZDO_MBSD_PAT = "your-azure-devops-pat"
$env:AZDO_ONSD_PAT = "your-other-azure-devops-pat"
```

For a permanent setup, add the same values through the Windows Environment Variables UI:

1. Press the Windows key and search for `environment variables`.
2. Open **Edit the system environment variables**.
3. Select **Environment Variables**.
4. Choose **New** under User variables.
5. Add each variable name/value pair.
6. Select **OK** to save.
7. Close and reopen PowerShell, Command Prompt, or VS Code so the variables are available.

To check whether a variable exists without exposing its value:

```powershell
@("JIRA_API_TOKEN", "AZDO_MBSD_PAT", "AZDO_ONSD_PAT") | ForEach-Object {
    "$_ set: " + [bool](Get-Item "Env:$_" -ErrorAction SilentlyContinue)
}
```

Never put tokens directly in the script, `config.json`, or Git.

## Run the script

From the folder containing the script:

```powershell
python syncforge.py
```

This direct command assumes its Python environment already has the packages listed in `requirements.txt`. For normal Windows use, launch with `Run SyncForge.cmd` so the environment and packages are set up automatically.

### Use the automatic Windows launcher

Double-click `Run SyncForge.cmd` to launch the application. The launcher checks for updates automatically before the first sync run when Windows PowerShell is available, and falls back to a Command Prompt loop if it is not. The fallback displays that it skipped the update check. It:

- uses `powershell.exe` when it is available
- fast-forwards the current Git branch when updates are available and tracked files have no local edits
- attempts to update pip at startup and warns if that optional update fails
- creates and uses the repository virtual environment at `.venv\Scripts\python.exe`
- installs requirements automatically on first use, after a requirements change, or after an incomplete install
- uses the shared `syncforge.py` script
- keeps the console open after each run
- automatically starts the first prompt again after the run finishes
- preserves the previous run's console history instead of clearing the screen

You can also start it from PowerShell or Command Prompt:

```powershell
& ".\Run SyncForge.cmd"
```

The launcher does not contain credentials. Tokens continue to come from Windows environment variables.

### Interactive navigation

At workflow prompts, enter `B` to go back, or `0` or `Q` to cancel and return to the main menu. Commands are case-insensitive. At the main menu, `0` or `Q` exits. Blank required inputs and invalid confirmation answers can be retried.

Cancellation stops further Jira operations; it does not undo changes that already completed. In particular, a ticket created before the sync confirmation remains in Jira and its ledger mapping is retained. Cancelling first-time setup exits instead of opening the main menu without configuration.

Unattended runs do not prompt. Configure Jira issue-type mappings and Jira defaults for required create fields before enabling unattended writes; failures are reported in the activity log and produce a nonzero exit code.

### Create a Jira ticket from an ADO work item

From the main menu, select **Create Jira Ticket from ADO**, select the configured prefix for the Azure DevOps organization, and enter one ADO work-item ID. The prefix also selects the Jira project. The tool checks its local ledger and Jira for an existing ticket marker before creating anything. If a ticket recorded in the local ledger has since been deleted from Jira, the stale mapping is removed so the same ADO work item can be used to create a replacement.

The generated Jira Summary uses the ADO work-item type, ID, and title, for example `PBI 510626 - MPI Registration - IRP Reporting regarding USD-related fields`. The Description includes a link to the ADO work item, its Description, and Acceptance Criteria when that standard ADO field is populated. ADO description formatting such as headings, emphasis, links, and nested or ordered lists is preserved in Jira.

If an ADO work-item type has not been mapped for the selected Jira project, the tool lists available Jira issue types and required fields. Select valid values, review the summary, and explicitly approve saving the mapping in `config.json`. Alternatively, choose **Configure Jira issue-type mappings** in Settings to configure it without creating a ticket. Select an ADO project and work-item type from the discovered numbered lists; a work-item ID is not a type. This discovery requires the organization's ADO PAT. `B` goes back; `0` or `Q` cancels without saving.

Before creating a ticket, SyncForge retrieves current Jira creation metadata and validates the approved defaults. Missing mappings, missing or invalid required values, unsupported field schemas, and metadata failures block creation. Supported configured defaults include text, numbers, select options, and arrays of select options; Jira-provided defaults can satisfy required fields. Custom field and option IDs vary by Jira instance; use the interactive selection rather than copying IDs from another installation. The existing interactive recovery handles Jira required-field errors after a rejected creation request, but recovery values are not automatically saved.

Before creating the ticket, review the project, issue type, summary, description, and duplicate-prevention label; answer `yes` or `no` (`y` and `n` are accepted) to confirm. The existing sync preflight and confirmation then run for comments, attachments, state, and field updates. If you decline that later sync, the created Jira ticket is kept and its key is shown so you can sync it later.

Unattended execution never prompts or guesses defaults. It validates metadata immediately before creation, records `jira_create_validation` decisions with review details in the audit, and blocks invalid items for review. Queue preview checks issue-type mappings but does not validate Jira required-field metadata; a mapped candidate may still require review at write-time preflight. Existing controlled-write authorization remains mandatory.

Additional jurisdiction-specific fields can be added to the selected prefix in `config.json`. Add this as an entry inside the existing `ado_configs` object. Use each ADO field's reference name and the section label to show in Jira:

```json
"MBSD": {
  "organization_url": "https://dev.azure.com/your-mbsd-org",
  "jira_issue_type_mappings": {
    "Product Backlog Item": "Change"
  },
  "jira_description_fields": [
    {
      "field_reference_name": "Custom.ReleaseImpact",
      "label": "Release Impact"
    }
  ]
}
```

Keep any existing issue-type mappings in that prefix's `jira_issue_type_mappings` object. The standard `Microsoft.VSTS.Common.AcceptanceCriteria` field is included automatically when present; `jira_description_fields` is for additional jurisdiction-specific fields.

Approved Jira defaults are stored within the same prefix, scoped to ADO type and Jira issue type. This is illustrative only: field and option IDs must be obtained from your Jira metadata.

```json
"jira_create_field_defaults": {
  "Feature": {
    "Change": {
      "customfield_12345": {"id": "10001"}
    }
  }
}
```

After you enter a Jira issue key, the script automatically loads and displays the Jira title/summary and selected ADO work item ID. It extracts the first standalone number with at least four digits; for example, `196236 - IRP-PRIO-INC000037757282 - Error message` and `BUG 522880 - MPI Registration` produce ADO IDs `196236` and `522880`, while the embedded incident number is ignored. If no four-or-more-digit number is found, the run stops instead of asking for a replacement ID. Detailed retrieval logs and the safety preflight are always shown. The preflight identifies the target Jira issue and source organizations, lists the comments, status changes, field values, and attachment URLs/dispositions planned for posting, and warns about oversized, unknown-size, and very large text values. Large comments and field values are sent in full rather than silently truncated; Jira rejection is reported as a failed item. The script then asks whether to post the planned updates to Jira; answer `yes` or `no` (`y` and `n` are accepted) to continue or cancel without Jira changes.

## Bulk work-item synchronization

From the main menu, select **Bulk Synchronization** to create or reuse one Jira ticket per ADO work item. Enter work-item IDs as a comma-separated list, for example:

```text
510626, 510627, 510628
```

You can also enter the path to a text file containing IDs separated by commas, spaces, or newlines:

```text
C:\Users\YourName\Documents\ado-work-items.txt
```

Invalid IDs are ignored and duplicate IDs are removed. Bulk runs always begin in preview mode. The preview lists each ticket creation/reuse decision without creating or updating Jira issues. Choose one of the following batch actions:

- `P` - preview only and cancel without Jira writes
- `A` - approve the entire batch
- `I` - approve each work item individually
- `C` - cancel the batch

Work items are processed independently. A failed item is recorded in the SQLite ledger and does not prevent later items from completing. The final summary reports the submitted, created, updated, unchanged, skipped, and failed totals.

Rerunning a batch reuses existing Jira issue mappings and labels and rechecks ledger/Jira markers before posting comments or attachments. It does not deliberately create duplicate tickets or synchronized content.

## ADO support queue discovery

The support queue monitor is optional and disabled by default.

Enable or disable it through the command-line UI:

1. Open **6. Settings & Configuration**
2. Choose **4. Enable/Disable Support Queue Discovery**
3. Confirm enable or disable

Use **5. Check Support Queue Status** to verify enabled state, active rules, PAT variables, organization/project scopes, and optionally run a read-only test discovery. Use **6. View Support Queue Rules** to review configured organizations, projects, assigned users, and tags. Use **7. Add Support Queue Rule** to build a rule step by step through the CLI; the app saves it to `config.json`. If there are no active rules, enabling discovery starts the rule-building wizard instead of enabling an empty queue.

If the status check or Recent Sync Results view finds missing configuration, missing credentials, ADO discovery API errors, unreadable audit records, or completed-with-errors runs, it offers to open the existing `logs` folder in Windows Explorer, Finder, or the desktop file manager. The detailed operational record is `logs/activity.log`.

To discover candidates manually, choose **4. Discover Support Queue** from the main menu.

Add a `queue_monitor` object to `config.json`:

```json
{
  "queue_monitor": {
    "enabled": true,
    "checkpoint_path": "queue_checkpoints.json",
    "rules": [
      {
        "enabled": true,
        "organization_prefix": "MBSD",
        "project": "Support",
        "jurisdiction": "Example",
        "assigned_users": ["Analyst One", "Analyst Two"],
        "tags": ["Support", "Needs-Jira"],
        "monitor_changed_since_checkpoint": true,
        "include_synchronized": true,
        "initial_lookback_days": 30
      }
    ]
  }
}
```

- `organization_prefix` must match an existing key in `ado_configs`. It is a short local label, not an ADO project name.
- `organization_prefixes` is an array alternative for applying one rule to several configured organizations.
- `project` is the exact Azure DevOps Team Project name. Use `projects` as an array for several projects.
- The rule wizard discovers project names from each configured organization's URL and PAT, then presents them as a numbered list. Enter comma-separated numbers or names. If discovery is unavailable, enter project names manually.
- `jurisdiction` is an optional label for reporting and review, such as a business unit or legal jurisdiction. It does not filter ADO queries.
- `assigned_users` matches ADO display names, `uniqueName`, and identity `id` case-insensitively and partially. Two-word alphabetic names also match reversed display names such as `Clements, Tim (MPBSDP)` for `Tim Clements`; this extra match requires both names exactly. Use `*` for limited wildcards, up to two per value (`Tim*`, `*Clements`, or `*vertical*`); wildcard order is unchanged.
- `tags` uses case-insensitive partial matching, except that `i3v` matches the exact tag `i3v`, not `i3verticals`. Configure `i3v*` or both tags explicitly to match both. Use `*` for limited wildcards, up to two per value. Azure DevOps `CONTAINS` is a discovery prefilter; the app verifies the final match locally.
- `monitor_changed_since_checkpoint` is the changed-date rule. It discovers items modified after the saved checkpoint for that organization/project scope.
- Previously synchronized items are monitored regardless of state, assignment, tags, or the legacy `include_synchronized` setting. They are discovered from existing ledger mappings and synchronized-event history.
- `initial_lookback_days` controls only the first discovery for a new organization/project scope. For example, `30` searches for work items changed during the 30 days before the first discovery.
- After the first successful discovery, the application saves a timestamp in `queue_checkpoints.json` separately for each organization/project. Later runs search for changes after that timestamp instead of repeatedly looking back 30 days.
- If a discovery query or detail retrieval fails for a scope, that scope's checkpoint is not advanced. The next run may rediscover the same candidates rather than permanently lose unprocessed items.

Discovery is read-only for ADO and Jira. It does not create or update Jira tickets. Each successful organization/project scope updates an atomic JSON checkpoint. If any query or detail retrieval fails for that scope, its checkpoint is not advanced.

Queue review lists stable organization/project/work-item identities, classifications, and discovery reasons:

- `NEW_CANDIDATE`: matching assignment or tag, non-terminal state, and a configured Jira issue-type mapping.
- `TRACKED_UPDATE`: a tracked item changed since its last successful synchronization, or its synchronization status cannot yet be proven current.
- `UNCHANGED_TRACKED`: the ADO revision, changed timestamp, and comment fingerprint match a successful synchronization watermark, with no pending ledger events.
- `EXCLUDED_TERMINAL`: an untracked matching item in a terminal state (by default Resolved, Closed, Done, Completed, or Removed). Customize `terminal_states` at queue or rule level.
- `REVIEW_REQUIRED`: an ambiguous Jira mapping, missing issue-type mapping, missing fields, or incomplete discovery.

A rule's `terminal_states` replaces the queue-level list rather than extending it.
Include the existing defaults when adding project-specific terminal states, such
as `Deployed`. Previously tracked items remain eligible for updates.

Only new candidates and tracked updates are sent for processing. Previously tracked items without a complete successful watermark are conservatively reconciled again, not assumed to require Jira writes; preview and failed synchronization do not establish a watermark. Discovery reads tracked ADO comments (including pagination); edits or removals of already synchronized comments require review rather than silently marking them synchronized. The watermark cannot detect independent deletions or changes made directly in Jira without another synchronization.

Each audit export includes a `queue_discovery` object with classification counts, failure counts, and candidate reasons. `total_evaluated` includes fetched items discarded by local matching; classification counts include only retained candidates, so the totals can differ. Existing audit fields remain unchanged. Discovery does not silently accept omitted work items or WIQL result-limit responses, and a failed scope does not advance its checkpoint. On an incomplete or corrupt checkpoint, inspect and recover the checkpoint file before retrying.

An operator can approve existing associations in the relevant `ado_configs` entry:

```json
"jira_associations": [
  {
    "project": "Support Team",
    "work_item_id": 123,
    "jira_issue_keys": ["ORG1-101", "ORG1-102"],
    "excluded_jira_issue_keys": ["ORG1-100"]
  }
]
```

Use the ADO project name and the Jira project prefix matching the configuration entry. Exclusions are explicit historical keys, not targets; omit the list if none are excluded. Review unknown evidence, unresolved matching failures, incomplete creation claims, or an authoritative creation mapping to an excluded key before proceeding. Approved associations block issue creation for that work item. Synchronization watermarks and failures are tracked per Jira target. Multi-target items are skipped by unattended runs; queue review requires an operator to select one pending Jira target at a time.

For an approved multi-target item, an edited or removed comment can require review on one Jira target while another remains eligible for manual selection. Queue output and audit records show each target's state; a mapping conflict or incomplete discovery still blocks the item as a whole.

**Safety:** Case-only Jira key differences are treated as the same issue; unapproved issue numbers and conflicting historical evidence still require review. Keep unattended writes disabled until a controlled preview has been reviewed. Do not run concurrent writers against the same Jira issue: Jira comment posting is not an atomic idempotent operation.

## Intelligent update grouping

Update grouping is enabled by default for new and existing configurations that omit the setting. Manual runs merge status, priority, and technical-field changes for one work item into a single "Work item updates" comment.

Use the command-line UI to change it:

1. Open menu **6. Settings & Configuration**
2. Choose **3. Enable/Disable Intelligent Update Grouping**
3. Confirm enable or disable

The setting is saved to `config.json`. It can also be changed directly with `"enabled": true` or `"enabled": false` under `update_grouping`.

Enable it in `config.json`:

```json
"update_grouping": {
  "enabled": true,
  "window_minutes": 15,
  "manual_mode": "immediate",
  "automated_mode": "grouped",
  "categories": {
    "status_assignment": true,
    "priority_classification": true,
    "engineering_comments": true,
    "technical_fields": true,
    "attachments": true,
    "critical_events": true
  },
  "critical": {
    "field_names": ["System.Priority", "Microsoft.VSTS.Common.Priority"],
    "states": ["Blocked", "Escalated"]
  }
}
```

- `window_minutes` defaults to 15 and uses fixed UTC time windows.
- Manual synchronization processes immediately unless `manual_mode` is changed.
- Existing comments retain their author and timestamp.
- Engineering comment text is copied without AI summaries or text rewriting.
- Intermediate field revisions remain available in the SQLite audit ledger.
- Status, priority, technical-field, comment, and critical-event categories are kept separate, except when manual category merging is enabled.
- Grouping never combines different work items, organizations, projects, or fixed time windows.
- Preview mode prints a human-readable representation of proposed grouped comments and their source events; Jira uses formatted ADF for the posted comments.
- Attachment-only groups are not posted as grouped comments; attachment processing is shown separately.

Grouping uses deterministic markers and SQLite event-to-comment mappings. Before grouping, it reconciles standalone and grouped events against existing Jira comments, including legacy markers. Failed events and deleted targets remain eligible for recovery; unknown group membership or ambiguous matching requires manual review. Jira posting is reconciled after uncertain outcomes before it retries. Attachment uploads and comment posting remain independent. Set `"enabled": false` to retain single-event synchronization.

For an open-ended ADO revision timestamp, SyncForge uses the revision's actual
`System.ChangedDate`; a missing or invalid source timestamp requires review.
Before creating an issue, SyncForge prepares and checks all revisions in the
selected snapshot, then uses that snapshot for the initial synchronization.
Later revisions are picked up by a subsequent run. If a previously prepared
open-ended revision cannot be reconciled with recorded updates after its
timestamp changes, SyncForge requires manual review rather than risking a
duplicate comment.

## Jira ticket matching and duplicate prevention

Before creating a Jira ticket, the application resolves the ADO work item in this order:

1. Existing mapping in `sync_ledger.sqlite3`.
2. A verified creation claim from an interrupted Jira creation.
3. A paginated Jira project scan for a durable ADO label or source URL, treating leading-zero ID variants as the same work item.
4. Manual-review status when multiple authoritative matches exist.
5. Eligible-for-creation status when no authoritative match exists.

The primary durable reference is the ADO source URL combined with organization and project identity. The existing `ado-<prefix>-<work-item-id>` label remains supported and is stored on new Jira tickets.

The application does not use ticket title similarity as evidence. It reuses exactly one verified match; multiple matches remain blocked until manual review. Conflicting ledger and Jira mappings are not overwritten. If an existing issue has no durable marker, an operator can record its verified association in `jira_associations` to block duplicate creation.

The scan checks every issue visible to the configured Jira account and may take longer in large projects. An incomplete or malformed response blocks creation and reuse. Jira permissions, search-index delays, unmarked issues, and concurrent external writers can still hide an association; review access and coordinate writers before enabling creation.

If Jira creates a ticket but the SQLite mapping update fails, a durable creation claim is retained. Reprocessing the ADO item checks that claim and the Jira label/URL before any new creation attempt.

Manual and unattended creation acquire an exclusive ledger claim before posting.
An unresolved claim blocks another creation attempt until it is reconciled or
reviewed; a previously claimed, deleted Jira issue may be replaced only after
the existing matching checks and an unchanged-claim check succeed.

Generated Jira comments use context-specific headings that lead with the useful state or field changes. Field updates use bold field names in an "Updated fields" bullet list, while work item, revision, changed-by, and changed-date details appear in a separate muted-gray metadata line. Engineering comment bodies retain their source paragraphs and lists, with the author in bold and timestamp in muted gray. The sync-reference footer remains muted and supports retry reconciliation; older comments with bracketed markers are still recognized. Grouped comments put engineering comments, field changes, and status changes before their technical metadata.

Non-status field update comments include the Azure DevOps field names, previous and new values, revision, and editor. HTML field values such as descriptions are converted to readable plain text, and formatting-only changes that render identically are omitted. State and audit-only fields are omitted because status comments already cover state changes. The initial work item creation revision is not treated as a field update. The first sync checks the latest revision; later runs process new revisions incrementally and retry any revision left pending by a prior failure.

Interactive console prompts are green so they stand out. Validation and operational error messages remain red.

The application starts with a numbered main menu:

1. Sync Existing Jira Ticket
2. Create Jira Ticket from ADO
3. Bulk Synchronization
4. Discover Support Queue
5. View Recent Sync Results
6. Settings & Configuration
7. Help & Documentation
0. Exit

Menu option 6 contains organization configuration and the changelog. Menu option 7 contains README and changelog access. Previous Jira issue-key retry behavior remains available within Sync Existing Jira Ticket. Invalid menu selections are rejected without stopping the application.

Normal application startup automatically checks for Git updates and uses fast-forward-only updates. Local tracked changes are never overwritten, and startup continues with the current version if the update check fails. Startup also upgrades pip when the package index is available. If the pip upgrade fails, startup warns and continues with the installed pip version. Dependency installation still occurs only when the requirements marker indicates a change or the environment is missing.

When a Jira ticket is created or reused and when a synchronization summary completes, the console includes the direct Azure DevOps work-item URL. Bulk summaries include one work-item URL for each submitted item.

During first-time setup, enter each organization's project-key prefix and URL in turn; there is no organization-count prompt. Press `F4` after the last organization to continue to the Jira settings. On non-Windows terminals, enter `F4` as text.

## Screenshots

These sanitized captures illustrate workflows; displayed versions and interface details may differ from the current release.

![Jira issue prompt with F1, F2, F3, and C create-ticket actions, captured in version 1.3.0](screenshots/latest-jira-issue-prompt.svg)

![Current sync preview with automatic summary and post confirmation](screenshots/latest-sync-preview.svg)

![Formatted Jira field-update comment with a muted sync-reference footer](screenshots/latest-field-update-comment.svg)

![Jira ticket creation preview and y confirmation](screenshots/latest-ticket-creation-preview.svg)

![Red Jira required-field error, available choices, and selection prompt](screenshots/latest-required-field-recovery.svg)

![Jira description showing preserved ADO headings, emphasis, links, and nested lists](screenshots/latest-formatted-jira-description.svg)

![Deleted Jira ticket mapping recovery followed by replacement creation](screenshots/latest-deleted-ticket-recovery.svg)

Setup and environment-variable examples are indexed in [screenshots/README.md](screenshots/README.md).

The CSV export is written next to the script as `work_item_comments.csv`.

## Local activity logs

Each script writes activity and error information to a local `logs` folder next to the script. The log file is named `activity.log` and rotates at midnight. The current file plus up to 89 previous daily files are retained, so logs are kept for no more than 90 daily files. Operational messages also appear in the console through the logging system, while prompts and interactive setup instructions remain direct user prompts.

Logs include setup events, retrieval counts, preview and cancellation decisions, upload/post results, and error details. Tokens, PAT values, and other credential values are never written to the logs. The `logs` folder is ignored by Git and should remain local.

Each script invocation also receives a short session ID and a run ID. Activity log lines include those IDs plus the Jira issue key, source organization, and ADO work-item IDs once known, making it possible to correlate the daily log with the ledger and JSON audit export.

The script keeps a local `run_state.json` with the latest status, target issue, work-item IDs, counts, and failures. A run with handled item failures ends as `completed_with_errors`; a guard abort is recorded as failed before it propagates, with a failure notification when configured. If a controlled-write run fails or is interrupted while its audit is in progress, the audit sets `partial_results_may_be_incomplete`; review its recorded partial results before retrying. Abrupt process termination can still leave a `running` status if cleanup cannot execute. A local SQLite `sync_ledger.sqlite3` records source snapshots, event statuses, and target Jira IDs for replay-safe runs. Each run also exports decisions and an attachment source-URL-to-Jira-target mapping as `audit/sync-<run-id>.json`. These files contain synced work-item content and URLs, so keep the ignored runtime data local and access-controlled.

Set `failure_mode` in `config.json` to `continue` (the default) to record an item failure and continue, or `stop` to stop after the first item failure. Handled failures and reasons appear in the console summary, run state, and audit export. Shared HTTP-session requests and Azure DevOps SDK work-item reads retry transient 429/5xx responses; Jira writes use bounded retries and reconcile uncertain results before retrying.

## Scheduled and unattended execution

The application supports a non-interactive command-line mode for Windows Task Scheduler or later server/VM deployment. Interactive behavior remains the default when no command-line mode is supplied.

Preview-only discovery (recommended for initial testing):

```powershell
py ".\SyncForge\syncforge.py" --preview-only --verbose
```

Automated discovery without Jira writes:

```powershell
py ".\SyncForge\syncforge.py" --automated --verbose
```

Automated Jira writes require command-line approval, configuration approval, and an enabled controlled-write allowlist:

```json
"unattended": {
  "allow_jira_writes": true,
  "controlled_write": {
    "enabled": true,
    "max_work_items_per_run": 1,
    "allowlist": [
      {
        "organization": "MPI-Production",
        "project": "Business Functions",
        "work_item_id": 123456
      }
    ]
  },
  "lock_stale_seconds": 86400
}
```

Then run:

```powershell
py ".\SyncForge\syncforge.py" --automated --allow-jira-writes --quiet
```

`--config C:\path\config.json` selects an alternate configuration. Both write flags must be JSON booleans. Controlled writes are disabled by default, and an empty allowlist never permits writes. Each entry must match the organization, project, and work-item ID: use the configured organization prefix, its full URL, or the organization name in a standard Azure DevOps Services URL. Names and project comparisons are case-insensitive; ambiguous organization aliases do not match. Work-item IDs alone never authorize writes. At most one eligible item is attempted by default; raising the positive integer limit does not truncate that item's events.

Before each item, SyncForge reloads configuration and re-runs discovery without advancing checkpoints. Changed configuration, incomplete discovery, changed eligibility, or a changed/ambiguous Jira mapping blocks the write. Review-required, terminal untracked, and unchanged tracked candidates are not written; tracked closed items remain eligible. The audit JSON includes `controlled_write` scopes, skips, item outcomes, failures, and status alongside the existing records. Posted-or-reconciled counters can include reconciliation of a prior uncertain write.

`--preview-only` always disables Jira writes even if automation settings permit writes. `--quiet` suppresses routine unattended output while warnings and errors remain visible. Exit codes are `0` for success, `1` for failure, `2` for an overlapping active run, and `130` for interruption.

Manual synchronization and unattended runs share `syncforge.lock` beside
`sync_ledger.sqlite3`. It records PID and start time; acquisition is serialized
using an operating-system lock on `syncforge.guard`. A live PID prevents overlap;
stale or unknown lock records are recovered after the configured stale timeout.

Test manually before scheduling:

1. Run `--preview-only --verbose` and confirm candidate IDs, reasons, credentials, and API errors.
2. Run `--automated --quiet` while write approval remains disabled and confirm discovery-only behavior.
3. Configure the explicit allowlist, enable both `unattended.allow_jira_writes` and `unattended.controlled_write.enabled`, and add `--allow-jira-writes`.
4. Use a non-production Jira project or test ADO items for the first controlled write test.
5. Verify the ledger, run state, audit JSON, and logs after the run.

The app does not create a Windows scheduled task. A later Task Scheduler setup can use the full path to `syncforge.py`, run it with the virtual environment Python, and set the working directory to the `SyncForge` folder. Do not enable `--allow-jira-writes` until manual preview/testing succeeds.

The unattended settings are also available under **6. Settings & Configuration** > **8. Configure Unattended Monitoring**:

- View and enable/disable unattended Jira writes
- Require typed `ENABLE` confirmation before enabling writes
- View and change the stale-lock timeout

The UI change is stored in `config.json`. Scheduled execution still requires the matching `--allow-jira-writes` CLI flag and an enabled, nonempty controlled-write allowlist; the UI setting alone does not permit Jira writes. Configure the allowlist in `config.json`.

## Security guidance

- Keep `config.json` local and do not commit it.
- Never commit PATs, API tokens, `.env` files, or generated CSV exports.
- Keep the public repo limited to safe shareable files.
- Rotate any credential that may have been exposed.
- Review the preflight and destination Jira issue before answering `y` or `yes` to post the sync.

## Migrating from ADO-to-JIRA-Sync to SyncForge

The 1.5.0 release rebrands "ADO-to-JIRA-Sync" to "SyncForge". To preserve existing configuration and synchronization history, copy the local data files into the new `SyncForge` folder.

### Files to move

Copy (do not move, so you keep a backup) the following from the old `ADO to JIRA` folder into the new `SyncForge` folder:

| File/folder | Contents |
|-------------|----------|
| `config.json` | Your organization URLs, Jira settings, and issue-type mappings |
| `sync_ledger.sqlite3` (+ `.shm`, `.wal`) | Your synchronization ledger and Jira ticket mappings |
| `queue_checkpoints.json` | Support queue discovery checkpoints |
| `audit/` | Historical sync audit exports |
| `logs/` | Historical activity logs |
| `run_state.json` | Last run state |
| `work_item_comments.csv` | Exported comment history |

No file contents need to be edited. `config.json`, environment variables (`JIRA_API_TOKEN`, `AZDO_<PREFIX>_PAT`), and durable Jira labels (`ado-<prefix>-<work-item-id>`) are unchanged.

### What happens after migration

- `Run SyncForge.cmd` reads `SyncForge/config.json` and `SyncForge/sync_ledger.sqlite3`.
- Existing Jira ticket mappings and sync history remain valid — no tickets are recreated.
- New sync comments use `[SYNCFORGE_...]` markers, and existing `[ADO_TO_JIRA_...]` markers are recognized during reconciliation. Unknown historical group membership requires manual review.

### What you need to update

- Any Windows scheduled tasks or shortcuts pointing to `.\ADO to JIRA\clean_ado_to_jira_sync.py` must point to `.\SyncForge\syncforge.py`.
- The launcher scripts are now `Run SyncForge.cmd` / `SyncForge.ps1` and `Update SyncForge.cmd` / `Update SyncForge.ps1`.

## Updating the app

When you start `Run SyncForge.cmd`, it checks for updates before showing the first sync prompt. The console reports whether it is checking, updated, already current, or continuing after an update error. You do not need to run the updater separately. To check manually, run `SyncForge/Update SyncForge.cmd`.

The updater uses Git to fast-forward the current branch. It will not update if tracked files have local edits, and it never resets or stashes files. Resolve or commit those edits, then start the launcher again. Ignored configuration, logs, run state, and generated CSV files are not replaced.

The launcher runs the shared `syncforge.py` file, so updates apply to everyone rather than being shadowed by a private `syncforge.py` copy. It creates `.venv`, attempts to update pip at each start, and installs dependencies independently of Git, so a downloaded source folder can still install its packages automatically. The PowerShell launcher refreshes requirements when they change or a previous install did not complete; the Command Prompt fallback checks requirements at each start. A failed requirements install is retried at the next launcher start.

Git is required for update checks. If the check fails, the launcher displays a warning and continues with the current files. If Windows PowerShell is unavailable, the Command Prompt fallback displays that it skipped the update check and installs requirements automatically. Python is needed to create the app environment and run the sync.
