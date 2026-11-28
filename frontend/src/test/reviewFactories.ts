import type { Reply, ReplyVersion } from "../api/client";
import type { ActionDetail } from "../review/model";

const HASH = "a7ef7f1999a507389c98173e266293789d4300208e40d90d706c90c4fa264927";

export function detail(overrides: Partial<ActionDetail> = {}): ActionDetail {
  return {
    row_id: 1,
    action_id: "9dce3edd-29e2-41f3-ae41-69bcff2e52f5",
    kind: "crm.create_lead",
    version: 1,
    status: "proposed",
    attempts: 0,
    error_code: null,
    external_id: null,
    enquiry_id: "m1",
    payload_hash: HASH,
    sobject: "Lead",
    key_field: "LeadOps_Key__c",
    key: "gmail:m1",
    fields: [
      { name: "LastName", value: "Testdal" },
      { name: "Company", value: "Nordlys Testkontor AS" },
      { name: "Email", value: "sigrid.testdal@nordlys-testkontor.example" },
      { name: "LeadSource", value: "Email" },
      { name: "Status", value: "Open - Not Contacted" },
      { name: "LeadOps_Key__c", value: "gmail:m1" },
      { name: "FirstName", value: "Sigrid" },
    ],
    who: null,
    allow_duplicate_save: false,
    duplicate_status: "no_match",
    candidate_ids: [],
    searches: [
      { criterion: "company", value: "Nordlys Testkontor AS" },
      { criterion: "email", value: "sigrid.testdal@nordlys-testkontor.example" },
      { criterion: "email_domain", value: "nordlys-testkontor.example" },
    ],
    review_flags: ["name_split_suggested"],
    dependency: null,
    grant: null,
    history: [
      { from_status: null, to_status: "proposed", actor: "proposer", attempt: 0, error_code: null, at: "2026-11-21T18:36:05.870090Z" },
    ],
    ...overrides,
  };
}

export function taskDetail(overrides: Partial<ActionDetail> = {}): ActionDetail {
  return detail({
    row_id: 2,
    kind: "crm.create_followup_task",
    sobject: "Task",
    key_field: "LeadOps_Action_Key__c",
    key: "task:dd3480f655474531860a45b90622c49d",
    payload_hash: "3859bd228569a963ac0c42588dbc8315403e1c250db3ddd150b36e175cf1ad34",
    fields: [
      { name: "Subject", value: "Follow up on enquiry: Office cleaning" },
      { name: "Priority", value: "Normal" },
      { name: "Status", value: "Not Started" },
      { name: "LeadOps_Action_Key__c", value: "task:dd3480f655474531860a45b90622c49d" },
    ],
    who: { record_id: null, lead_key: "gmail:m1", lead_action_row: 1 },
    allow_duplicate_save: null,
    review_flags: [],
    dependency: {
      row_id: 1,
      kind: "crm.create_lead",
      version: 1,
      status: "proposed",
      attempts: 0,
      depends_on: null,
      enquiry_id: "m1",
      payload_hash: "a7ef7f1999a507389c98173e266293789d4300208e40d90d706c90c4fa264927",
      error_code: null,
      external_id: null,
      created_at: "2026-11-21T18:36:05.870090Z",
      updated_at: "2026-11-21T18:36:05.870090Z",
    },
    ...overrides,
  });
}

/** A customer reply as GET /api/enquiries/{id}/reply returns it. */
export function replyOut(overrides: Partial<Reply> = {}, current: Partial<ReplyVersion> | null = {}): Reply {
  return {
    recipient: "sigrid.testdal@nordlys-testkontor.example",
    recipient_source: "sender",
    no_recipient_reason: null,
    stated_email_differs: false,
    subject: "Re: Office cleaning quote request - Nordlys Testkontor AS",
    draft_kind: "reply",
    required_topics: [],
    ai_draft_status: "ok",
    ai_block_reason: null,
    can_compose: false,
    current:
      current === null
        ? null
        : {
            row_id: 3,
            version: 1,
            status: "proposed",
            payload_hash: "c".repeat(64),
            attempts: 0,
            body: "Hi Sigrid,\n\nThank you for your enquiry about weekly office cleaning.\n\nKind regards,\nBrightwell Facility Services",
            source: "ai",
            warnings: [],
            draft_id: null,
            error_code: null,
            ...current,
          },
    ...overrides,
  };
}
