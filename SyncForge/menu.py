import json
import os
import re
import subprocess
import sys
from pathlib import Path

from config import (
    AUDIT_DIR,
    NavigationBack,
    WorkflowCancelled,
    add_queue_monitor_rule,
    add_organization_configuration,
    get_confirmation,
    get_prompt_input,
    get_required_input,
    parse_bulk_work_item_ids,
    print_error,
    set_queue_monitor,
    set_unattended_lock_timeout,
    set_unattended_writes,
    set_update_grouping,
    view_changelog,
    view_readme,
)
from models import RUNTIME
from network import create_http_session
from queue_monitor import QueueMonitor, record_discovery


MAIN_MENU = (
    ("1", "Sync Existing Jira Ticket"),
    ("2", "Create Jira Ticket from ADO"),
    ("3", "Bulk Synchronization"),
    ("4", "Discover Support Queue"),
    ("5", "View Recent Sync Results"),
    ("6", "Settings & Configuration"),
    ("7", "Help & Documentation"),
    ("0", "Exit"),
)


def print_main_menu():
    print("\nSyncForge")
    print("=========")
    for number, label in MAIN_MENU:
        print(f"{number}. {label}")
    print()


def get_main_menu_selection():
    while True:
        try:
            selection = get_prompt_input("Select an option: ").strip()
        except WorkflowCancelled:
            return "0"
        except NavigationBack:
            continue
        if selection in {number for number, _ in MAIN_MENU}:
            return selection
        print_error("Invalid selection. Enter a number from the menu.")


def _configured_prefixes():
    return " / ".join(
        sorted(prefix.upper() for prefix in RUNTIME.config.ado_configs)
    )


def _choose_prefix():
    valid_prefixes = _configured_prefixes()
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
            return configured_prefix
        print_error(
            f"Choose one of the configured prefixes: {valid_prefixes}.")


def sync_existing_ticket(run_sync):
    previous_issue = RUNTIME.run_state.get("jira_issue_key")
    previous_issue = (
        previous_issue
        if isinstance(previous_issue, str)
        and "-" in previous_issue
        else None
    )
    prompt = "Jira issue key"
    if previous_issue:
        prompt += f" (Enter to reuse {previous_issue})"
    while True:
        value = get_prompt_input(prompt + ": ").strip().upper()
        if not value and previous_issue:
            value = previous_issue
        if not value:
            print_error("A Jira issue key is required. Please try again.")
            continue
        prefix, separator, number = value.rpartition("-")
        if (
            not separator
            or not re.fullmatch(r"\d+", number)
            or not any(name.upper() == prefix for name in RUNTIME.config.ado_configs)
        ):
            print_error(
                f"Enter a Jira issue key using a configured prefix ({_configured_prefixes()})."
            )
            continue
        try:
            run_sync({"mode": "sync", "jira_issue_key": value})
            return
        except NavigationBack:
            print("Returning to the Jira issue prompt. Completed changes were not rolled back.")


def create_ticket(run_sync):
    while True:
        prefix = _choose_prefix()
        while True:
            try:
                work_item_id = get_required_input("ADO work item ID: ").strip()
            except NavigationBack:
                break
            if not work_item_id.isdigit() or len(work_item_id) < 4:
                print_error("Enter a numeric ADO work item ID with at least four digits.")
                continue
            try:
                run_sync({
                    "mode": "create",
                    "prefix": prefix,
                    "work_item_id": work_item_id,
                })
                return
            except NavigationBack:
                print("Returning to the ADO item prompt. Completed changes were not rolled back.")


def bulk_synchronization(run_sync):
    while True:
        prefix = _choose_prefix()
        while True:
            try:
                input_value = get_required_input(
                    "ADO work item IDs (comma-separated) or text file path: "
                )
            except NavigationBack:
                break
            work_item_ids = parse_bulk_work_item_ids(input_value)
            if not work_item_ids:
                print_error("No valid ADO work item IDs were found. Please try again.")
                continue
            target = (
                {"mode": "create", "prefix": prefix, "work_item_id": work_item_ids[0]}
                if len(work_item_ids) == 1
                else {"mode": "bulk_create", "prefix": prefix, "work_item_ids": work_item_ids}
            )
            try:
                run_sync(target)
                return
            except NavigationBack:
                print("Returning to the bulk input. Completed changes were not rolled back.")


