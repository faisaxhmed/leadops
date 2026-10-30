# LeadOps

LeadOps is an inbound lead management prototype for small businesses. It reads enquiries from a Gmail inbox, checks them against Salesforce, and uses the Claude API to extract details and prepare replies, while deterministic Python owns the workflow and a person approves every write. It uses a dedicated Gmail test account, a Salesforce Developer org and synthetic data only. The repository currently contains the project structure, configuration, and read-only Gmail and Salesforce adapters.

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

## Smoke checks

These call the real services and are run manually, from the repository root.

```
uv run python scripts/smoke_gmail.py
uv run python scripts/smoke_salesforce.py
```

The Gmail check needs at least one synthetic email matching `GMAIL_LEAD_QUERY`, by default one with the label `leadops-inbound`. Both scripts exit non-zero on failure, and the Salesforce script prints what to fix when a check fails because of org configuration.

## Tests

```
uv run pytest -q
uv run ruff check .
```

The default test run is offline. Tests that call real APIs are marked `integration` and are excluded by default.
