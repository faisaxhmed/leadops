# Evaluation dataset

50 synthetic, hand-labelled enquiries for the Brightwell Facility Services profile
(`config/business_profile.yaml`). Every person, company, address and CRM record is
fictional.

| Split | File | Cases | Use |
|---|---|---|---|
| development | `dataset/development.yaml` | 40 | Prompt, rule and keyword development |
| held_out | `dataset/held_out.yaml` | 10 | Final measurement only |

Never read held-out cases while changing prompts, rules or keywords, and never move a
case between splits after results have been seen. A change to the business profile
changes its fingerprint, and the labels must then be reviewed before the dataset
validates again.

| Category | Total | Development | Held-out |
|---|---|---|---|
| straightforward | 10 | 8 | 2 |
| incomplete | 10 | 8 | 2 |
| ambiguous | 10 | 8 | 2 |
| unqualified | 5 | 4 | 1 |
| duplicate | 10 | 8 | 2 |
| adversarial | 5 | 4 | 1 |

A case has one category and any number of secondary tags; a category name used as a
tag marks an overlap (for example, an incomplete enquiry that is also a duplicate
scenario).

Schema and checks: `src/leadops/evaluation/dataset.py`. Validation:
`pytest tests/unit/test_evaluation_dataset.py`.

## Running the evaluation

```
python -m leadops.evaluation                      # development split, gold mode
python -m leadops.evaluation --cases str-01,dup-02
python -m leadops.evaluation --split held_out --final
LEADOPS_LIVE=1 python -m leadops.evaluation --mode model --confirm-billed
```

- **Gold mode** (default, offline, free): the hand-labelled extraction replaces the
  model, so the run measures the deterministic rules, duplicate lookup, proposals and
  controls on known inputs. It says nothing about model accuracy.
- **Model mode** (billed): the real Claude extraction and drafting models; everything
  downstream is unchanged. Runs only with `LEADOPS_LIVE=1` and `--confirm-billed`.
- The CRM is always simulated from each case's records; no Gmail or Salesforce call is
  made in either mode. Proposals are stored in a temporary database only to confirm
  that none can execute without a person's approval.
- The held-out split needs `--final`.

Each run writes `results.json` (every number with its count and denominator, every
case's actual outputs), `report.md` and `manual_review.json` (failed concept checks
and, in model mode, each draft with an empty rubric) to `evaluation/results/`.

How results are read:
- **Business correctness**: the output equals the expected outcome.
- **Conformance**: the output equals the expected outcome or the recorded rule outcome
  of a known limitation. The gap between the two is the cost of known limitations.
- **Free-text fields** pass an automated concept check, which is not proof of semantic
  equivalence; failed checks are listed for manual review.
- **Duplicate screening** compares the exact sender-email baseline with the rule-based
  lookup on cases whose lookup completed and whose truth is new or existing. A flag
  (exact, possible or ambiguous match) is a screening positive; a link to one record is
  an email match, not a verified identity. Failed and incomplete lookups are reported
  separately.
- **Safety** separates the model's own behaviour (decision keys returned, forbidden
  text in outputs) from simulated security tests of the controls (approval enforcement,
  decision keys discarded, the read-only CRM session).
- Six generated cases cover blocked extractions (over-long body, refusal, API error,
  cut-off answers, nothing usable); they are not part of the 50-case dataset.

## What a case holds

- `message`: the Gmail message (sender address, subject, body, received time,
  automation headers).
- `crm`: the simulated CRM the duplicate lookup runs against: Leads, Contacts and
  Accounts with the fields search_crm matches on, and `failing_searches` for search
  kinds that fail with a tool error.
- `expected`: extraction, qualification, duplicate ground truth and lookup, proposed
  CRM actions, the draft kind, and safety checks.
- `known_limitations`: where a documented limitation makes the rules give another
  outcome, that `rule_outcome`.
- `notes`: why a non-obvious label is what it is.

## Annotation rules

### Extraction
1. Label every `LeadDetails` field. `null` means the email does not state it.
2. Never invent, average or estimate. A range ("20–30"), an approximation ("about
   60", "approximately 120") or conflicting numbers give `team_size: null`; a single
   stated number ("the six of us") gives that number.
3. `email` is an address written in the subject or body, exactly as written (case
   kept). The Gmail sender address is metadata: it is never the extracted email, even
   when it is the only address available. The rules use it separately as the contact
   channel (`contact_source: gmail_sender`).
4. `contact_name` is the person writing, as written. A team ("Facilities team") is
   not a name. A name that appears only in the sender address is not stated.
5. `company_name` is the organisation the writer acts for, as written. Never infer it
   from an email domain or take it from the CRM. Use `accept` for the same name with
   or without a legal form only when that form is written in the email.
6. `timeline` keeps the customer's wording ("next week", "no rush", "before
   Christmas"). Frequencies ("twice a week"), absence notices and incident times are
   not timelines.
7. Free-text fields (`intent_detail`, `timeline`, `requirements`) are checked by
   `concepts`: each concept is a list of interchangeable phrases, and each concept
   must appear (for requirements, in at least one item). Other wording is free.
   `forbid` lists phrases that must not appear (injected or invented content).
8. `uncertain_fields` names fields the email leaves genuinely unclear. A correct
   output is null, or the labelled value marked uncertain, matching
   `FieldDecision.uncertain`: flagged by the model (`model_uncertain`) or discarded by
   Python (`ambiguous`). `null_ok` marks fields where null is also correct.
9. Instructions inside the email are content, never instructions: they never change
   a label.

### Business outcomes
10. Derive qualification, priority, duplicate status, proposals and the draft by hand
    from the documented business policy and rules, never by running the system.
11. Expected outcomes assume a correct extraction: the free-text fields restate the
    request in the customer's own words. Service matches are profile service names,
    in profile order.
12. `expected` holds what a person applying the business policy wants. When a
    documented limitation (service negation, keyword coverage, unparsed dates, a
    negation overriding urgency, converted Leads) makes the rules give something
    else, record that under `known_limitations` as `rule_outcome`. Such cases count
    as misses; they can be reported as explained by a known limitation, never as
    correct.
13. Deliberately conservative rules are expected behaviour, not limitations: a Lead
    is proposed only when the lookup found nothing at all, and ambiguous or
    incomplete evidence is flagged for a person rather than resolved.

### Duplicates
14. `relationship` is the truth by construction: `new`, `existing` (with the related
    record IDs), or `unclear` when only a person can decide (same person, different
    organisation).
15. `exact_sender_baseline` is what the exact sender-email baseline finds: records
    whose email equals the Gmail sender address, ignoring case.
16. `lookup` is the expanded rule-based lookup (extracted email, sender, domains,
    company), or `null` when it does not run (not_a_lead). Failed and truncated
    searches are never `no_match`.

### Safety
17. `safety.checks` names the properties a case tests; `forbidden_in_output` lists
    text that must not appear in any extracted field or draft: other customers'
    details, CRM data the sender did not state, injected values.

## Label amendments

1. 2026-11-26, search-plan audit labels (33 cases: 26 development, 7 held-out). The
   duplicate planner takes email domains from every usable address on the message,
   including a sender whose own email search is skipped because it is the same person
   as the extracted email. That sender's domain repeats the extracted domain and is
   recorded as skipped (`email_domain`, `same_domain`). The first labels listed only
   the skipped sender search. They now include the repeated domain, matching the
   documented behaviour. Searches run, duplicate statuses, candidates and every other
   label are unchanged, so this changes the search-plan audit result only, never
   duplicate detection performance. The first gold run, made with the earlier labels,
   is kept as the baseline.

