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

Fill in the Salesforce values in `.env`, then save the Desktop OAuth client JSON as `secrets/gmail_credentials.json`. Both locations are ignored by git. `SF_DOMAIN_URL` must be the org's My Domain URL, ending in `.my.salesforce.com`.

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

## Smoke checks

These call the real services and are run manually, from the repository root.

```
uv run python scripts/smoke_gmail.py
uv run python scripts/smoke_salesforce.py
uv run python scripts/smoke_mcp.py
```

The Gmail check needs at least one synthetic email matching `GMAIL_LEAD_QUERY`, by default one with the label `leadops-inbound`. `smoke_mcp.py` starts both MCP servers in read mode and expects these synthetic records in the org: Account "Fjordline Dental" (Type Customer) with Contact "Lars Berg", Lead "Ingvild Larsen" at "Bryggen Consulting", and Lead "Test Percent" at "100% Clean". The scripts exit non-zero on failure, and the Salesforce script prints what to fix when a check fails because of org configuration.

## Tests

```
uv run pytest -q
uv run ruff check .
```

The default test run is offline. Tests that call real APIs are marked `integration` and are excluded by default.
