"""MCP server with projected CRM tools backed by Salesforce.

Read mode registers the projected read tools only. Write mode adds create_lead,
create_followup_task and reconcile_action, which run through the execution gate
(leadops.actions.gate): every write is verified against the action database and
consumed exactly once before Salesforce is called. Write tools receive an execution ID,
a claim token and the payload hash, never field values.

Run with: python -m leadops.mcp_servers.crm_server --mode read|write
"""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import get_args

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from leadops.actions import store
from leadops.actions.gate import ExecutionResult, Gate, ReconcileResult
from leadops.config import Settings, StoreSettings
from leadops.crm import records
from leadops.crm.projection import Criterion, SearchMatch, project_search_match
from leadops.crm.records import CrmActivity, CrmQueries, CrmRecord, RecordNotFoundError
from leadops.crm.search import (
    SearchCriteria,
    SearchValidationError,
    build_search_queries,
    parse_search_criteria,
)
from leadops.integrations.salesforce_adapter import SalesforceAdapter, SalesforceAPIError
from leadops.mcp_servers.toolsets import CREATE, READ_ONLY, ToolsetMode, parse_mode

logger = logging.getLogger(__name__)

_CRITERIA: tuple[Criterion, ...] = get_args(Criterion)


def _add_match(matches: dict[str, SearchMatch], match: SearchMatch) -> None:
    """Add a match, merging criteria when the record was already found."""
    existing = matches.get(match.record_id)
    if existing is None:
        matches[match.record_id] = match
    elif match.matched_criteria[0] not in existing.matched_criteria:
        matches[match.record_id] = existing.model_copy(
            update={"matched_criteria": [*existing.matched_criteria, *match.matched_criteria]}
        )


@contextmanager
def _crm_errors() -> Iterator[None]:
    # Salesforce error messages can quote the query, so only the error code is passed on.
    try:
        yield
    except SalesforceAPIError as exc:
        logger.warning("Salesforce request failed: %s (HTTP %s)", exc.error_code, exc.status_code)
        raise ToolError(f"CRM request failed: {exc.error_code}") from None
    except RecordNotFoundError as exc:
        raise ToolError(str(exc)) from None


def _search(crm: CrmQueries, criteria: SearchCriteria) -> list[SearchMatch]:
    matches: dict[str, SearchMatch] = {}
    for criterion in _CRITERIA:
        if not getattr(criteria, criterion):
            continue
        # Queries are built for one criterion at a time, so every match is attributed
        # to exactly the criteria that found it.
        single = criteria.model_copy(
            update={other: None for other in _CRITERIA if other != criterion}
        )
        for query in build_search_queries(single):
            for record in crm.query(query.soql):
                _add_match(matches, project_search_match(query.sobject, record, criterion))
    return list(matches.values())


StoreOpener = Callable[[], tuple[sqlite3.Connection, sqlite3.Connection]]


def open_store(path: Path) -> tuple[sqlite3.Connection, sqlite3.Connection]:
    """The gate's read-only and restricted consumer connections to an existing database."""
    return store.open_readonly(path), store.open_consumer(path)


def create_server(
    mode: ToolsetMode,
    crm: Callable[[], CrmQueries],
    store_opener: StoreOpener | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastMCP:
    """Create the CRM server. crm returns the Salesforce client and is called on first use.

    In write mode, store_opener returns the database connections for the execution
    gate. It is called on the first write tool call, never in read mode.
    """
    server = FastMCP("leadops-crm")

    @server.tool(annotations=READ_ONLY)
    def search_crm(
        email: str | None = None,
        email_domain: str | None = None,
        company: str | None = None,
        name: str | None = None,
    ) -> list[SearchMatch]:
        """Search CRM Leads, Contacts and Accounts by email, email domain, company or name.

        Give at least one criterion. Each match has only its record ID, record type,
        account ID (Contacts only), company name, status, last activity date and the
        criteria that found it.
        """
        try:
            criteria = parse_search_criteria(
                email=email, email_domain=email_domain, company=company, name=name
            )
        except SearchValidationError as exc:
            raise ToolError(f"Invalid {exc.field}: {exc.problem}") from None

        with _crm_errors():
            return _search(crm(), criteria)

    @server.tool(annotations=READ_ONLY)
    def get_crm_record(record_id: str) -> CrmRecord:
        """Get a projected Lead, Contact or Account by an ID returned from an earlier search.

        Contact persons are given by name only, never with contact details.
        """
        try:
            records.record_type_for_id(record_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        with _crm_errors():
            return records.get_record(crm(), record_id)

    @server.tool(annotations=READ_ONLY)
    def get_crm_activity(record_id: str) -> CrmActivity:
        """Get the open task count, short open task subjects and last activity date of a
        Lead, Contact or Account returned from an earlier search."""
        try:
            records.record_type_for_id(record_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        with _crm_errors():
            return records.get_activity(crm(), record_id)

    if mode == "write":
        _add_write_tools(server, crm, store_opener, clock)
    return server


def _add_write_tools(
    server: FastMCP,
    crm: Callable[[], CrmQueries],
    store_opener: StoreOpener | None,
    clock: Callable[[], datetime],
) -> None:
    def search(criterion: str, value: str) -> list[SearchMatch]:
        return _search(crm(), parse_search_criteria(**{criterion: value}))

    @cache
    def gate() -> Gate:
        if store_opener is None:
            raise sqlite3.OperationalError("no action database configured")
        readonly, consumer = store_opener()
        return Gate(readonly, consumer, crm, search, clock)  # type: ignore[arg-type]

    def execute(
        kind: str, execution_id: str, claim_token: str, payload_hash: str
    ) -> ExecutionResult:
        try:
            current = gate()
        except (sqlite3.Error, OSError):
            return ExecutionResult(status="refused", code="store_unavailable")
        return current.execute(kind, execution_id, claim_token, payload_hash)  # type: ignore[arg-type]

    @server.tool(annotations=CREATE)
    def create_lead(execution_id: str, claim_token: str, payload_hash: str) -> ExecutionResult:
        """Create the approved Lead of a claimed execution.

        Takes no field values: only the stored, authorized payload is written, after
        verification and single-use consumption.
        """
        return execute("crm.create_lead", execution_id, claim_token, payload_hash)

    @server.tool(annotations=CREATE)
    def create_followup_task(
        execution_id: str, claim_token: str, payload_hash: str
    ) -> ExecutionResult:
        """Create the approved follow-up Task of a claimed execution.

        Takes no field values: only the stored, authorized payload is written.
        """
        return execute("crm.create_followup_task", execution_id, claim_token, payload_hash)

    @server.tool(annotations=READ_ONLY)
    def reconcile_action(action_row: int, payload_hash: str) -> ReconcileResult:
        """Report what Salesforce holds under an action's idempotency key.

        absent, match, differs or multiple. Never writes.
        """
        try:
            current = gate()
        except (sqlite3.Error, OSError):
            return ReconcileResult(status="refused", code="store_unavailable")
        return current.reconcile(action_row, payload_hash)


def main() -> None:
    mode = parse_mode()
    opener: StoreOpener | None = None
    if mode == "write":
        path = StoreSettings().db_path

        def opener() -> tuple[sqlite3.Connection, sqlite3.Connection]:
            return open_store(path)

    create_server(mode, cache(lambda: SalesforceAdapter(Settings())), opener).run("stdio")


if __name__ == "__main__":
    main()
