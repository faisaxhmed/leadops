"""Synthetic action envelopes for the action store and authorization tests."""

from typing import Any
from uuid import UUID, uuid4

from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    BasisSearch,
    CrmBasis,
    LeadAction,
    LeadPayload,
    LeadRef,
    LeadTarget,
    TaskAction,
    TaskPayload,
    TaskTarget,
    lead_key,
    task_key,
)

ENQUIRY_ID = "18c2f0a9b7d3e1f4"


def no_match_basis() -> CrmBasis:
    return CrmBasis(
        duplicate_status="no_match",
        searches=(BasisSearch(criterion="email", value="kari@fjordbakeri.no"),),
        candidate_ids=(),
    )


def lead_envelope(
    action_id: UUID | None = None, version: int = 1, enquiry_id: str = ENQUIRY_ID, **payload: Any
) -> LeadAction:
    fields = {
        "first_name": "Kari",
        "last_name": "Nordmann",
        "company": "Fjord Bakeri",
        "email": "kari@fjordbakeri.no",
        "lead_source": "Email",
        "status": "Open - Not Contacted",
        "allow_duplicate_save": False,
        **payload,
    }
    return LeadAction(
        schema_version=ENVELOPE_SCHEMA,
        action_id=action_id or uuid4(),
        version=version,
        enquiry_id=enquiry_id,
        basis=no_match_basis(),
        review_flags=(),
        kind="crm.create_lead",
        target=LeadTarget(sobject="Lead", key_field="LeadOps_Key__c", key=lead_key(enquiry_id)),
        payload=LeadPayload(**fields),
    )


def task_envelope(
    action_id: UUID | None = None, version: int = 1, enquiry_id: str = ENQUIRY_ID
) -> TaskAction:
    action_id = action_id or uuid4()
    return TaskAction(
        schema_version=ENVELOPE_SCHEMA,
        action_id=action_id,
        version=version,
        enquiry_id=enquiry_id,
        basis=no_match_basis(),
        review_flags=(),
        kind="crm.create_followup_task",
        target=TaskTarget(
            sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(action_id)
        ),
        payload=TaskPayload(
            who=LeadRef(lead_key=lead_key(enquiry_id)),
            subject="Follow up: office cleaning enquiry",
            priority="Normal",
            status="Not Started",
        ),
    )
