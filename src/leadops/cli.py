"""Command line for processing enquiries and reviewing, approving and executing CRM actions.

Run with: python -m leadops.cli <command> ...

Commands:
  inbox                       list Gmail IDs of new enquiries
  process GMAIL_ID            run the pipeline on one enquiry and store proposed actions
  list [--all]                list actions with their status
  show ROW                    the exact Salesforce fields, CRM evidence, review flags,
                              dependency, hash and history of one action
  approve ROW --hash PREFIX --as NAME
  deny ROW --hash PREFIX --as NAME
  revoke ROW --hash PREFIX --as NAME
  execute ROW --as NAME       run one attempt of an approved action
  reconcile ROW               check Salesforce after an uncertain or key-conflict outcome
  retry ROW --as NAME         allow and run another attempt (not_sent or temporary failure,
                              or after reconciliation found nothing)
  recover                     expire old approvals and settle stale executions

Nothing is approved, executed or retried unless the matching command is run by a
person. Approval needs the first characters of the action's hash, as printed by show,
so the decision is bound to the exact payload that was reviewed. Before every command
except inbox and process, expired approvals are marked and stale executions are
settled. Task writes stay blocked by the CRM server until Salesforce reports their key
field as unique.
"""

import argparse
import logging
import os
import re
import sqlite3
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TextIO

import anyio

from leadops import enquiries
from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.executor import McpWriteTools, Report, WriteTools
from leadops.app_service import AppService, ServiceError, TaskWho
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult

MIN_HASH_PREFIX = 12
_HEX = re.compile(r"[0-9a-f]+")

STATUS_LABELS = {
    "proposed": "PROPOSED - waiting for your decision",
    "approved": "APPROVED - not executed yet",
    "rejected": "REJECTED",
    "superseded": "SUPERSEDED by a newer version",
    "expired": "EXPIRED - approve again before executing",
    "executing": "EXECUTING",
    "succeeded": "SUCCEEDED - record created in Salesforce",
    "failed": "FAILED - Salesforce rejected it; nothing was written",
    "not_sent": "NOT SENT - nothing was written",
    "outcome_unknown": "OUTCOME UNKNOWN - run reconcile before anything else",
    "retry_allowed": "RETRY ALLOWED - run retry to make another attempt",
    "needs_review": "NEEDS REVIEW - check Salesforce; nothing will be retried",
}
FLAG_TEXT = {
    "name_split_suggested": "first and last name were split by a rule; check them",
}


@dataclass
class Runtime:
    """What the commands need. The default connects to the real services."""

    conn: sqlite3.Connection
    ttl: timedelta
    clock: Callable[[], datetime]
    write_tools: Callable[[], AbstractAsyncContextManager[WriteTools]]
    process: Callable[[str], Awaitable[tuple[EnquiryResult, RawEmail]]]
    inbox: Callable[[], Awaitable[list[str]]]
    out: TextIO


class CommandError(Exception):
    """A command was refused; the message is shown to the user."""


def default_runtime() -> Runtime:
    from leadops.config import ApprovalSettings, StoreSettings

    path = StoreSettings().db_path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The write-mode CRM server opens the same database.
    os.environ["LEADOPS_DB_PATH"] = str(path)
    return Runtime(
        conn=store.connect(path),
        ttl=timedelta(hours=ApprovalSettings().approval_ttl_hours),
        clock=lambda: datetime.now(UTC),
        write_tools=_live_write_tools,
        process=_live_process,
        inbox=_live_inbox,
        out=sys.stdout,
    )


@asynccontextmanager
async def _live_write_tools() -> AsyncIterator[WriteTools]:
    from leadops.mcp_client import open_session

    async with open_session("crm", "write") as session:
        yield McpWriteTools(session)


def _structured(result: Any) -> Any:
    if result.isError or result.structuredContent is None:
        raise CommandError("The mail server could not read the enquiry")
    content = result.structuredContent
    if set(content) == {"result"}:
        return content["result"]
    return content


async def _live_inbox() -> list[str]:
    from leadops.mcp_client import open_session

    async with open_session("mail", "read") as mail:
        return list(_structured(await mail.call_tool("list_new_enquiries", {})))