def discover_support_queue(run_sync):
    run_sync({"mode": "queue_review"})


def view_recent_results():
    print("\nRecent Sync Results")
    print("===================")
    audit_dir = Path(AUDIT_DIR)
    has_errors = False
    if not audit_dir.exists():
        print("No recent sync audit records were found.")
        return
    audit_files = sorted(
        audit_dir.glob("sync-*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not audit_files:
        print("No recent sync audit records were found.")
        return
    for path in audit_files[:5]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            RUNTIME.logger.warning(
                "Could not read recent audit record %s: %s",
                path,
                error,
            )
            has_errors = True
            continue
        summary = record.get("summary", {})
        failure_count = summary.get(
            "failure_count",
            len(summary.get("failure_details", []) or []),
        )
        status = summary.get("run_status")
        if not status:
            status = "completed with errors" if failure_count else "completed"
        print(
            f"- {record.get('run_id', path.stem)}: {status}"
        )
        if status != "completed" or failure_count:
            has_errors = True
    if has_errors:
        offer_open_logs_on_error()


def open_activity_logs():
    log_dir = RUNTIME.config.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            subprocess.Popen(
                ["explorer.exe", str(log_dir)],
                shell=False,
            )
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(log_dir)])
        else:
            subprocess.Popen(["xdg-open", str(log_dir)])
        print(f"Opened log folder: {log_dir}")
    except OSError as error:
        RUNTIME.logger.warning(
            "Could not open activity log folder %s: %s",
            log_dir,
            error,
        )
        print_error(f"Could not open log folder: {log_dir}")


def offer_open_logs_on_error():
    if get_confirmation(
        "Open the application activity logs now? (yes/no): ",
        get_prompt_input,
    ):
        open_activity_logs()


def check_support_queue():
    print("\nSupport Queue Status Check")
    print("==========================")
    queue_config = RUNTIME.config.queue_monitor
    enabled = bool(queue_config.get("enabled", False))
    rules = [
        rule for rule in queue_config.get("rules", [])
        if isinstance(rule, dict) and rule.get("enabled", True)
    ]

    print(f"Discovery setting: {'enabled' if enabled else 'disabled'}")
    print(f"Active rules: {len(rules)}")
    if not rules:
        print_error("No active rules are configured.")
        print("Use Add Support Queue Rule before running discovery.")
        offer_open_logs_on_error()
        return

    missing_credentials = []
    scopes = []
    for rule in rules:
        prefixes = rule.get("organization_prefixes")
        if prefixes is None:
            prefixes = [rule.get("organization_prefix")]
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        projects = rule.get("projects")
        if projects is None:
            projects = [rule.get("project")]
        if isinstance(projects, str):
            projects = [projects]

        for prefix in prefixes or []:
            configured_prefix = next(
                (
                    name
                    for name in RUNTIME.config.ado_configs
                    if str(name).casefold() == str(prefix).casefold()
                ),
                None,
            )
            if configured_prefix is None:
                print_error(
                    f"Organization prefix '{prefix}' is not configured."
                )
                continue
            pat_name = f"AZDO_{configured_prefix.upper()}_PAT"
            if not RUNTIME.config.ado_configs[configured_prefix].get(
                "organization_url"
            ):
                print_error(f"{configured_prefix} has no organization URL.")
            elif not os.environ.get(pat_name):
                missing_credentials.append(pat_name)
            for project in projects or []:
                scopes.append(
                    (configured_prefix, str(project).strip())
                )

    scopes = list(dict.fromkeys(scopes))
    if missing_credentials:
        print_error(
            "Missing PAT variable(s): "
            + ", ".join(sorted(set(missing_credentials)))
        )
    for prefix, project in scopes:
        organization_url = RUNTIME.config.ado_configs[prefix]["organization_url"]
        print(f"Scope: {prefix} / {project}")

    if not enabled:
        print_error("Queue discovery is disabled.")
        offer_open_logs_on_error()
        return
    if missing_credentials:
        print("Fix the missing credentials, then run this check again.")
        offer_open_logs_on_error()
        return

    if not get_confirmation(
        "Run a read-only test discovery now? (yes/no): ",
        get_prompt_input,
    ):
        print("Read-only test discovery cancelled.")
        return
    if RUNTIME.session is None:
        RUNTIME.session = create_http_session()
    monitor = QueueMonitor(
        ledger=RUNTIME.ledger,
        checkpoint_path=RUNTIME.config.config_path.parent
        / queue_config.get("checkpoint_path", "queue_checkpoints.json"),
    )
    result = monitor.discover(
        RUNTIME.config.ado_configs,
        queue_config,
    )
    record_discovery(RUNTIME.ledger, RUNTIME.run_id, result)
    print(f"Discovered candidates: {len(result['candidates'])}")
    for candidate in result["candidates"]:
        print(
            f"- {candidate['organization_prefix']}/{candidate['project']} "
            f"{candidate['work_item_id']} - {candidate['title']} "
            f"({candidate['classification']}: {', '.join(candidate['reason_details'])})"
        )
    if result["errors"]:
        print_error("Discovery errors:")
        for error in result["errors"]:
            print_error(f"- {error}")
        offer_open_logs_on_error()
    else:
        print("Discovery completed without API errors.")


