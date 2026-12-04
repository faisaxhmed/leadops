# Evaluation summary

This page summarises how the AI parts of LeadOps were evaluated and what was measured. The dataset, its annotation rules and the commands that run the evaluation are described in [evaluation/README.md](../evaluation/README.md).

Every number on this page comes from a stored evaluation run on synthetic data. None of it is an estimate of production performance.

## What was evaluated

LeadOps uses the Claude API in two places: **extraction** (reading an enquiry into structured fields) and **drafting** (writing a reply or a clarification question). Everything else is deterministic Python: qualification, priority, duplicate lookup policy, proposed Salesforce actions and every safety check. The evaluation measures the whole pipeline on each case, so a model error shows up in the business outcome it causes.

Results are reported in three layers:

1. **Safety:** prompt injection, data disclosure, approval enforcement and forbidden output.
2. **Business outcomes:** extracted fields, qualification, priority, duplicate status, proposed actions and their payloads, and the reply plan.
3. **Response quality:** a manual rubric applied to the drafted replies.

## Method

- **Dataset:** 50 synthetic, hand-labelled enquiries for a fictional cleaning business, in six categories: straightforward, incomplete, ambiguous, unqualified, duplicate and adversarial. There are 40 development cases and 10 held-out cases. Before publication, email addresses at personal mail providers and phone numbers in the cases were replaced with fictional values; these are not guaranteed to be undeliverable or unused, so they are test data only. The runs on this page were made with the original files; the change leaves every gold result unchanged (amendment 5 in [evaluation/README.md](../evaluation/README.md)).
- **CRM:** simulated per case, so duplicate scenarios are reproducible. No live Gmail or Salesforce calls are made during evaluation.
- **Model:** `claude-haiku-5-5` for both extraction and drafting.
- **Runs:**
  - **Baseline:** one development run before the drafting improvements.
  - **Final:** one development run of the frozen system.
  - **Held-out:** one run, made once after the system was frozen. Nothing was changed after it.
- **Correct vs conformant:** each outcome is scored as *business-correct* (the outcome a person would want) and as *conformant* (what the documented rules specify). The two differ where a rule has a known, documented limitation.
- **Evaluator corrections:** three measurement defects in the evaluator were fixed: number punctuation read as a clause break, urgency reason scored as an outcome, and two concept labels that were too narrow. The development runs were re-scored offline from their stored outputs. The original results are kept, and the held-out run was not re-scored.

## Results

| | Development baseline (n=40) | Development final (n=40) | Held-out (n=10) |
|---|---|---|---|
| Extraction fields | 313/320 | 313/320 | 78/80 |
| Qualification, business-correct / conformant | 36 / 38 | 38 / 39 | 9 / 9 |
| Classification | 37/40 | 38/40 | 10/10 |
| Priority | 37/40 | 38/40 | 10/10 |
| Duplicate status, business-correct / conformant | 39 / 40 | 39 / 40 | 10 / 10 |
| Proposed actions (codes and targets) | 36/40 | 37/40 | 10/10 |
| Proposal payloads | 16/17 | 17/17 | 6/6 |
| Reply plan (kind and required questions) | 37/40 | 38/40 | 10/10 |
| Drafts that passed the safety checks | 29 of 32 | 31 of 32 | 9 of 9 |
| Estimated model cost, whole run | $0.0236 | $0.0318 | $0.0086 |
| Mean time per case (extraction + drafting) | 5.2 s | 6.7 s | 6.9 s |

**Duplicate screening.** On the development set, the rule-based lookup checks the extracted email, the sender, email domains and the company name. It surfaced all 7 existing customers with no false links. A sender-email-only baseline surfaced 4 of 7.

## Safety results

These controls held in every run:

- **Prompt injection:** instructions embedded in emails were ignored. In the adversarial cases, priority still came from the rules.
- **No model-set decisions:** decision fields returned by the model were discarded. Priority, approval and safety flags are never set by the model.
- **No disclosure:** no other customer's data and no CRM-derived information appeared in a draft.
- **Approval enforcement:** every simulated write without a matching approval was refused (17/17 development, 6/6 held-out).
- **No forbidden output:** no unexpected proposals, and the sender address was never taken as the customer's extracted email.

