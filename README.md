# LeadOps

LeadOps is an inbound lead management prototype for small businesses. It reads enquiries from a Gmail inbox, checks them against Salesforce, and uses the Claude API to extract details and prepare replies, while deterministic Python owns the workflow and a person approves every write. It uses a dedicated Gmail test account, a Salesforce Developer org and synthetic data only. The repository currently contains the project structure, configuration, read-only Gmail and Salesforce adapters, and the `mail` and `crm` MCP servers with their read tools.

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It installs Python 3.12 if needed.
- A Gmail test account, with a Google Cloud project that has the Gmail API enabled and a **Desktop** OAuth client. Add the test account as a test user on the consent screen.
- A Salesforce Developer org with:
  - an External Client App with the client credentials flow enabled and a Run As user set
  - a unique External ID text field `LeadOps_Key__c` on Lead
  - a text field `LeadOps_Action_Key__c` on Activity

## Setup

```
uv sync
cp .env.example .env
```

Fill in the Salesforce values and `ANTHROPIC_API_KEY` in `.env`, then save the Desktop OAuth client JSON as `secrets/gmail_credentials.json`. Both locations are ignored by git. `SF_DOMAIN_URL` must be the org's My Domain URL, ending in `.my.salesforce.com`.

## Authenticate Gmail

```
uv run python scripts/gmail_auth.py
```

This opens a browser for sign-in and saves the token to `secrets/gmail_token.json`. While the consent screen is in Testing mode, refresh tokens expire after 7 days. Run the command again when LeadOps reports that authorization is no longer valid.

## MCP servers

Each server runs as a stdio child process and is started in a toolset mode. In `read` mode only read tools are registered, so a connected client cannot discover or call a write tool.

```
uv run python -m leadops.mcp_servers.mail_server --mode read
uv run python -m leadops.mcp_servers.crm_server --mode read
```

| Server | Tool | Returns |
|---|---|---|
| mail | `list_new_enquiries` | Message IDs matching `GMAIL_LEAD_QUERY` |
| mail | `get_enquiry` | One enquiry, including its body text |
| mail | `get_sender_history` | Earlier emails from the same address: IDs, dates and short subjects |
| crm | `search_crm` | Lead, Contact and Account matches: record ID, type, account ID (Contacts), company name, status, last activity date, and which criteria matched |
| crm | `get_crm_record` | A projected Lead, Contact or Account; contact persons by name only |
| crm | `get_crm_activity` | Open task count, short open task subjects and last activity date |

CRM tools never return email addresses, phone numbers or free-text fields. `leadops.mcp_client` starts a server and discovers its tools; servers receive only `GMAIL_*` and `SF_*` variables from the parent environment.

## Tests (offline)

```
uv run pytest -q
uv run ruff check .
```

The default test run never contacts Gmail, Salesforce or any other external service:

- A network guard blocks every connection and DNS lookup except to the loopback interface, in the test process and in every Python child process the tests start, including the MCP servers. A blocked attempt fails the test even if the code under test catches the error.
- Tests run from a temporary directory with `.env` loading turned off, and with every `SF_*`, `GMAIL_*` and `ANTHROPIC_*` variable removed from the environment, so real credentials cannot be picked up.
- Security tests, such as the SOQL and Gmail query injection cases, run in this offline suite.

To also keep `uv` itself from downloading packages, run `uv run --offline pytest -q`.

## Live checks (opt-in)

Anything that calls the real services needs an explicit opt-in: the environment variable `LEADOPS_LIVE=1`. Without it, live tests are skipped and the smoke scripts exit with code 2 before loading any configuration.

Live pytest tests are marked `integration`. They are deselected by default and run only when they are selected and the variable is set:

```
LEADOPS_LIVE=1 uv run pytest -m integration          # bash
$env:LEADOPS_LIVE = "1"; uv run pytest -m integration  # PowerShell
```

The smoke scripts are run manually, from the repository root:

```
LEADOPS_LIVE=1 uv run python scripts/smoke_gmail.py
LEADOPS_LIVE=1 uv run python scripts/smoke_salesforce.py
LEADOPS_LIVE=1 uv run python scripts/smoke_mcp.py
LEADOPS_LIVE=1 uv run python scripts/smoke_extraction.py
LEADOPS_LIVE=1 uv run python scripts/smoke_duplicates.py
LEADOPS_LIVE=1 uv run python scripts/smoke_drafting.py
```

In PowerShell, set `$env:LEADOPS_LIVE = "1"` first and remove it afterwards with `Remove-Item Env:LEADOPS_LIVE`.

The Gmail check needs at least one synthetic email matching `GMAIL_LEAD_QUERY`, by default one with the label `leadops-inbound`. `smoke_mcp.py` starts both MCP servers in read mode and expects these synthetic records in the org: Account "Fjordline Dental" (Type Customer) with Contact "Lars Berg", Lead "Ingvild Larsen" at "Bryggen Consulting", Lead "Test Percent" at "100% Clean", and Lead "Test Wildcard" at "100X Clean". The last one is a negative control: a search for "100% Clean" must not return it, which shows that Salesforce treats the escaped `%` literally. `smoke_extraction.py` needs `ANTHROPIC_API_KEY` and makes a few small billed Claude API calls: it first checks the configured model through the Models API, then extracts details from built-in synthetic enquiries and prints outcomes without the extracted values. `smoke_duplicates.py` starts the CRM server in read mode, checks that only read tools are offered, and runs duplicate lookups for synthetic company names and an unused address against the same records; it calls only `search_crm` and prints statuses, evidence codes and record IDs. With `--exact-email ADDRESS` it also checks an exact match for a synthetic address held by exactly one seeded record, without printing the address. `smoke_drafting.py` makes a few small billed Claude API calls: it checks the configured drafting model through the Models API, then qualifies built-in synthetic enquiries with the shipped business profile and drafts a reply or clarification for each, printing statuses, violation codes and question topics; `--show` also prints the synthetic draft texts, `--raw` prints each raw model reply with every non-ASCII or invisible character escaped, and `--case NAME` runs a single case. No email is read, written or sent. The scripts exit non-zero on failure, and the Salesforce script prints what to fix when a check fails because of org configuration.