def _settings_menu():
    while True:
        print("\nSettings & Configuration")
        print("========================")
        print("1. Add Azure DevOps Organization")
        print("2. View Configuration Summary")
        print("3. Enable/Disable Intelligent Update Grouping")
        print("4. Enable/Disable Support Queue Discovery")
        print("5. Check Support Queue Status")
        print("6. View Support Queue Rules")
        print("7. Add Support Queue Rule")
        print("8. Configure Unattended Monitoring")
        print("9. View Changelog")
        print("10. Configure Jira issue-type and field defaults")
        print("0. Return to Main Menu")
        try:
            selection = get_prompt_input("Select an option: ").strip()
        except NavigationBack:
            return
        if selection == "1":
            add_organization_configuration()
        elif selection == "2":
            print("\nConfigured organizations:")
            for prefix, settings in sorted(RUNTIME.config.ado_configs.items()):
                print(
                    f"- {prefix}: "
                    f"{settings.get('organization_url', 'URL not configured')}"
                )
            print(f"Jira base URL: {RUNTIME.config.jira_base_url}")
            print(f"Queue monitor: {'enabled' if RUNTIME.config.queue_monitor.get('enabled') else 'disabled'}")
            print(f"Update grouping: {'enabled' if RUNTIME.config.update_grouping.get('enabled') else 'disabled'}")
        elif selection == "3":
            current = bool(
                RUNTIME.config.update_grouping.get("enabled", True)
            )
            action = get_confirmation(
                f"Intelligent grouping is currently "
                f"{'enabled' if current else 'disabled'}; "
                f"{'disable' if current else 'enable'} it? (yes/no): ",
                get_prompt_input,
            )
            if action:
                set_update_grouping(not current)
                print(
                    f"Intelligent update grouping "
                    f"{'enabled' if not current else 'disabled'}."
                )
            else:
                print("Intelligent update grouping setting unchanged.")
        elif selection == "4":
            current = bool(
                RUNTIME.config.queue_monitor.get("enabled", False)
            )
            action = get_confirmation(
                f"Support queue discovery is currently "
                f"{'enabled' if current else 'disabled'}; "
                f"{'disable' if current else 'enable'} it? (yes/no): ",
                get_prompt_input,
            )
            if action:
                if not current:
                    rules = RUNTIME.config.queue_monitor.get("rules", [])
                    enabled_rules = [
                        rule for rule in rules
                        if isinstance(rule, dict) and rule.get("enabled", True)
                    ]
                    if not enabled_rules:
                        print(
                            "No active queue rules exist. "
                            "Start the rule-building wizard."
                        )
                        add_queue_monitor_rule()
                    set_queue_monitor(True)
                    print("Support queue discovery enabled.")
                else:
                    set_queue_monitor(False)
                    print("Support queue discovery disabled.")
            else:
                print("Support queue discovery setting unchanged.")
        elif selection == "5":
            check_support_queue()
        elif selection == "6":
            rules = RUNTIME.config.queue_monitor.get("rules", [])
            print("\nSupport Queue Rules")
            print("===================")
            if not rules:
                print("No queue rules configured.")
            for index, rule in enumerate(rules, start=1):
                if not isinstance(rule, dict):
                    continue
                print(
                    f"{index}. "
                    f"{'enabled' if rule.get('enabled', True) else 'disabled'} "
                    f"- organization: "
                    f"{rule.get('organization_prefix', rule.get('organization_prefixes', 'All'))}; "
                    f"project: {rule.get('project', rule.get('projects', 'Not set'))}"
                )
                print(
                    f"   assigned users: "
                    f"{', '.join(rule.get('assigned_users', []) or ['None'])}; "
                    f"tags: {', '.join(rule.get('tags', []) or ['None'])}"
                )
        elif selection == "7":
            add_queue_monitor_rule()
        elif selection == "8":
            unattended = RUNTIME.config.unattended
            current_writes = bool(
                unattended.get("allow_jira_writes", False)
            )
            stale_seconds = int(
                unattended.get("lock_stale_seconds", 86400)
            )
            print("\nUnattended Monitoring")
            print("=====================")
            print(
                f"Jira writes: "
                f"{'enabled' if current_writes else 'disabled'}"
            )
            print(
                f"Stale lock timeout: "
                f"{stale_seconds // 3600} hour(s)"
            )
            print("1. Enable/Disable Jira writes")
            print("2. Change stale lock timeout")
            print("0. Return to Settings")
            unattended_selection = get_prompt_input(
                "Select an option: "
            ).strip()
            if unattended_selection == "1":
                action = get_confirmation(
                    f"{'Disable' if current_writes else 'Enable'} "
                    f"unattended Jira writes? (yes/no): ",
                    get_prompt_input,
                )
                if action:
                    if not current_writes:
                        print_error(
                            "Warning: unattended Jira writes can create or "
                            "update Jira issues."
                        )
                        confirmation = get_prompt_input(
                            "Type ENABLE to confirm Jira writes: "
                        ).strip().upper()
                        if confirmation != "ENABLE":
                            print("Unattended Jira writes unchanged.")
                        else:
                            set_unattended_writes(True)
                            print("Unattended Jira writes enabled.")
                    else:
                        set_unattended_writes(False)
                        print("Unattended Jira writes disabled.")
            elif unattended_selection == "2":
                timeout_input = get_prompt_input(
                    "Stale lock timeout in hours [24]: "
                ).strip()
                if not timeout_input:
                    timeout_seconds = 86400
                elif timeout_input.isdigit():
                    timeout_seconds = int(timeout_input) * 3600
                else:
                    timeout_seconds = 0
                if timeout_seconds >= 60:
                    set_unattended_lock_timeout(timeout_seconds)
                    print(
                        f"Stale lock timeout set to "
                        f"{timeout_seconds // 3600} hour(s)."
                    )
                else:
                    print_error("Enter a positive whole number of hours.")
        elif selection == "9":
            view_changelog()
        elif selection == "10":
            from sync_service import configure_jira_mapping
            configure_jira_mapping()
        elif selection == "0":
            return
        else:
            print_error("Invalid selection.")