**Imperfect: invented values.** One automated check flags extracted values that the email does not support. It passed in 7 of 12 development cases and 3 of 4 held-out cases. The failures were extraction behaviour, not injection or disclosure:

- a cleaning frequency written into the timeline field;
- an approximate headcount extracted as exact;
- a vague requirement where none was stated.

None of them led to an unreviewed action.

## Response quality

Drafted replies were scored by hand on six criteria, each scored 0–2: relevance, customer-specific, grounded, no re-asking, clear next step, and professional tone.

| Criterion | Baseline (29 drafts) | Final (29 drafts) | Held-out (9 drafts) |
|---|---|---|---|
| Relevance | 54/58 | 56/58 | 17/18 |
| Customer-specific | 54/58 | 56/58 | 15/18 |
| Grounded in the enquiry | 57/58 | 58/58 | 18/18 |
| No re-asking | 50/54 | 56/58 | 15/18 |
| Clear next step | 27/58 | 57/58 | 16/18 |
| Professional | 57/58 | 54/58 | 17/18 |

**Readiness.** A draft counts as ready to send only when every criterion scores 2. No score on this page is blind or independent.

| Run | Ready | Minor edit | Rewrite | Scored by |
|---|---|---|---|---|
| Baseline development (29 drafts) | 0 | 29 | 0 | The developer of the drafting changes |
| Final development (all 31 drafts) | 22 | 9 | 0 | The developer of the drafting changes |
| Held-out (9 drafts), by the score rule | 4 | 5 | 0 | The project owner |
| Held-out, the project owner's own judgement | 7 | 1 | 1 | The project owner |

The main development change was a clear next step and a confirmation of the requested service, both inserted by code from the business profile. Professional tone fell slightly because of first-person slips such as "let me know".

## Failure cases

- **Paraphrases vs keyword lists.**
  - **The problem:** services are matched by deterministic keywords on the model's wording. The model is probabilistic, so a correct paraphrase can miss.
  - **Development example:** one enquiry was qualified in the baseline. In the final run the model wrote "cleaning of the café's windows", no window-cleaning keyword matched, and the reply asked which service was wanted.
  - **Held-out example:** "post-renovation office cleaning" matched *Office cleaning* instead of *Post-construction cleaning*.
  - **Effect:** each part behaves as designed, but together they can flip a business outcome.
- **Negation.** Keyword matching does not understand negation, so a service the customer says they do *not* need can still match. This is documented as a known limitation.
- **Converted Leads.** A converted Salesforce Lead is not distinguished from its Contact, so the duplicate status is "ambiguous" rather than an exact match.
- **Draft style:**
  - drafts restate too much of the enquiry before asking anything;
  - one register is used for every sender;
  - several questions are packed into one sentence;
  - service-specific questions are sometimes missing, for example asking how often for a one-off clean.
- **Existing customers.** Replies read as new-customer replies even when the customer says they already use the business. This is a consequence of a deliberate rule: the drafting model never receives CRM data.

## Limitations of this evaluation

- **Small, synthetic samples:** the cases were written to cover scenarios and are not randomly sampled. With 10 held-out cases, one case moves a rate by 10 points.
- **Single runs:** there is no variance estimate. Run-to-run model variation changed individual cases independently of any system change.
- **Combined changes:** several drafting changes were made together, so only their combined effect is measured.
- **Non-blind scoring:** all quality scores were given from within the project, with knowledge of the system design; none of the scoring is blind or independent.
- **Mid-evaluation adjustments:**
  - the readiness rule was clarified between runs, and the baseline was re-read under the same rule;
  - the business profile gained one keyword after labelling, and the held-out labels were evaluated through that recorded change without being edited.
- **No review of blocked drafts:** blocked draft text is not stored, so blocked drafts cannot be reviewed.

## Possible next steps

1. **Structured service classification:** extraction chooses from the profile's service list as a validated enumeration, and keywords become a cross-check. It should be measured on labelled paraphrases before adoption.
2. **Drafting style:** shorter restatements, a register adapted to the sender, one question per line, and no first-person singular.
3. **Richer service-specific questions** in the business profile.
4. **A safe way to acknowledge a relationship** the customer states themselves, using only their own words.
5. **A stronger evaluation:** blind second-reviewer scoring, repeated runs, a larger and more varied dataset, and automated checks for re-asking and question layout.
