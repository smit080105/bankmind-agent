"""Shared data models used across agents, the policy engine, and the API."""
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class RequestType(str, Enum):
    LOAN_RATE_NEGOTIATION = "loan_rate_negotiation"
    FEE_WAIVER = "fee_waiver"
    CREDIT_LIMIT_INCREASE = "credit_limit_increase"
    RETENTION_OFFER = "retention_offer"


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(..., min_length=1, max_length=64)
    request_type: RequestType
    customer_message: str = Field(
        ..., min_length=1, max_length=4000,
        description="What the customer actually asked for, in their words."
    )
    requested_value: Optional[float] = Field(
        default=None,
        ge=0,
        le=100_000_000,
        description="e.g. desired rate (8.5), fee amount to waive, requested credit limit increase as a percentage (40), or retention credit amount."
    )
    loan_id: Optional[str] = Field(default=None, max_length=64)
    account_id: Optional[str] = Field(default=None, max_length=64)
    fee_type: Optional[str] = Field(default=None, max_length=100)
    is_temporary: bool = Field(
        default=False,
        description="Whether a requested credit limit increase is temporary.",
    )
    closing_all_accounts: bool = Field(
        default=False,
        description="True if the customer is threatening to close every account (a full exit), not just one product."
    )
    bank_error: bool = Field(
        default=False,
        description="True if the customer says the bank caused the fee. Also detected from the message.",
    )
    competitor_proof: Optional[str] = Field(
        default=None, max_length=100,
        description="Reference of a competitor's written offer, or 'none' if the customer can't show one.",
    )

    @field_validator("competitor_proof")
    @classmethod
    def normalize_competitor_proof(cls, value: Optional[str]) -> Optional[str]:
        """Typing "None" or "N/A" in the form must not count as proof."""
        value = (value or "").strip()
        if value.lower() in ("none", "no", "n/a", "na", "-", "nil"):
            return "none"
        return value or None

    @field_validator("fee_type")
    @classmethod
    def normalize_fee_type(cls, value: Optional[str]) -> Optional[str]:
        """One spelling per fee, so goodwill and repeat counts can't be split."""
        if not value:
            return value
        name = "_".join(value.lower().replace("-", " ").replace("_", " ").split())
        name = name.removesuffix("_fee")
        return "late_payment" if name == "late" else name


class TraceStep(BaseModel):
    agent: str
    action: str
    detail: str


class Decision(BaseModel):
    customer_id: str
    request_type: RequestType
    outcome: str            # "approved" | "escalated" | "counter_offer" | "needs_information"
    terms: dict[str, Any] = Field(default_factory=dict)
    reasoning: str
    policy_citations: list[str] = Field(default_factory=list)
    trace: list[TraceStep] = Field(default_factory=list)
    conversation_id: Optional[str] = Field(default=None, description="Set while the customer can reply or accept an offer")
    case_id: Optional[str] = Field(default=None, description="Tracked case ID if escalated to HITL queue")
    record_hash: Optional[str] = Field(default=None, description="Cryptographic SHA-256 ledger hash for audit integrity")
    pii_redacted: bool = Field(default=False, description="Whether sensitive PII was masked before LLM processing")


class ConversationReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=1000, pattern=r".*\S.*")


class EscalationReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(..., pattern="^(approve|reject|override)$")
    reviewer_notes: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        pattern=r".*\S.*",
    )
    overridden_terms: Optional[dict[str, float]] = Field(
        default=None,
        description="Terms overridden by underwriter",
    )


class AuditVerificationResponse(BaseModel):
    valid: bool
    message: str
    total_records: int
    broken_at_id: Optional[int] = None