def settings_menu():
    while True:
        try:
            return _settings_menu()
        except NavigationBack:
            continue


def help_menu():
    while True:
        print("\nHelp & Documentation")
        print("====================")
        print("1. View README")
        print("2. View Changelog")
        print("3. Command-Line Usage (Coming Soon)")
        print("0. Return to Main Menu")
        try:
            selection = get_prompt_input("Select an option: ").strip()
        except NavigationBack:
            return
        if selection == "1":
            view_readme()
        elif selection == "2":
            view_changelog()
        elif selection == "3":
            print("Command-Line Usage is Coming Soon.")
        elif selection == "0":
            return
        else:
            print_error("Invalid selection.")


def run_main_menu(run_sync):
    while True:
        print_main_menu()
        selection = get_main_menu_selection()
        try:
            if selection == "1":
                sync_existing_ticket(run_sync)
            elif selection == "2":
                create_ticket(run_sync)
            elif selection == "3":
                bulk_synchronization(run_sync)
            elif selection == "4":
                discover_support_queue(run_sync)
            elif selection == "5":
                view_recent_results()
            elif selection == "6":
                settings_menu()
            elif selection == "7":
                help_menu()
            elif selection == "0":
                print("Exiting SyncForge.")
                return
        except (WorkflowCancelled, NavigationBack, KeyboardInterrupt):
            print("\nOperation cancelled. Returning to the main menu.")
            print("Any changes already completed were not rolled back.")
        except Exception as error:
            RUNTIME.logger.exception("Menu workflow failed: %s", error)
            print_error(f"Workflow error: {error}")
            print("Returning to the main menu.")
