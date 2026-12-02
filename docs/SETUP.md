# Setup and operations

This guide covers installing LeadOps, connecting it to a Gmail test account and a Salesforce Developer org, and running it from the web interface or the command line. For an overview of the project, see the [README](../README.md).

To try the interface without any accounts, use the [offline demo](#offline-demo) at the end of this page.

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It installs Python 3.12 if needed.
- A Gmail test account, with a Google Cloud project that has the Gmail API enabled and a **Desktop** OAuth client. Add the test account as a test user on the consent screen.
- A Salesforce Developer org with:
  - an External Client App with the client credentials flow enabled and a Run As user set
  - a unique External ID text field `LeadOps_Key__c` on Lead
  - a text field `LeadOps_Action_Key__c` on Activity, marked External ID and Unique (case-insensitive). Task writes are refused until Salesforce reports it as unique.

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

`write` mode is started only by the application, for one request, to carry out an action a person approved. The CRM server then adds `create_lead`, `create_followup_task` and `reconcile_action`; the mail server adds `create_reply_draft` (saves an approved reply as a Gmail draft) and `reconcile_action`. Write tools take only an execution ID, a single-use claim token and the approved payload hash, never field values or text. No tool sends, deletes or changes existing email.


## Reviewing and executing CRM actions

The command line processes one enquiry, stores the Salesforce actions it proposes, and
lets a person review, approve and execute them. Nothing is approved, executed or retried
unless the matching command is run. Every command except `inbox` and `process` first marks
expired approvals and settles executions that were interrupted.

```
uv run python -m leadops.cli inbox                      # Gmail IDs of new enquiries
uv run python -m leadops.cli process GMAIL_ID           # pipeline + proposals (calls Claude)
uv run python -m leadops.cli list                       # actions and their status
uv run python -m leadops.cli show ROW                   # exact fields, CRM evidence, flags, hash
uv run python -m leadops.cli approve ROW --hash PREFIX --as NAME
uv run python -m leadops.cli deny ROW --hash PREFIX --as NAME
uv run python -m leadops.cli revoke ROW --hash PREFIX --as NAME
uv run python -m leadops.cli execute ROW --as NAME      # one attempt, writes to Salesforce
uv run python -m leadops.cli reconcile ROW              # after an unknown outcome or key conflict
uv run python -m leadops.cli retry ROW --as NAME        # another attempt, when allowed
uv run python -m leadops.cli recover                    # expiry and interrupted executions only
```

- `PREFIX` is at least the first 12 characters of the hash printed by `show`; the approval
  is bound to that exact payload and is valid for `LEADOPS_APPROVAL_TTL_HOURS` (at most 24).
- `NAME` is your reviewer name (letters, digits, `.`, `_`, `-`); it is recorded with every
  decision and execution.
- Outcomes: `SUCCEEDED` (record created), `FAILED` (Salesforce rejected it, nothing
  written), `NOT SENT` (checks could not finish, nothing written), `OUTCOME UNKNOWN` (run
  `reconcile` before anything else) and `NEEDS REVIEW` (CRM data changed or is ambiguous;
  nothing is retried).
- Leads and Tasks are only ever created, never updated or deleted. A Task for a new Lead
  waits until that Lead has been created.
- Actions are stored in `LEADOPS_DB_PATH` (default `data/leadops.db`, ignored by git).

## Web API

The web API serves the same operations over HTTP for a local web interface. It listens on `127.0.0.1` only, on `LEADOPS_API_PORT` (default 8000), and uses the same action database.

```
uv run python -m leadops.api
```

| Method and path | Purpose |
|---|---|
| `GET /api/overview` | Actions by status, enquiries by stage, the latest sync run |
| `GET /api/metrics` | Operational figures for all time and the last 30 days: enquiries processed, processing time, estimated AI cost, action outcomes, with how much of each is measured |
| `GET /api/enquiries`, `GET /api/enquiries/{gmail_id}` | Stored enquiry records (no email bodies) with their proposed actions and their stage: to decide, needs attention or done, with the next step or how it ended |
| `GET /api/enquiries/{gmail_id}/activity` | Status changes of that enquiry's actions, newest first |
| `GET /api/actions`, `GET /api/actions/{row}` | Actions; one action with its exact Salesforce fields, CRM evidence, review flags, full payload hash, approval and history |
| `GET /api/activity` | Recent status changes and sync runs |
| `POST /api/actions/{row}/approve`, `/reject`, `/revoke` | A decision on one action: `{"payload_hash": ..., "reviewer_id": ...}` |
| `POST /api/actions/{row}/execute`, `/retry` | One attempt, started by the named reviewer (same body) |
| `POST /api/actions/{row}/reconcile` | Check Salesforce after an unknown outcome or key conflict: `{"payload_hash": ...}` |
| `POST /api/enquiries/{gmail_id}/plan/run` | Approve and execute one enquiry's open Salesforce actions in one request, each named with the full hash shown (`{"actions": [{"row_id", "payload_hash"}], "reviewer_id"}`) |
| `POST /api/sync`, `GET /api/sync/runs[/{id}]` | Start Sync now (`{"requested_by": ...}`) and follow its runs |
| `GET /api/enquiries/{gmail_id}/reply` | The customer reply: fixed recipient and subject, the current version's text, status, source and warnings |
| `POST /api/enquiries/{gmail_id}/reply/revise` | Save an edited text as a new version (`{"row_id", "payload_hash", "body", "reviewer_id"}`); any approval of the earlier version is void |
| `POST /api/enquiries/{gmail_id}/reply/compose` | Write the reply by hand when no checked draft exists or the earlier one was declined (`{"body", "reviewer_id"}`) |
| `POST /api/enquiries/{gmail_id}/reply/save` | Approve exactly this version and save it as a Gmail draft (`{"row_id", "payload_hash", "reviewer_id", "acknowledge_warnings"}`) |

- Every decision and attempt names one action and carries its full 64-character payload hash; any other value is refused and nothing is recorded or sent. Approving a single action never executes it; execution is its own request. The plan request approves and executes only the actions it names, with the hashes the reviewer was shown. Nothing is approved or executed automatically.
- Execute, reconcile and retry start a write-mode CRM server (or, for a reply, a write-mode mail server) for that request only and finish even if the browser disconnects; the next read shows the outcome.
- Sync now runs in the background, one run at a time, processes at most `LEADOPS_SYNC_MAX_MESSAGES` new messages, skips messages already processed and never writes to Salesforce.
- Requests are refused unless they come from this machine with `Host` set to `127.0.0.1:PORT` or `localhost:PORT`. Requests from other sites (`Sec-Fetch-Site`, `Origin`) are refused, and every request that can change something must be JSON and carry the header `X-LeadOps-Request: 1`.
- Errors are JSON `{"error": {"code": ...}}` with fixed codes.
- Outside `/api`, the built web interface is served from `LEADOPS_FRONTEND_DIR` (default `frontend/dist`) when it exists, under the same request checks.
- External calls are bounded: MCP server start-up and handshake 30 s, each MCP request 60 s, each Gmail network operation 30 s; Salesforce and Claude calls have their own timeouts.

## Customer replies

When LeadOps drafts a reply or a clarification question and the draft passes its checks, the draft is stored as a proposed action next to the Salesforce changes. It is approved on its own, and approving it saves it as a draft in the Gmail thread of the enquiry. Nothing is ever sent: the person opens Gmail, reviews the draft and sends it themselves.

- Recipient: the single Reply-To address of the email when it is usable, otherwise its From address. An address written in the email's text is never used; when it differs, the reply says so. Several Reply-To addresses, no-reply senders and unusable addresses give no recipient, and the reply is left to Gmail.
- Subject: `Re: ` and the original subject. Recipient and subject cannot be changed; the message text can.
- An edited or hand-written text becomes a new version that must be approved again. It is refused if it is empty, longer than 10,000 characters or contains invisible, control or text-direction characters. Prices, dates, commitments, links, contact details and similar findings are shown as warnings that the approver confirms.
- A draft that failed the checks is discarded, never shown; the person can write the reply instead.
- A draft is created at most once per approved version: the message carries the header `X-LeadOps-Action`, and after an uncertain outcome LeadOps looks for that header in the thread's drafts before allowing another attempt.
- The Gmail OAuth scope `gmail.compose`, which creating drafts needs, would also permit sending. LeadOps contains no sending code and registers no sending tool; tests check both.

## Web interface

The web interface is a React + TypeScript application in `frontend/`, built into `frontend/dist` and served by the web API from the same address. It needs [Node.js](https://nodejs.org/) 20 or later.

```
cd frontend
npm install
npm run build        # then start the API: uv run python -m leadops.api
```

Open http://127.0.0.1:8000. On first use the browser asks for your name; it greets you and is recorded as the reviewer of your decisions. It is kept in that browser only and is not a login.

For development, run the API and `npm run dev` together and open http://127.0.0.1:5173; the development server forwards `/api` to the API. Fonts are bundled with the application, so the interface makes no requests to other sites.

The frontend's API types are generated from the API itself. After changing the API:

```
uv run python scripts/export_openapi.py frontend/src/api/openapi.json
cd frontend && npm run types
```

## Tests (offline)

```
uv run pytest -q
uv run ruff check .
cd frontend && npm test && npm run typecheck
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
LEADOPS_LIVE=1 uv run python scripts/smoke_reconcile.py [ROW ...]
LEADOPS_LIVE=1 uv run python scripts/smoke_gmail_draft.py ROW [--show-values]
LEADOPS_LIVE=1 uv run python scripts/smoke_api.py [--sync]
LEADOPS_LIVE=1 uv run python scripts/smoke_duplicate_keys.py --lead-row ROW --task-row ROW --confirm-duplicate-attempt
```

In PowerShell, set `$env:LEADOPS_LIVE = "1"` first and remove it afterwards with `Remove-Item Env:LEADOPS_LIVE`.

The Gmail check needs at least one synthetic email matching `GMAIL_LEAD_QUERY`, by default one with the label `leadops-inbound`. `smoke_mcp.py` starts both MCP servers in read mode and expects these synthetic records in the org: Account "Fjordline Dental" (Type Customer) with Contact "Lars Berg", Lead "Ingvild Larsen" at "Bryggen Consulting", Lead "Test Percent" at "100% Clean", and Lead "Test Wildcard" at "100X Clean". The last one is a negative control: a search for "100% Clean" must not return it, which shows that Salesforce treats the escaped `%` literally. `smoke_extraction.py` needs `ANTHROPIC_API_KEY` and makes a few small billed Claude API calls: it first checks the configured model through the Models API, then extracts details from built-in synthetic enquiries and prints outcomes without the extracted values. `smoke_duplicates.py` starts the CRM server in read mode, checks that only read tools are offered, and runs duplicate lookups for synthetic company names and an unused address against the same records; it calls only `search_crm` and prints statuses, evidence codes and record IDs. With `--exact-email ADDRESS` it also checks an exact match for a synthetic address held by exactly one seeded record, without printing the address. `smoke_drafting.py` makes a few small billed Claude API calls: it checks the configured drafting model through the Models API, then qualifies built-in synthetic enquiries with the shipped business profile and drafts a reply or clarification for each, printing statuses, violation codes and question topics; `--show` also prints the synthetic draft texts, `--raw` prints each raw model reply with every non-ASCII or invisible character escaped, and `--case NAME` runs a single case. `smoke_reconcile.py` compares executed actions (rows 1 and 2 by default) in the local action database with their Salesforce records using the same comparison as reconciliation: it checks the record ID, every approved field, and that a Task points to its Lead. Each field is reported as equal, equivalent (the same email address in another form: Salesforce stores an internationalized domain in its `xn--` ASCII form, and reconciliation compares email addresses by local part and ASCII domain), normalized (differs only by case or surrounding whitespace, not accepted) or different; the database is opened read-only and only SOQL queries are sent, and `--show-values` prints differing values. `smoke_gmail_draft.py` checks a reply saved through the web interface: for the given reply action it expects exactly one draft in the enquiry's thread carrying the action's key, with the recorded draft ID and exactly the approved recipient, subject, threading and text; it only reads the drafts list and prints addresses and text only with `--show-values`. A draft that was sent no longer appears among the drafts, so the check also shows it is still unsent. `smoke_duplicate_keys.py` checks that Salesforce rejects a second Lead and Task carrying an existing LeadOps key. It is the only code that creates records outside the approval and execution gate, so it also needs `--confirm-duplicate-attempt`, re-sends only the stored payloads of already executed actions, and runs read-only pre-checks first (unique key fields, exactly the recorded record per key); it stops at once if a create is accepted (printing the record ID to delete by hand) or its outcome is unknown, and never retries. `DUPLICATE_VALUE` proves the unique key; `DUPLICATES_DETECTED` for the Lead means the duplicate rule rejected it first, which is safe but not that proof. No email is read, written or sent. `smoke_api.py` starts the web API as a server process on a free port with a new temporary database, checks its request protections over HTTP and that it cannot be reached on the machine's network address, lists inbound Gmail message IDs through a read-mode mail server from a worker thread (as Sync now does) and starts a read-mode CRM server; with `--sync` it also runs Sync now for at most one message, which makes billed Claude API calls and stores the enquiry and any proposals in the temporary database only, and checks that nothing was approved or executed. The scripts exit non-zero on failure, and the Salesforce script prints what to fix when a check fails because of org configuration.

## Offline demo

The browser tests run the real API, store, approval flow and write gates against in-memory stand-ins for Salesforce and the Gmail mailbox, with three synthetic enquiries processed by the real pipeline. The replies are hand-written fixtures standing in for the drafting model, and the interface says that Gmail, Salesforce and the AI are simulated. No external service is contacted and no account or API key is needed.

```
cd frontend
npm install
npm run build
cd ..
uv run --offline python tests/e2e/serve.py     # serves on http://127.0.0.1:8765
```

The screenshots in the README were taken from this demo.
