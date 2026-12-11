# Azure DevOps to Jira Sync

This project copies Azure DevOps work item comments and attachments into Jira issues.

## Repository layout

This repo is intentionally split into public-safe and local-only files:

- `clean_ado_to_jira_sync.py` - launcher-compatible CLI entry point
- `cli.py` - command-line startup and top-level error handling
- `config.py` - configuration, first-run setup, logging, and run-state persistence
- `ado_client.py` and `jira_client.py` - Azure DevOps and Jira API operations
- `transforms.py` - comment, attachment, and field-value transformations
- `models.py` - application configuration and shared runtime state
- `sync_service.py` - synchronization workflow and posting orchestration
- `config.example.json` - example configuration template
- `README.md` - public documentation
- `Run ADO to Jira Sync.cmd` - Windows launcher and Command Prompt fallback
- `ADO to Jira Sync.ps1` - preferred persistent PowerShell launcher
- `Update ADO to Jira Sync.cmd` and `Update.ps1` - update a checkout without replacing local configuration or runtime data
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

## Install

On Windows, double-click [`Run ADO to Jira Sync.cmd`](./ADO%20to%20JIRA/Run%20ADO%20to%20Jira%20Sync.cmd). The launcher creates a local Python environment, checks for pip updates at startup, and installs the required packages automatically on first start or when `requirements.txt` changes. If the pip update check fails, the launcher warns and continues; a failed requirements install is retried at the next start. You do not need to run a package-install command. Python 3.9 or newer must be installed.

Run the offline regression tests from the repository root with:

```powershell
python -m unittest discover -s ".\ADO to JIRA\tests"
```

## What the sync does

- Reads comments and attachments from Azure DevOps work items.
- Posts each work item's current state, last changed-by identity, and last changed timestamp into a Jira status comment.
- Posts a separate Jira comment with before-and-after values when non-status fields change in the latest Azure DevOps revision.
- Converts HTML comment content into readable Jira text.
- Uploads work item attachments and comment-linked screenshots to Jira using ADO's original filenames when available, adding an extension from the response content type when needed.
- Streams attachment downloads and uploads instead of loading entire files into memory.
- Reuses one HTTP session per run for connection pooling.
- Stores a clickable Jira link when an attachment exceeds the configured size limit.
- Avoids duplicate posts, reimports ADO comments still present in ADO but missing from Jira, and checks recorded Jira IDs to restore deleted status/field comments. Attachment uploads are tracked by ADO source URL, so separate files with the same filename are not conflated.
- Supports multiple Azure DevOps organizations using configurable Jira prefixes.
- Writes the retrieved comments to `work_item_comments.csv` for review.

## Versioning

The current version is stored in the repository-root `VERSION` file and is shown in the startup log. Versions follow Semantic Versioning (`MAJOR.MINOR.PATCH`): increase MAJOR for incompatible changes, MINOR for backward-compatible features, and PATCH for backward-compatible fixes. Add user-visible changes to `CHANGELOG.md` under the matching version before releasing it.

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

