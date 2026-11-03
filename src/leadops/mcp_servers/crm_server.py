"""MCP server with projected, read-only CRM tools backed by Salesforce.

Run with: python -m leadops.mcp_servers.crm_server --mode read
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from typing import get_args

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from leadops.config import Settings
from leadops.crm import records
from leadops.crm.projection import Criterion, SearchMatch, project_search_match
from leadops.crm.records import CrmActivity, CrmQueries, CrmRecord, RecordNotFoundError
from leadops.crm.search import SearchValidationError, build_search_queries, parse_search_criteria
from leadops.integrations.salesforce_adapter import SalesforceAdapter, SalesforceAPIError
from leadops.mcp_servers.toolsets import READ_ONLY, ToolsetMode, parse_mode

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


def create_server(mode: ToolsetMode, crm: Callable[[], CrmQueries]) -> FastMCP:
    """Create the CRM server. crm returns the Salesforce client and is called on first use."""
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

        matches: dict[str, SearchMatch] = {}
        with _crm_errors():
            for criterion in _CRITERIA:
                if not getattr(criteria, criterion):
                    continue
                # Queries are built for one criterion at a time, so every match is
                # attributed to exactly the criteria that found it.
                single = criteria.model_copy(
                    update={other: None for other in _CRITERIA if other != criterion}
                )
                for query in build_search_queries(single):
                    for record in crm().query(query.soql):
                        _add_match(matches, project_search_match(query.sobject, record, criterion))
        return list(matches.values())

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

    return server


def main() -> None:
    mode = parse_mode()
    create_server(mode, cache(lambda: SalesforceAdapter(Settings()))).run("stdio")


if __name__ == "__main__":
    main()
