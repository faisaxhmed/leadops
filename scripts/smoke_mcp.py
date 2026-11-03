"""Check the MCP servers against the real Gmail account and Salesforce org.

Both servers are started in read mode as stdio child processes, as the application
starts them. The CRM checks use these synthetic records, created by hand in the org:
Account "Fjordline Dental" with Contact "Lars Berg", and Leads with the companies
"Bryggen Consulting" and "100% Clean".
"""

import json
import sys
from typing import Any

import anyio
from mcp import ClientSession

from leadops.config import Settings
from leadops.crm.search import parse_search_criteria
from leadops.integrations.salesforce_adapter import SalesforceAdapter, escape_soql_string
from leadops.mcp_client import ServerName, open_session

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

_READ_TOOLS: dict[ServerName, set[str]] = {
    "mail": {"list_new_enquiries", "get_enquiry", "get_sender_history"},
    "crm": {"search_crm", "get_crm_record", "get_crm_activity"},
}
_SEEDED_RECORDS = [
    ("Account", "Name", "Fjordline Dental"),
    ("Contact", "Name", "Lars Berg"),
    ("Lead", "Company", "Bryggen Consulting"),
    ("Lead", "Company", "100% Clean"),
]
_SEED_FIX = "create the synthetic records listed at the top of scripts/smoke_mcp.py"
_SEARCHES: list[dict[str, str]] = [
    {"company": "100% Clean"},
    {"company": "Fjordline"},
    {"name": "Ingvild Larsen"},
]


def _report(passed: bool, description: str, fix: str = "") -> bool:
    print(f"{'PASS' if passed else 'FAIL'}  {description}")
    if not passed and fix:
        print(f"      Fix: {fix}")
    return passed


async def _call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> Any:
    result = await session.call_tool(tool, arguments)
    if result.isError:
        raise RuntimeError(" ".join(getattr(block, "text", "") for block in result.content))
    content = result.structuredContent or {}
    return content.get("result", content)


async def _check_tools(session: ClientSession, server: ServerName) -> bool:
    tools = (await session.list_tools()).tools
    names = {tool.name for tool in tools}
    read_only = all(tool.annotations and tool.annotations.readOnlyHint for tool in tools)
    return _report(
        names == _READ_TOOLS[server] and read_only,
        f"{server} read mode lists only read tools: {', '.join(sorted(names))}",
    )


async def _check_mail() -> bool:
    async with open_session("mail", "read") as session:
        passed = await _check_tools(session, "mail")
        message_ids = await _call(session, "list_new_enquiries", {"max_results": 3})
        if not _report(bool(message_ids), f"list_new_enquiries returned {len(message_ids)} IDs"):
            return False
        enquiry = await _call(session, "get_enquiry", {"message_id": message_ids[0]})
        domain = enquiry["from_address"].rpartition("@")[2]
        print(f"      get_enquiry {enquiry['gmail_id']}: sender domain {domain}")
        print(f"      body length {len(enquiry['body_text'])}")
        history = await _call(
            session, "get_sender_history", {"sender_email": enquiry["from_address"]}
        )
        keys = set().union(*(item.keys() for item in history)) if history else set()
        return (
            _report(
                keys <= {"gmail_id", "thread_id", "subject", "received_at"},
                f"get_sender_history returned {len(history)} messages with fields {sorted(keys)}",
            )
            and passed
        )


def _seeded_ids() -> dict[str, str]:
    adapter = SalesforceAdapter(Settings())
    try:
        found = {}
        for sobject, field, value in _SEEDED_RECORDS:
            records = adapter.query(
                f"SELECT Id FROM {sobject} WHERE {field} = '{escape_soql_string(value)}' LIMIT 2"
            )
            print(f"      {sobject} {field}={value!r}: {len(records)} records")
            if records:
                found[value] = records[0]["Id"]
        return found
    finally:
        adapter.close()


def _search_implemented() -> bool:
    try:
        parse_search_criteria(company="Fjordline")
    except NotImplementedError:
        return False
    return True


async def _check_crm() -> bool:
    seeded = _seeded_ids()
    passed = _report(
        len(seeded) == len(_SEEDED_RECORDS),
        f"found {len(seeded)} of {len(_SEEDED_RECORDS)} seeded records",
        _SEED_FIX,
    )
    async with open_session("crm", "read") as session:
        passed = await _check_tools(session, "crm") and passed
        for label, record_id in seeded.items():
            record = await _call(session, "get_crm_record", {"record_id": record_id})
            activity = await _call(session, "get_crm_activity", {"record_id": record_id})
            print(f"      {label}: {json.dumps(record)}")
            print(f"      {label} activity: open tasks {activity['open_task_count']}")
            passed = (
                _report(
                    "@" not in json.dumps(record) + json.dumps(activity),
                    f"get_crm_record and get_crm_activity for {record['record_type']} {record_id}",
                )
                and passed
            )

        if not _search_implemented():
            print("SKIP  search_crm: search criteria parsing is not implemented yet")
            return passed
        for criteria in _SEARCHES:
            matches = await _call(session, "search_crm", criteria)
            print(f"      search_crm {criteria}: {json.dumps(matches)}")
            passed = _report(bool(matches), f"search_crm {criteria} found matches") and passed
    return passed


async def _run() -> int:
    passed = True
    for name, check in (("mail", _check_mail), ("crm", _check_crm)):
        try:
            passed = await check() and passed
        except Exception as exc:  # report every failure and carry on with the next server
            passed = _report(False, f"{name} server: {type(exc).__name__}: {exc}")
    return 0 if passed else 1


def main() -> int:
    if not live_run_confirmed("the real Gmail test account and Salesforce org"):
        return NOT_CONFIRMED_EXIT_CODE
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return anyio.run(_run)


if __name__ == "__main__":
    sys.exit(main())
