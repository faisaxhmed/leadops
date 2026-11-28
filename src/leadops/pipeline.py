"""One enquiry through the domain core: extraction, qualification, duplicate lookup,
drafting and recommendations.

process_enquiry() composes the existing components and adds no decisions of its own:

1. Extraction (extract_lead). A blocked extraction stops here; nothing later runs.
2. Qualification (qualify) on the extracted fields and the Gmail message signals.
3. Duplicate lookup through the read-only search_crm tool, except for not_a_lead
   enquiries. Without a CRM session the lookup is recorded as not run; failed searches
   are recorded as failed (lookup_failed), never as no match.
4. Drafting: plan_draft decides; the drafting model is called only for a DraftRequest.
   CRM company names from the lookup go to the local disclosure check only, never to
   the model.
5. Recommendations (recommend).

Read-only: nothing is stored, sent or written, no task is created and nothing is
approved. The CRM session is wrapped so that only search_crm can be called. Known
external failures are handled by the components (blocked extraction, failed search,
blocked draft); any other exception is a programming error and propagates.
"""

import logging

from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict

from leadops.business_profile import BusinessProfile
from leadops.drafting import (
    DraftingModel,
    DraftOutcome,
    DraftRequest,
    DraftSkip,
    crm_company_names,
    draft_reply,
    greeting_is_reliable,
    plan_draft,
)
from leadops.duplicates import (
    DuplicateAssessment,
    ToolSession,
    assess_duplicates,
    lookup_duplicates,
    plan_duplicate_searches,
)
from leadops.extraction_model import Enquiry, ExtractionModel
from leadops.extraction_pipeline import ExtractionOutcome, extract_lead
from leadops.integrations.gmail_adapter import RawEmail
from leadops.qualification import QualificationResult, message_signals, qualify
from leadops.recommendations import RecommendationSet, recommend

logger = logging.getLogger(__name__)

# The only MCP tool the pipeline may call.
PIPELINE_TOOLS = frozenset({"search_crm"})


class ReadOnlySession:
    """Passes search_crm calls to the wrapped session and refuses every other tool.

    A refused call raises PermissionError: the pipeline never asks for another tool,
    so a refusal is a programming error, not a business outcome.
    """

    def __init__(self, session: ToolSession) -> None:
        self._session = session

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        if name not in PIPELINE_TOOLS:
            raise PermissionError(f"the pipeline may not call the tool {name!r}")
        return await self._session.call_tool(name, arguments)


class EnquiryResult(BaseModel):
    """Every outcome for one enquiry. In memory only.

    duplicates is None when the lookup did not run (blocked extraction, not_a_lead, or
    no CRM session); drafting is None when no draft was planned (blocked extraction).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    gmail_id: str
    extraction: ExtractionOutcome
    qualification: QualificationResult | None = None
    duplicates: DuplicateAssessment | None = None
    drafting: DraftOutcome | DraftSkip | None = None
    # What the drafting model received, when a draft was planned: kept so a person's
    # edits can be checked against the same customer statements.
    draft_request: DraftRequest | None = None
    recommendations: RecommendationSet


async def process_enquiry(
    email: RawEmail,
    *,
    extraction_model: ExtractionModel,
    drafting_model: DraftingModel,
    profile: BusinessProfile,
    crm_session: ToolSession | None,
) -> EnquiryResult:
    """Run one enquiry through the domain core. crm_session must be a read-mode crm
    session (or None when the CRM is not available)."""
    extraction = extract_lead(Enquiry.from_raw_email(email), extraction_model)
    if extraction.blocked or extraction.result is None:
        return _finish(
            EnquiryResult(gmail_id=email.gmail_id, extraction=extraction,
                          recommendations=recommend(extraction))
        )  # fmt: skip

    qualification = qualify(extraction, message_signals(email), profile)

    duplicates: DuplicateAssessment | None = None
    crm_names: tuple[str, ...] = ()
    if qualification.classification != "not_a_lead" and crm_session is not None:
        plan = plan_duplicate_searches(extraction.result.details, email)
        outcomes = await lookup_duplicates(ReadOnlySession(crm_session), plan)
        duplicates = assess_duplicates(plan, outcomes)
        crm_names = crm_company_names(outcomes)

    details = extraction.result.details
    reliable = any(
        greeting_is_reliable(email.subject, email.body_text, address, details.email)
        for address in (email.from_address, *email.reply_to)
    )
    planned = plan_draft(extraction, qualification, profile, greet_by_name=reliable)
    drafting: DraftOutcome | DraftSkip = (
        draft_reply(planned, drafting_model, crm_names=crm_names)
        if isinstance(planned, DraftRequest)
        else planned
    )

    return _finish(
        EnquiryResult(
            gmail_id=email.gmail_id,
            extraction=extraction,
            qualification=qualification,
            duplicates=duplicates,
            drafting=drafting,
            draft_request=planned if isinstance(planned, DraftRequest) else None,
            recommendations=recommend(extraction, qualification, duplicates, drafting),
        )
    )


def _finish(result: EnquiryResult) -> EnquiryResult:
    """Log one line of IDs and codes; never customer text."""
    qualification = result.qualification
    drafting = result.drafting
    logger.info(
        "Enquiry processed: gmail_id=%s extraction=%s classification=%s priority=%s "
        "duplicates=%s drafting=%s actions=%s",
        result.gmail_id,
        result.extraction.block_reason or result.extraction.status,
        qualification.reason if qualification else "-",
        (qualification.priority if qualification else None) or "-",
        result.duplicates.status if result.duplicates else "not_run",
        _drafting_code(drafting),
        ",".join(result.recommendations.actions),
    )
    return result


def _drafting_code(drafting: DraftOutcome | DraftSkip | None) -> str:
    if drafting is None:
        return "-"
    if isinstance(drafting, DraftSkip):
        return f"skipped:{drafting.reason}"
    return drafting.block_reason or drafting.status