async def _live_process(gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
    from leadops.business_profile import load_business_profile
    from leadops.config import DraftingSettings, ExtractionSettings
    from leadops.drafting import ClaudeDraftingModel
    from leadops.extraction_model import ClaudeExtractionModel
    from leadops.mcp_client import open_session
    from leadops.pipeline import process_enquiry

    async with open_session("mail", "read") as mail:
        raw = RawEmail.model_validate(
            _structured(await mail.call_tool("get_enquiry", {"message_id": gmail_id}))
        )
    async with open_session("crm", "read") as crm:
        result = await process_enquiry(
            raw,
            extraction_model=ClaudeExtractionModel.from_settings(ExtractionSettings()),
            drafting_model=ClaudeDraftingModel.from_settings(DraftingSettings()),
            profile=load_business_profile(),
            crm_session=crm,
        )
    return result, raw


# Commands


def cmd_inbox(rt: Runtime, args: argparse.Namespace) -> None:
    ids = anyio.run(rt.inbox)
    for gmail_id in ids:
        print(gmail_id, file=rt.out)
    print(f"{len(ids)} enquiries", file=rt.out)


def cmd_process(rt: Runtime, args: argparse.Namespace) -> None:
    result, raw = anyio.run(rt.process, args.gmail_id)
    out = rt.out
    print(f"Enquiry {result.gmail_id}", file=out)
    extraction = result.extraction
    print(f"  extraction: {extraction.block_reason or 'ok'}", file=out)
    if result.qualification is not None:
        q = result.qualification
        print(f"  classification: {q.classification} ({q.reason})", file=out)
        print(f"  priority: {q.priority or '-'}", file=out)
    duplicates = result.duplicates
    print(
        "  CRM lookup: "
        + (f"{duplicates.status} ({duplicates.reason})" if duplicates else "not run"),
        file=out,
    )
    print(f"  recommendations: {', '.join(result.recommendations.actions)}", file=out)
    recorded = enquiries.process_and_record(rt.conn, result, raw, now=rt.clock())
    plan, stored = recorded.plan, recorded.stored
    for label, row, skip in (
        ("Lead", stored.lead_row, plan.lead_skip),
        ("Task", stored.task_row, plan.task_skip),
    ):
        if row is not None:
            print(f"  {label}: proposed as action {row}", file=out)
        else:
            print(f"  {label}: not proposed ({skip})", file=out)
    if not stored.created and (stored.lead_row or stored.task_row):
        print("  (already proposed earlier; nothing new stored)", file=out)
    print("Nothing has been approved or executed. Review with: show ROW", file=out)


def cmd_list(rt: Runtime, args: argparse.Namespace) -> None:
    rows = _app(rt).list_actions(include_closed=args.all)
    if not rows:
        print("No actions.", file=rt.out)
        return
    for row in rows:
        after = f" after {row.depends_on}" if row.depends_on else ""
        reason = f" [{row.error_code}]" if row.error_code else ""
        print(
            f"{row.row_id:>4}  {row.kind:<25} v{row.version}  "
            f"{row.payload_hash[:MIN_HASH_PREFIX]}  "
            f"enquiry {row.enquiry_id}{after}  attempts {row.attempts}  "
            f"{STATUS_LABELS.get(row.status, row.status)}{reason}",
            file=rt.out,
        )


def cmd_show(rt: Runtime, args: argparse.Namespace) -> None:
    app = _app(rt)
    try:
        detail = app.action_detail(args.row)
    except ServiceError as exc:
        raise CommandError(f"Action {args.row}: {exc.code}") from None
    action = detail.action
    out = rt.out
    print(f"Action {action.row_id}: {action.kind}, version {action.version}", file=out)
    print(f"Status: {_status_line(action.status, action.error_code)}", file=out)
    print(f"Enquiry: {action.enquiry_id}", file=out)
    print(f"Hash: {action.payload_hash}", file=out)
    print(f"  approve with --hash {action.payload_hash[:MIN_HASH_PREFIX]}", file=out)
    print(
        f"Salesforce: create one {detail.sobject} (never updates an existing record); "
        f"{detail.key_field} = {detail.key}",
        file=out,
    )
    print("Fields to write:", file=out)
    if detail.who is not None:
        print(f"  WhoId: {_who_text(detail.who)}", file=out)
    for name, value in detail.fields:
        print(f"  {name}: {value}", file=out)
    if detail.allow_duplicate_save is not None:
        allow = "true" if detail.allow_duplicate_save else "false"
        print(f"  (duplicate rule header allowSave={allow})", file=out)
    print(f"CRM evidence: duplicate status {detail.duplicate_status}", file=out)
    candidates = ", ".join(detail.candidate_ids) if detail.candidate_ids else "none"
    print(f"  candidates: {candidates}", file=out)
    print("  searches re-run before writing:", file=out)
    for search in detail.searches:
        print(f"    {search.criterion} = {search.value}", file=out)
    print("Review flags:", file=out)
    for flag in detail.review_flags or ("none",):
        print(f"  {flag}" + (f": {FLAG_TEXT[flag]}" if flag in FLAG_TEXT else ""), file=out)
    dependency = detail.dependency
    if dependency is not None:
        print(
            f"Depends on: action {dependency.row_id} ({dependency.kind}), "
            f"{STATUS_LABELS.get(dependency.status, dependency.status)}",
            file=out,
        )
    if detail.grant is not None:
        print(
            f"Approval: by {detail.grant.authorizer_id} ({detail.grant.interface}), "
            f"valid until {detail.grant.expires_at}",
            file=out,
        )
    else:
        print("Approval: none valid", file=out)
    if action.external_id:
        print(f"Salesforce record: {action.external_id}", file=out)
    print("History:", file=out)
    for event in app.action_history(args.row):
        reason = f" [{event.error_code}]" if event.error_code else ""
        print(
            f"  {event.at}  {event.from_status or '-'} -> {event.to_status}  "
            f"by {event.actor}{reason}",
            file=out,
        )


def cmd_decide(rt: Runtime, args: argparse.Namespace) -> None:
    reviewer = _reviewer(args)
    app = _app(rt)
    action = _verified(app, args.row)
    digest = _confirmed_hash(action.payload_hash, args.hash)
    try:
        if args.command == "approve":
            grant = app.approve(args.row, digest, reviewer)
            print(
                f"Action {args.row} approved by {reviewer.reviewer_id}, valid until "
                f"{grant.expires_at}. Nothing has been executed; run: execute {args.row}",
                file=rt.out,
            )
        elif args.command == "deny":
            app.reject(args.row, digest, reviewer)
            print(f"Action {args.row} rejected.", file=rt.out)
        else:
            app.revoke(args.row, digest, reviewer)
            print(f"Action {args.row} approval revoked; it will not be executed.", file=rt.out)
    except ServiceError as exc:
        raise CommandError(f"Refused: {exc.code}") from None


# execute, reconcile and retry name the action by row only; the CLI passes the hash of
# the verified action it just loaded, which the service checks again.


def cmd_execute(rt: Runtime, args: argparse.Namespace) -> None:
    reviewer = _reviewer(args)
    app = _app(rt)
    digest = _verified(app, args.row).payload_hash
    _print_report(rt, _run(app.execute, args.row, digest, reviewer, rt.write_tools))


def cmd_reconcile(rt: Runtime, args: argparse.Namespace) -> None:
    app = _app(rt)
    digest = _verified(app, args.row).payload_hash
    _print_report(rt, _run(app.reconcile, args.row, digest, rt.write_tools))


def cmd_retry(rt: Runtime, args: argparse.Namespace) -> None:
    reviewer = _reviewer(args)
    app = _app(rt)
    digest = _verified(app, args.row).payload_hash
    try:
        allowed_now = app.allow_retry(args.row, digest, reviewer)
    except ServiceError as exc:
        raise CommandError(_retry_refusal(args.row, exc)) from None
    if allowed_now:
        print(f"Retry allowed by {reviewer.reviewer_id}.", file=rt.out)
    _print_report(rt, _run(app.execute, args.row, digest, reviewer, rt.write_tools))


def cmd_recover(rt: Runtime, args: argparse.Namespace) -> None:
    print("Recovery done.", file=rt.out)


COMMANDS: dict[str, Callable[[Runtime, argparse.Namespace], None]] = {
    "inbox": cmd_inbox,
    "process": cmd_process,
    "list": cmd_list,
    "show": cmd_show,
    "approve": cmd_decide,
    "deny": cmd_decide,
    "revoke": cmd_decide,
    "execute": cmd_execute,
    "reconcile": cmd_reconcile,
    "retry": cmd_retry,
    "recover": cmd_recover,
}
# Commands that change or show action state start from an up-to-date state.
_PREPARED = set(COMMANDS) - {"inbox", "process"}


# Helpers


def _prepare(rt: Runtime) -> None:
    preparation = _app(rt).prepare()
    for row_id in preparation.expired:
        print(f"Approval of action {row_id} expired.", file=rt.out)
    for report in preparation.recovered:
        print(f"Recovered stale action {report.row_id}:", file=rt.out)
        _print_report(rt, report)


def _app(rt: Runtime) -> AppService:
    return AppService(rt.conn, ttl=rt.ttl, clock=rt.clock)


def _verified(app: AppService, row_id: int) -> store.ActionRow:
    try:
        return app.verified_action(row_id)
    except ServiceError as exc:
        raise CommandError(f"Action {row_id}: {exc.code}") from None


def _run(operation: Callable[..., Awaitable[Report]], *args: Any) -> Report:
    try:
        return anyio.run(operation, *args)
    except ServiceError as exc:
        raise CommandError(f"Action {args[0]}: {exc.code}") from None


def _retry_refusal(row_id: int, exc: ServiceError) -> str:
    if exc.code == "reconcile_first":
        return f"Run reconcile {row_id} first: the last attempt may have succeeded"
    if exc.code == "retry_refused":
        return f"Action {row_id} cannot be retried: {_status_line(exc.status, exc.error_code)}"
    if exc.code == "not_retryable":
        return f"Action {row_id} is not retryable ({exc.status})"
    return f"Action {row_id}: {exc.code}"


def _reviewer(args: argparse.Namespace) -> Reviewer:
    try:
        return Reviewer(args.reviewer, "cli")
    except ValueError as exc:
        raise CommandError(f"--as: {exc}") from None


def _confirmed_hash(digest: str, prefix: str) -> str:
    prefix = prefix.strip().lower()
    if len(prefix) < MIN_HASH_PREFIX or not _HEX.fullmatch(prefix):
        raise CommandError(
            f"--hash needs at least {MIN_HASH_PREFIX} hex characters of the hash shown by show"
        )
    if not digest.startswith(prefix):
        raise CommandError("The hash does not match this action; run show again and re-check it")
    return digest


def _who_text(who: TaskWho) -> str:
    if who.record_id is not None:
        return who.record_id
    return f"the Lead created by action {who.lead_action_row} ({who.lead_key})"


def _status_line(status: str, code: str | None) -> str:
    label = STATUS_LABELS.get(status, status)
    return f"{label} [{code}]" if code else label


_HINTS = {
    "not_claimable": "It is not approved, already done, waiting for its Lead, or out of attempts.",
    "key_field_not_unique": "Task writes are blocked until LeadOps_Action_Key__c is unique.",
    "lookup_failed": "Salesforce could not be checked; nothing changed. Try reconcile again.",
}


def _print_report(rt: Runtime, report: Report) -> None:
    out = rt.out
    print(f"Action {report.row_id}: {_status_line(report.status, report.code)}", file=out)
    if report.attempt:
        print(f"  attempt {report.attempt} of {store.MAX_ATTEMPTS}", file=out)
    if report.record_id:
        print(f"  Salesforce record: {report.record_id}", file=out)
    if report.code in _HINTS:
        print(f"  {_HINTS[report.code]}", file=out)
    if report.status == "failed" and report.code in ("DUPLICATE_VALUE", "key_exists"):
        print(f"  A record with this key exists; run: reconcile {report.row_id}", file=out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="leadops", description="LeadOps CRM actions")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inbox", help="list new enquiry IDs")
    process = commands.add_parser("process", help="process one enquiry and propose actions")
    process.add_argument("gmail_id")
    listing = commands.add_parser("list", help="list actions")
    listing.add_argument("--all", action="store_true", help="include rejected and superseded")
    show = commands.add_parser("show", help="show one action in full")
    show.add_argument("row", type=int)
    for name in ("approve", "deny", "revoke"):
        decide = commands.add_parser(name, help=f"{name} an action")
        decide.add_argument("row", type=int)
        decide.add_argument("--hash", required=True, help="hash prefix from show")
        decide.add_argument("--as", dest="reviewer", required=True, help="your reviewer ID")
    for name in ("execute", "retry"):
        run = commands.add_parser(name, help=f"{name} an approved action")
        run.add_argument("row", type=int)
        run.add_argument("--as", dest="reviewer", required=True, help="your reviewer ID")
    reconcile = commands.add_parser("reconcile", help="check Salesforce for an action")
    reconcile.add_argument("row", type=int)
    commands.add_parser("recover", help="expire approvals and settle stale executions")
    return parser


def main(
    argv: Sequence[str] | None = None, runtime: Callable[[], Runtime] = default_runtime
) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    rt = runtime()
    try:
        if args.command in _PREPARED:
            _prepare(rt)
        COMMANDS[args.command](rt, args)
    except CommandError as exc:
        print(str(exc), file=rt.out)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
