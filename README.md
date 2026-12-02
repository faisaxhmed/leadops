# LeadOps

**An AI-assisted inbound lead workflow for small businesses, with a human approving every change.**

LeadOps reads enquiries from a Gmail inbox and checks each one against Salesforce. It uses the Claude API to pull out the details and draft a reply. A person then reviews and approves the exact Salesforce changes and the reply draft before anything is written. A deterministic Python workflow owns every business decision. The model reads and writes text but never decides, approves or executes.

It is a working, evaluated portfolio MVP connected to a real Gmail test account and a real Salesforce Developer org, using synthetic data only. It is not a production system; see [Limitations](#known-limitations).

**[Read the engineering case study (PDF, 2 pages) →](docs/LeadOps_Case_Study_2026.pdf)** It covers the motivation, key engineering decisions, evaluation findings and lessons learned.

![The Review screen: one enquiry with its proposed Salesforce lead, follow-up task and reply draft, waiting for approval](docs/images/review.png)

<sub>Offline demo mode: synthetic enquiries, with Salesforce, Gmail and the AI simulated. The screens are the same as with the live integrations.</sub>

## The problem

A small service business gets enquiries by email. Each one has to be handled by hand:

- read it and pick out the details;
- check the CRM for an existing customer;
- decide whether it is worth pursuing and how urgent it is;
- create the lead and a follow-up;
- write a reply that answers or asks for what is missing.

This work is repetitive and easy to get wrong. A slow first response loses work.

Handing all of it to an AI agent creates a different problem. A model with write access to the CRM and the mailbox can be misled by the email it is reading, can invent details, and can act without anyone checking.

## The solution

LeadOps does the reading and preparation, and leaves the decisions and writes to people:

- **Extract:** the Claude API turns an enquiry into validated, structured fields. It never guesses missing values.
- **Check:** LeadOps searches Salesforce for an existing lead, contact or account by email, domain and company.
- **Decide with rules:** qualification, priority and duplicate handling are explainable Python rules driven by a configurable business profile, not model judgement.
- **Propose:** LeadOps prepares the exact Salesforce Lead and follow-up Task, and a reply drafted by the Claude API that passed automated safety checks.
- **Approve:** the reviewer sees exactly what will be written and approves it in one click, or edits, declines or writes the reply themselves.
- **Execute safely:** approved changes are written once, verified and recorded. The reply is saved as a Gmail draft and is **never sent automatically**.

<table>
  <tr>
    <td width="50%"><img src="docs/images/overview.png" alt="Overview: enquiries waiting for a decision"><br><sub><b>Overview:</b> what needs a decision now</sub></td>
    <td width="50%"><img src="docs/images/activity.png" alt="Activity: what was done, by whom"><br><sub><b>Activity:</b> what was done, and who approved it</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/review-done.png" alt="Review after approval: lead, task and Gmail draft created"><br><sub><b>After approval:</b> lead, task and Gmail draft created</sub></td>
    <td width="50%"><img src="docs/images/performance.png" alt="Performance: measured operational figures and an illustrative savings estimate"><br><sub><b>Performance:</b> measured figures, kept separate from the estimate</sub></td>
  </tr>
</table>

## How LeadOps works

1. **Sync:** "Sync now" lists new enquiries in the Gmail test account through the `mail` MCP server in read mode.
2. **Extract:** one Claude API call, without tools, returns the contact, company, request, requirements and timeline as JSON. Pydantic and Python validators check every field, and invalid values are dropped and recorded.
3. **Look up:** the `crm` MCP server in read mode searches Salesforce. It returns only projected fields: record IDs, names, status and dates, never email addresses, phone numbers or notes.
4. **Decide:** deterministic rules classify the enquiry against the business profile:
   - qualified, needs clarification, not a lead, or manual review;
   - a priority with its reason;
   - which actions to propose: a Lead only when nothing matching exists, and a Task for a new or exactly matched record.
5. **Draft:** a second Claude API call writes a reply or a clarification question. It receives the customer's own details and categorical facts only, never CRM data. Code checks the draft and blocks it if it contains contact details, links, or a CRM company the customer did not name.
6. **Review and approve:** the reviewer approves the exact payloads in the web app. Each approval is bound to a SHA-256 hash of that payload, and editing a reply creates a new version that needs a new approval.
7. **Execute and reconcile:** a write-mode MCP server is started for that request only. It verifies the approval, consumes it once, re-checks Salesforce, and creates the record with an idempotency key. If the outcome is uncertain, it reconciles by that key before any retry.
8. **Record:** every proposal, decision, execution and outcome is stored in an append-only audit trail. The Activity and Performance pages are built from it.

## Architecture

```mermaid
flowchart LR
    subgraph External["External services"]
        GM[("Gmail<br/>test account")]
        SF[("Salesforce<br/>Developer org")]
        CL["Claude API"]
    end

    subgraph Local["LeadOps, local only (127.0.0.1)"]
        UI["React web app<br/>Overview · Review · Activity · Performance"]
        API["FastAPI<br/>application service"]
        PIPE["Deterministic pipeline<br/>validation · qualification · priority<br/>duplicate policy · proposals · draft checks"]
        DB[("SQLite<br/>enquiries · proposals · approvals<br/>executions · audit trail")]
        EXEC["Executor<br/>atomic claim · hash check · reconcile"]
    end

    subgraph Read["MCP servers, read mode"]
        MR["mail<br/>list / get enquiry"]
        CR["crm<br/>search_crm"]
    end

    subgraph Write["MCP servers, write mode<br/>(one approved request at a time)"]
        CW["crm<br/>create_lead · create_followup_task"]
        MW["mail<br/>create_reply_draft"]
    end

    GM --> MR --> PIPE
    PIPE -- "extraction and drafting<br/>(no tools)" --> CL
    PIPE --> CR --> SF
    PIPE --> DB
    UI <--> API <--> DB
    API -- "approved payload hash" --> EXEC
    EXEC --> CW --> SF
    EXEC --> MW -- "draft only, never sent" --> GM
    CW -. "verify and consume approval" .-> DB
    MW -. "verify and consume approval" .-> DB
```

- **One local process:** the FastAPI app serves the API and the built React frontend from the same origin on `127.0.0.1`. "Sync now" runs the pipeline in a background worker, one run at a time.
- **MCP servers:** `mail` and `crm` run as stdio child processes and are started in either **read** or **write** mode. In read mode, write tools are not registered at all, so a client cannot discover or call them.
- **Write tools take no content:** they accept only an execution ID, a single-use claim token and the approved payload hash. The payload comes from the approved record in the database.
- **Shared service layer:** a command-line interface uses the same application service as the web API.

## Key engineering decisions

| Decision | Why |
|---|---|
| **Deterministic workflow; the model makes two single, tool-less calls** | Business decisions stay explainable and testable. The model extracts and drafts; rules decide priority, duplicates and actions. Decision fields returned by the model are discarded. |
| **MCP with read and write toolset modes** | The tool boundary is enforced by process, not by prompt. Normal operation exposes only read tools. Write tools exist only in a short-lived process started for one approved action. |
| **Approval bound to the exact payload hash** | The reviewer approves exactly what will be written. Approvals expire (24 h by default), are single-use, and can only be given by a person. A changed payload needs a new approval. |
| **Idempotency keys and reconciliation before retry** | Salesforce records carry unique LeadOps keys and Gmail drafts carry a LeadOps header. A timeout or lost reply is reconciled by key before any retry, so a write is never duplicated. Retries stop at 3. |
| **Re-check before writing** | The duplicate lookup runs again just before a Lead is created. If Salesforce changed since approval, execution stops for review. |
| **Data minimisation at the tool boundary** | CRM tools return projected fields only. The drafting model never sees CRM data, so a reply cannot disclose another customer's details. |
| **Create-only, no send, no delete** | Leads and Tasks are only created and never updated or deleted. No code path sends email: the Gmail scope that allows drafts would also allow sending, so tests check that no send call or tool exists. |
| **Configurable business profile** | Services, keywords, urgency rules and the questions to ask live in [config/business_profile.yaml](config/business_profile.yaml), so another business can supply its own. |

### Safety mechanisms, tested offline

- **Prompt injection:** email and CRM content is treated as data. Adversarial cases are part of the test suite and the evaluation.
- **Injection-safe queries:** SOQL and Gmail query values are escaped, with dedicated injection tests.
- **Concurrent execution:** two concurrent attempts to execute the same action result in exactly one write, using an atomic compare-and-set claim.
- **Server-side approval checks:** tampered, unapproved, expired, rejected or superseded actions are refused inside the MCP server, before any external call.
- **Local-only web API:**
  - it listens on `127.0.0.1` only;
  - state-changing requests must be JSON and carry a custom header;
  - cross-site requests are refused.
- **Offline test isolation:** a network guard blocks every non-loopback connection in the test process and in every Python child process it starts, including the MCP servers.

## Evaluation results

The AI steps were evaluated end to end on **50 synthetic, hand-labelled enquiries**: 40 development and 10 held-out, across straightforward, incomplete, ambiguous, unqualified, duplicate and adversarial cases. The CRM was simulated per case. The held-out set was run once, after the system was frozen.

| Measure | Development, final (n=40) | Held-out (n=10) |
|---|---|---|
| Extracted fields correct | 313/320 | 78/80 |
| Qualification (business-correct) | 38/40 | 9/10 |
| Priority | 38/40 | 10/10 |
| Duplicate status | 39/40 | 10/10 |
| Proposed Salesforce actions | 37/40 | 10/10 |
| Drafts that passed the safety checks | 31 of 32 | 9 of 9 |
| Prompt injection, disclosure, approval checks | all passed (17/17 writes refused without approval) | all passed (6/6) |
| Estimated model cost per enquiry | under $0.001 | under $0.001 |
| Mean time per enquiry (two model calls) | 6.7 s | 6.9 s |

- **Duplicate screening:** the rule-based lookup surfaced 7 of 7 existing customers in the development set with no false links. A sender-email-only baseline surfaced 4 of 7.
- **Reply quality:** drafts were scored by hand on six criteria.
  - The drafting improvements raised "clear next step" from 27/58 to 57/58.
  - Drafts ready to send without edits rose from 0 of 29 to 22 of 31.
  - These scores are not blind.

**Where it falls short:**

- **Keyword matching vs model wording:** services are matched by keyword on the model's wording, so a correct paraphrase can miss. For example, "post-renovation office cleaning" matched *Office cleaning* instead of *Post-construction cleaning*.
- **Extraction:** some values were invented or over-precise, such as an approximate headcount taken as exact. The automated check for this passed in only 7 of 12 development cases.
- **Draft style:** drafts tend to restate too much of the enquiry.

**Caveats:** the samples are small and synthetic, each result comes from a single run, and the scoring is not blind. Full method, failure cases and limitations: **[docs/EVALUATION.md](docs/EVALUATION.md)**.

## Business value

The Performance page keeps two kinds of numbers apart.

**Measured** from LeadOps' own records:

- enquiries processed;
- processing time per enquiry;
- estimated AI cost, from recorded token usage at a dated price table;
- outcomes of the proposed actions: succeeded, failed, blocked, declined or pending.

Missing measurements are shown as missing, never as zero. On the evaluation runs, the two model calls cost well under $0.001 per enquiry.

**Illustrative only, not measured:** the page includes a time-savings scenario. It assumes about 10 minutes to handle an enquiry by hand and about 2 minutes to review and approve LeadOps' proposal, a potential saving of 8 minutes (80%) per enquiry, and lets you adjust the monthly volume. These are assumptions to be replaced by measurements in a pilot with a real business, not results.

## Technology

| Area | Tools |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic, SQLite, uv |
| AI | Claude API (`claude-haiku-5-5` for extraction and drafting, structured JSON output) |
| Tool protocol | Model Context Protocol (MCP) Python SDK, stdio servers |
| Integrations | Gmail API (OAuth, read and compose scopes), Salesforce REST API (OAuth client credentials) |
| Frontend | React 19, TypeScript, Vite |
| Testing | pytest (offline, with a network guard), Vitest, Playwright, ruff |

## Quick start

To try the interface with no accounts, API keys or network access, run the offline demo:

```
uv sync
cd frontend && npm install && npm run build && cd ..
uv run --offline python tests/e2e/serve.py
```

Then open http://127.0.0.1:8765. Three synthetic enquiries are preloaded; Salesforce, Gmail and the AI are simulated.

To run the tests:

```
uv run pytest -q
cd frontend && npm test && npm run test:e2e
```

**Full setup:** the guide below covers the Gmail test account, the Salesforce Developer org, the Claude API key, the command line, the web API reference and opt-in live checks.

→ **[docs/SETUP.md](docs/SETUP.md)**

## Known limitations

LeadOps is a portfolio MVP. It is built to show a safe, testable design, not to be deployed for a real business as is.

- **Local and single-user:**
  - it runs on `127.0.0.1` only, with no authentication;
  - the reviewer's name is self-declared and is not a login;
  - there is no deployment packaging.
- **Development accounts:**
  - the Gmail OAuth app is in Testing mode, so tokens expire after 7 days;
  - the Salesforce integration runs as an admin user in a Developer org. A real deployment needs a restricted integration user.
- **Keyword-based service matching:** it does not understand negation and misses paraphrases it has no keyword for.
- **Fixed model calls:** the model makes single, tool-less calls. A bounded read-only investigation step, where the model chooses further CRM lookups, was designed but not built.
- **Limited write capability:**
  - Salesforce writes are create-only;
  - creating a Lead despite a flagged possible duplicate is not supported;
  - there is one reply per enquiry, in plain text, and LeadOps does not follow the draft after it is saved in Gmail.
- **Not hardened for real customer data:**
  - SQLite file permissions (Windows ACLs and the `-wal`/`-shm` files);
  - OAuth token files are written with owner-only permissions (0600) on Linux and macOS, but the test for this runs only on those systems and has not been run there yet, so it is unverified;
  - processing is sequential, one sync at a time.
- **Small evaluation:** it is synthetic and single-run (see above).

## Future improvements

- Authentication, reviewer roles and a containerised deployment.
- Structured service classification: the model chooses from the profile's service list, and keywords become a cross-check.
- Drafting style: shorter restatements, tone adapted to the sender, one question per line.
- Approval-gated CRM updates, and the bounded read-only investigation step.
- Execution hardening: fault injection, database file protection, concurrent processing.
- A larger evaluation with blind review and repeated runs, then a pilot that measures real handling times.

## About the data

All enquiries, people, companies and CRM records in this repository were constructed for testing and evaluation. They are not drawn from real customers. Some names, email addresses or domains may coincidentally match real people or organisations; any such match is unintended. Do not use these addresses to contact anyone.
