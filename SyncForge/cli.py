import argparse
import logging
import json
import os
import sqlite3
import sys
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import config as config_module
from config import (
    AUDIT_DIR,
    LEDGER_PATH,
    NavigationBack,
    WorkflowCancelled,
    configure_logging,
    ensure_setup,
    load_configuration,
    load_notification_config_fallback,
    set_config_path,
    update_run_state,
)
from models import RUNTIME
from network import create_http_session
from sync_ledger import SyncLedger
from sync_service import run_sync, run_unattended_monitor
from menu import run_main_menu
from run_lock import ExecutionLock
from notification import (
    acquire_oauth_token,
    oauth_environment_status,
    retry_file_notification,
    send_message,
    send_failure_notification,
    smtp_diagnostics,
)


def build_parser():
    parser = argparse.ArgumentParser(
        description="SyncForge",
    )
    parser.add_argument(
        "--preview-only",
        action="store_true",
        help="Discover candidates without Jira writes.",
    )
    parser.add_argument(
        "--automated",
        action="store_true",
        help="Run unattended discovery and configured processing.",
    )
    parser.add_argument(
        "--allow-jira-writes",
        action="store_true",
        help="Permit unattended Jira writes; also requires configuration.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to an alternate config.json.",
    )
    parser.add_argument(
        "--smtp-diagnostic",
        action="store_true",
        help="Check Microsoft 365 SMTP connectivity without sending email.",
    )
    parser.add_argument(
        "--smtp-test-email",
        action="store_true",
        help="Send one explicitly authorized test email to the configured recipient.",
    )
    parser.add_argument(
        "--retry-file-notification",
        metavar="RUN_ID",
        help="Retry a safely recoverable Power Automate file notification without running sync.",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    verbosity.add_argument(
        "--quiet",
        action="store_true",
        help="Show only warnings and errors.",
    )
    return parser


def _run_unattended(args):
    if RUNTIME.session is None:
        RUNTIME.session = create_http_session()
    load_configuration()
    if args.verbose:
        RUNTIME.logger.setLevel(logging.DEBUG)

    unattended_config = RUNTIME.config.unattended
    configured_writes = unattended_config.get("allow_jira_writes", False) is True
    preview_only = args.preview_only or not args.automated
    allow_writes = (
        args.automated
        and not preview_only
        and args.allow_jira_writes
        and configured_writes
    )
    if args.automated and not preview_only and args.allow_jira_writes and not configured_writes:
        raise RuntimeError(
            "Unattended Jira writes require "
            "'unattended.allow_jira_writes: true' in config.json."
        )
    if not preview_only and not allow_writes:
        preview_only = True

    with ExitStack() as stack:
        if args.quiet:
            quiet_output = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
            stack.enter_context(redirect_stdout(quiet_output))
        result = run_unattended_monitor(
            preview_only=preview_only,
            allow_jira_writes=allow_writes,
        )
    allow_writes = result.get("jira_writes_enabled", allow_writes)
    preview_only = not allow_writes
    if result.get("failed", 0):
        raise RuntimeError(
            f"Unattended processing failed for {result['failed']} work item(s); "
            "review the activity log for details."
        )
    update_run_state(
        "completed",
        completed_at=datetime.now(timezone.utc).isoformat(),
        unattended_mode=True,
        preview_only=preview_only,
        jira_writes=allow_writes,
        unattended_result=result,
    )
    RUNTIME.ledger.record_decision(
        run_id=RUNTIME.run_id,
        jira_issue_key="UNATTENDED",
        event_type="run",
        decision="completed",
        details={
            "preview_only": preview_only,
            "jira_writes": allow_writes,
            "started_at": RUNTIME.run_state.get("started_at"),
            "completed_at": RUNTIME.run_state.get("completed_at"),
            "result": result,
        },
    )
    return 0


def _run_manual_locked(target_override=None):
    stale_seconds = int(RUNTIME.config.unattended.get("lock_stale_seconds", 86400))
    lock = ExecutionLock(LEDGER_PATH.with_name("syncforge.lock"), stale_seconds=stale_seconds)
    if lock.acquire() is None:
        raise RuntimeError("Another SyncForge synchronization is active.")
    try:
        return run_sync(target_override)
    finally:
        lock.release()


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.config:
        set_config_path(args.config)

    if args.retry_file_notification:
        if (args.preview_only or args.automated or args.allow_jira_writes
                or args.smtp_diagnostic or args.smtp_test_email):
            parser.error("--retry-file-notification cannot be combined with sync or SMTP options.")
        configure_logging(console_level=logging.WARNING if args.quiet else logging.NOTSET)
        load_configuration()
        try:
            result = retry_file_notification(
                RUNTIME.config.notifications, args.retry_file_notification, RUNTIME.config.config_path
            )
        except (OSError, sqlite3.Error, ValueError) as error:
            RUNTIME.logger.error("Notification retry failed: %s", type(error).__name__)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"published", "duplicate_suppressed"} else 1

    if args.smtp_diagnostic or args.smtp_test_email:
        configure_logging(console_level=logging.NOTSET)
        load_configuration()
        notification_config = RUNTIME.config.notifications
        smtp_config = notification_config.get("smtp", {})
        diagnostic = smtp_diagnostics(
            smtp_config.get("host", "smtp.office365.com"),
            smtp_config.get("port", 587),
        )
        diagnostic["oauth"] = oauth_environment_status(dict(os.environ))
        if args.smtp_test_email:
            recipient = notification_config.get("recipient")
            sender = notification_config.get("sender")
            if recipient != "tclements@i3verticals.com" or not sender:
                print(json.dumps({
                    "status": "blocked",
                    "reason": "Controlled test email is restricted to tclements@i3verticals.com.",
                }, sort_keys=True))
                return 2
            token, oauth_error = acquire_oauth_token(dict(os.environ), allow_interactive=True)
            if not token:
                print(json.dumps({
                    "status": "authentication_blocked",
                    "reason": oauth_error,
                    "diagnostic": diagnostic,
                }, sort_keys=True))
                return 2
            from email.message import EmailMessage
            test_message = EmailMessage()
            test_message["From"] = sender
            test_message["To"] = recipient
            test_message["Subject"] = "[SyncForge] Controlled SMTP Test"
            test_message.set_content(
                "This is a controlled SyncForge Microsoft 365 SMTP test message.\n"
                "No synchronization data was included.\n"
            )
            delivery = send_message(
                notification_config,
                test_message,
                retries=0,
            )
            print(json.dumps({
                "status": delivery["status"],
                "mailbox_receipt_claim": "not_confirmed",
                "diagnostic": diagnostic,
            }, sort_keys=True))
            return 0 if delivery["status"] == "accepted" else 1
        print(json.dumps(diagnostic, sort_keys=True))
        return 0

    if RUNTIME.session is None:
        RUNTIME.session = create_http_session()
    RUNTIME.ledger = SyncLedger(LEDGER_PATH, AUDIT_DIR)
    configure_logging(console_level=logging.WARNING if args.quiet else logging.NOTSET)
    if args.verbose:
        RUNTIME.logger.setLevel(logging.DEBUG)
    started_at = datetime.now(timezone.utc).isoformat()
    update_run_state(
        "running",
        started_at=started_at,
        unattended_mode=bool(args.preview_only or args.automated),
    )

    lock = None
    exit_code = 0
    try:
        if args.preview_only or args.automated:
            load_configuration()
            stale_seconds = int(
                RUNTIME.config.unattended.get("lock_stale_seconds", 86400)
            )
            lock = ExecutionLock(
                LEDGER_PATH.with_name("syncforge.lock"),
                stale_seconds=stale_seconds,
            )
            if lock.acquire() is None:
                update_run_state(
                    "blocked",
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    reason="Another unattended run is active.",
                )
                RUNTIME.ledger.record_decision(
                    run_id=RUNTIME.run_id,
                    jira_issue_key="UNATTENDED",
                    event_type="run",
                    decision="blocked",
                    details={"reason": "Another unattended run is active."},
                )
                _notify_run_failure(
                    "Execution-lock conflict",
                    ["Another unattended run is active."],
                )
                print(
                    "Another SyncForge unattended run is active.",
                    file=sys.stderr,
                )
                return 2
            _run_unattended_locked(args)
        else:
            ensure_setup()
            run_main_menu(_run_manual_locked)
    except (NavigationBack, WorkflowCancelled):
        update_run_state(
            "cancelled",
            completed_at=datetime.now(timezone.utc).isoformat(),
            reason="User cancelled setup.",
        )
        print("Setup cancelled. Any changes already completed were not rolled back.")
        exit_code = 0
    except KeyboardInterrupt:
        update_run_state(
            "interrupted",
            interrupted_at=datetime.now(timezone.utc).isoformat(),
            error="Keyboard interrupt",
        )
        RUNTIME.ledger.record_decision(
            run_id=RUNTIME.run_id,
            jira_issue_key="INTERRUPTED",
            event_type="run",
            decision="interrupted",
            details={"started_at": started_at},
        )
        print("\nRun interrupted.", file=sys.stderr)
        exit_code = 130
    except BaseException as error:
        message = f"Run failed ({type(error).__name__}); details omitted for privacy."
        details = [message]
        try:
            RUNTIME.ledger.record_decision(
                run_id=RUNTIME.run_id,
                jira_issue_key="FAILED",
                event_type="run",
                decision="failed",
                details={
                    "error": message,
                    "failure_details": details,
                    "started_at": started_at,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except (OSError, sqlite3.Error):
            RUNTIME.logger.exception("Could not record the failed run in the ledger.")
        try:
            update_run_state(
                "failed",
                error=message,
                completed_at=datetime.now(timezone.utc).isoformat(),
                failure_details=details,
            )
        except OSError:
            RUNTIME.logger.exception("Could not update the failed run state.")
        category = "Unrecoverable application exception"
        lower_error = str(error).casefold()
        if "authentication" in lower_error or "unauthorized" in lower_error:
            category = "Authentication failure"
        elif "discovery" in lower_error or "incomplete" in lower_error:
            category = "Incomplete discovery"
        elif "configuration" in lower_error:
            category = "Configuration error"
        _notify_run_failure(category, details)
        RUNTIME.logger.exception("Unattended or CLI run failed: %s", error)
        print(f"Error: {message}", file=sys.stderr)
        if not isinstance(error, Exception):
            raise
        exit_code = 1
    finally:
        if lock is not None:
            lock.release()
        try:
            audit_path = RUNTIME.ledger.export_run(RUNTIME.run_id)
            RUNTIME.logger.info("Audit export written to %s.", audit_path)
        except Exception:
            RUNTIME.logger.exception("Could not export the sync audit record.")
        RUNTIME.ledger.close()
    return exit_code


def _run_unattended_locked(args):
    _run_unattended(args)


def _notification_audit_path():
    try:
        return RUNTIME.ledger.export_run(RUNTIME.run_id)
    except Exception:
        RUNTIME.logger.exception("Could not export the audit for the failure notification.")
        return None


def _notify_run_failure(category, failures):
    if RUNTIME.config is not None:
        notifications = getattr(RUNTIME.config, "notifications", {})
        config_path = RUNTIME.config.config_path
    else:
        notifications = load_notification_config_fallback()
        config_path = config_module.CONFIG_PATH
    if not isinstance(notifications, dict) or not notifications.get("enabled", False):
        return
    run_state = RUNTIME.run_state
    work_items = run_state.get("work_item_ids", [])
    jira_keys = []
    if run_state.get("jira_issue_key") and run_state["jira_issue_key"] not in {"FAILED", "-"}:
        jira_keys.append(run_state["jira_issue_key"])
    try:
        result = send_failure_notification(
            notifications,
            RUNTIME.run_id,
            run_state.get("started_at", datetime.now(timezone.utc).isoformat()),
            category,
            failures,
            work_items=work_items,
            jira_keys=jira_keys,
            audit_path=_notification_audit_path(),
            config_path=config_path,
        )
    except (OSError, sqlite3.Error, ValueError) as error:
        RUNTIME.logger.error("Failure notification failed: %s.", type(error).__name__)
        return
    log_method = RUNTIME.logger.info if result["status"] in {
        "accepted", "published", "duplicate_suppressed", "disabled",
    } else RUNTIME.logger.error
    log_method("Failure notification outcome: %s.", redact_notification_result(result))


def redact_notification_result(result):
    return json.dumps(result, sort_keys=True, default=str)