The organization prefix is used to build the expected environment variable name for that PAT.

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
python clean_ado_to_jira_sync.py
```

This direct command assumes its Python environment already has the packages listed in `requirements.txt`. For normal Windows use, launch with `Run ADO to Jira Sync.cmd` so the environment and packages are set up automatically.

### Use the automatic Windows launcher

Double-click `Run ADO to Jira Sync.cmd` to launch the application. The launcher checks for updates automatically before the first sync run when Windows PowerShell is available, and falls back to a Command Prompt loop if it is not. The fallback displays that it skipped the update check. It:

- uses `powershell.exe` when it is available
- fast-forwards the current Git branch when updates are available and tracked files have no local edits
- attempts to update pip at startup and warns if that optional update fails
- creates and uses the repository virtual environment at `.venv\Scripts\python.exe`
- installs requirements automatically on first use, after a requirements change, or after an incomplete install
- uses the shared `clean_ado_to_jira_sync.py` script
- keeps the console open after each run
- automatically starts the first prompt again after the run finishes
- preserves the previous run's console history instead of clearing the screen

You can also start it from PowerShell or Command Prompt:

```powershell
& ".\Run ADO to Jira Sync.cmd"
```

The launcher does not contain credentials. Tokens continue to come from Windows environment variables.

### Create a Jira ticket from an ADO work item

At the Jira issue-key prompt, enter `C`, select the configured prefix for the Azure DevOps organization, and enter one ADO work-item ID. The prefix also selects the Jira project. The tool checks its local ledger and Jira for an existing ticket marker before creating anything. If a ticket recorded in the local ledger has since been deleted from Jira, the stale mapping is removed so the same ADO work item can be used to create a replacement.

The generated Jira Summary uses the ADO work-item type, ID, and title, for example `PBI 510626 - MPI Registration - IRP Reporting regarding USD-related fields`. The Description includes a link to the ADO work item, its Description, and Acceptance Criteria when that standard ADO field is populated. ADO description formatting such as headings, emphasis, links, and nested or ordered lists is preserved in Jira.

If an ADO work-item type has not been mapped for the selected Jira project, the tool lists the available Jira issue types and asks which one to use. It saves the mapping in `config.json` for future tickets. Before creating the ticket, review the project, issue type, summary, description, and duplicate-prevention label; answer `yes` or `no` (`y` and `n` are accepted) to confirm. If Jira rejects creation because a required field is missing, the tool displays the field error and any available choices in red, prompts in green for the value, and retries. The existing sync preflight and confirmation then run for comments, attachments, state, and field updates. If you decline that later sync, the created Jira ticket is kept and its key is shown so you can sync it later.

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

After you enter a Jira issue key, the script automatically loads and displays the Jira title/summary and selected ADO work item ID. It extracts the first standalone number with at least four digits; for example, `196236 - IRP-PRIO-INC000037757282 - Error message` and `BUG 522880 - MPI Registration` produce ADO IDs `196236` and `522880`, while the embedded incident number is ignored. If no four-or-more-digit number is found, the run stops instead of asking for a replacement ID. Detailed retrieval logs and the safety preflight are always shown. The preflight identifies the target Jira issue and source organizations, lists the comments, status changes, field values, and attachment URLs/dispositions planned for posting, and warns about oversized, unknown-size, and very large text values. Large comments and field values are sent in full rather than silently truncated; Jira rejection is reported as a failed item. The script then asks whether to post the planned updates to Jira; answer `yes` or `no` (`y` and `n` are accepted) to continue or cancel without Jira changes.

Generated Jira comments use clear headings that lead with the useful state or field changes. Field updates use bold field names in an "Updated fields" bullet list, while work item, revision, changed-by, and changed-date details appear in a separate muted-gray metadata line. ADO comment bodies are displayed first, with created-by and created-date metadata also displayed in muted gray. The sync-reference footer remains muted and supports retry reconciliation; older comments with bracketed markers are still recognized.

Non-status field update comments include the Azure DevOps field names, previous and new values, revision, and editor. HTML field values such as descriptions are converted to readable plain text, and formatting-only changes that render identically are omitted. State and audit-only fields are omitted because status comments already cover state changes. The initial work item creation revision is not treated as a field update. The first sync checks the latest revision; later runs process new revisions incrementally and retry any revision left pending by a prior failure.

Interactive console prompts are green so they stand out. Validation and operational error messages remain red.

At the Jira issue-key prompt, press `F1` to display this README, `F2` to add an Azure DevOps organization, or `F3` to display the changelog. Enter `C` to create a Jira ticket from one ADO work item. The `F2` flow asks for a Jira project-key prefix and Azure DevOps organization URL, then saves that mapping to the local `config.json` while retaining the existing Jira account settings. Add the new prefix's PAT to Windows as `AZDO_<PREFIX>_PAT` and restart the launcher so it can read the new environment variable. On non-Windows terminals, enter `F1`, `F2`, or `F3` as text instead of pressing the function key.

Press the Up arrow at the Jira issue-key prompt to retry the ticket number used by the previous sync. The last ticket is restored in the prompt so it can be accepted with Enter or edited before the next run.

During first-time setup, enter each organization's project-key prefix and URL in turn; there is no organization-count prompt. Press `F4` after the last organization to continue to the Jira settings. On non-Windows terminals, enter `F4` as text.

## Screenshots

These sanitized captures show the current version and workflows:

![Version 1.3.0 Jira issue prompt with F1, F2, F3, and C create-ticket actions](screenshots/latest-jira-issue-prompt.svg)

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

The script keeps a local `run_state.json` with the latest status, target issue, work-item IDs, counts, and failures. A run with handled item failures ends as `completed_with_errors`; a `running` status after an interruption means the previous session did not finish normally. A local SQLite `sync_ledger.sqlite3` records source snapshots, event statuses, and target Jira IDs for replay-safe runs. Each run also exports decisions and an attachment source-URL-to-Jira-target mapping as `audit/sync-<run-id>.json`. These files contain synced work-item content and URLs, so keep the ignored runtime data local and access-controlled.

Set `failure_mode` in `config.json` to `continue` (the default) to record an item failure and continue, or `stop` to stop after the first item failure. Handled failures and reasons appear in the console summary, run state, and audit export. Shared HTTP-session requests and Azure DevOps SDK work-item reads retry transient 429/5xx responses; Jira writes use bounded retries and reconcile uncertain results before retrying.

## Security guidance

- Keep `config.json` local and do not commit it.
- Never commit PATs, API tokens, `.env` files, or generated CSV exports.
- Keep the public repo limited to safe shareable files.
- Rotate any credential that may have been exposed.
- Review the preflight and destination Jira issue before answering `y` or `yes` to post the sync.

## Updating the app

When you start `Run ADO to Jira Sync.cmd`, it checks for updates before showing the first sync prompt. The console reports whether it is checking, updated, already current, or continuing after an update error. You do not need to run the updater separately. To check manually, run `ADO to JIRA/Update ADO to Jira Sync.cmd`.

The updater uses Git to fast-forward the current branch. It will not update if tracked files have local edits, and it never resets or stashes files. Resolve or commit those edits, then start the launcher again. Ignored configuration, logs, run state, and generated CSV files are not replaced.

The launcher runs the shared `clean_ado_to_jira_sync.py` file, so updates apply to everyone rather than being shadowed by a private `ado_to_jira_sync.py` copy. It creates `.venv`, attempts to update pip at each start, and installs dependencies independently of Git, so a downloaded source folder can still install its packages automatically. The PowerShell launcher refreshes requirements when they change or a previous install did not complete; the Command Prompt fallback checks requirements at each start. A failed requirements install is retried at the next launcher start.

Git is required for update checks. If the check fails, the launcher displays a warning and continues with the current files. If Windows PowerShell is unavailable, the Command Prompt fallback displays that it skipped the update check and installs requirements automatically. Python is needed to create the app environment and run the sync.
