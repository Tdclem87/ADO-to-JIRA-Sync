import argparse
import logging
import os
import sys
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone

from config import (
    AUDIT_DIR,
    LEDGER_PATH,
    NavigationBack,
    WorkflowCancelled,
    configure_logging,
    ensure_setup,
    load_configuration,
    set_config_path,
    update_run_state,
)
from models import RUNTIME
from network import create_http_session
from sync_ledger import SyncLedger
from sync_service import run_sync, run_unattended_monitor
from menu import run_main_menu
from run_lock import ExecutionLock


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


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.config:
        set_config_path(args.config)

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
                print(
                    "Another SyncForge unattended run is active.",
                    file=sys.stderr,
                )
                return 2
            _run_unattended_locked(args)
        else:
            ensure_setup()
            run_main_menu(run_sync)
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
    except Exception as error:
        details = [str(error)]
        RUNTIME.ledger.record_decision(
            run_id=RUNTIME.run_id,
            jira_issue_key="FAILED",
            event_type="run",
            decision="failed",
            details={
                "error": str(error),
                "failure_details": details,
                "started_at": started_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        update_run_state(
            "failed",
            error=str(error),
            completed_at=datetime.now(timezone.utc).isoformat(),
            failure_details=details,
        )
        RUNTIME.logger.exception("Unattended or CLI run failed: %s", error)
        print(f"Error: {error}", file=sys.stderr)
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
