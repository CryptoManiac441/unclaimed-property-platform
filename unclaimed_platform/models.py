"""
Core domain data models for the Unclaimed Property Platform.
All data lives strictly in RAM during the active session (zero SQL/Firebase/disk DB).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from .difficulty import DifficultyGrade
from .money import AmountValuation


class SourceAccessMode(str, Enum):
    """Transparent classification of how a source can be queried."""

    LIVE_PUBLIC_API = "LIVE_PUBLIC_API"
    LIVE_OPEN_DATA = "LIVE_OPEN_DATA"
    OFFICIAL_PORTAL_REQUIRED = "OFFICIAL_PORTAL_REQUIRED"
    PRIVATE_CUSTODIAN_INQUIRY = "PRIVATE_CUSTODIAN_INQUIRY"


class QueryPathStatus(str, Enum):
    """Transparent live execution result for each queried state or 45-path source."""

    QUERIED_LIVE_OK = "QUERIED_LIVE_OK"
    QUERIED_LIVE_NO_MATCH = "QUERIED_LIVE_NO_MATCH"
    PORTAL_AUTH_OR_CAPTCHA = "PORTAL_AUTH_OR_CAPTCHA"
    PRIVATE_INQUIRY_READY = "PRIVATE_INQUIRY_READY"
    ENDPOINT_UNREACHABLE = "ENDPOINT_UNREACHABLE"
    CUSTOM_API_READY = "CUSTOM_API_READY"


class SortOrder(str, Enum):
    """Supported sorting modes for unclaimed property results."""

    AMOUNT_DESC = "amount_desc"
    AMOUNT_ASC = "amount_asc"
    DIFFICULTY_DESC = "difficulty_desc"  # Hardest to claim -> Easiest to claim
    DIFFICULTY_ASC = "difficulty_asc"    # Easiest to claim -> Hardest to claim


@dataclass(frozen=True)
class SourceDefinition:
    """Metadata describing a US state portal or one of the 45 non-state query paths."""

    source_id: str  # e.g., "STATE-CA" or "PATH-01" .. "PATH-45"
    name: str
    scope: str  # "STATE", "FEDERAL", "INSURANCE_COURTS_LOCAL", "NICHE_FINANCIAL", "DEEP_CUT", "OBSCURE", "PHYSICAL_LAND", "EDGE_CASE"
    category_number: Optional[int]  # 1..45 for the 45 query paths, None for states
    state_code: Optional[str]  # "CA", "NY", ... for states
    description: str
    official_url: str
    search_url_template: str  # Official deep link (may use {first} / {last} placeholders where supported)
    access_mode: SourceAccessMode
    amount_category: str  # Key in CATEGORY_ESTIMATE_BENCHMARKS
    default_required_docs: tuple[str, ...]
    claim_channel: str  # "ONLINE_PORTAL", "MAIL_FORM", "EMAIL_INQUIRY", "HYBRID"
    agency_email: str = ""
    disclosure_policy: str = ""
    live_endpoint: str = ""  # Real public JSON/HTTP endpoint if available
    api_key_env_hint: str = ""  # Optional user-supplied API key slot name


class ClaimProgressStage(str, Enum):
    """Structured milestone stages for per-claim progress tracking (0% -> 100%)."""

    DISCOVERED = "DISCOVERED"                   # 15%
    DOCS_READY = "DOCS_READY"                   # 30%
    DRAFT_STAGED = "DRAFT_STAGED"               # 50%
    SUBMITTED = "SUBMITTED"                     # 65%
    RESPONSE_RECEIVED = "RESPONSE_RECEIVED"     # 80%
    APPROVED_PAYMENT = "APPROVED_PAYMENT"       # 90%
    PAID_CLOSED = "PAID_CLOSED"                 # 100%


STAGE_PROGRESS_PERCENT: dict[ClaimProgressStage, tuple[int, str]] = {
    ClaimProgressStage.DISCOVERED: (15, "15% — Discovered / Verified Match"),
    ClaimProgressStage.DOCS_READY: (30, "30% — Wizard & Required Docs Ready"),
    ClaimProgressStage.DRAFT_STAGED: (50, "50% — Claim Draft Staged (Awaiting Human Approval)"),
    ClaimProgressStage.SUBMITTED: (65, "65% — Claim Submitted (Daily Email Monitoring Armed)"),
    ClaimProgressStage.RESPONSE_RECEIVED: (80, "80% — Agency Response Received (Prepared Reply Ready)"),
    ClaimProgressStage.APPROVED_PAYMENT: (90, "90% — Approved / Payment Issued by Agency"),
    ClaimProgressStage.PAID_CLOSED: (100, "100% — Funds Received & Claim Closed"),
}


@dataclass
class ProgressEvent:
    """Timestamped milestone or agency email update entry for a claim."""

    timestamp_iso: str
    stage: str
    summary: str


@dataclass
class ClaimRecord:
    """A single verified unclaimed property record matching exact First + Last Name."""

    record_id: str
    source_id: str
    source_name: str
    jurisdiction: str  # e.g., "California (CA)", "Federal — FDIC", "Path #4 — U.S. DOL"
    listing_title: str  # Displayed top-left
    valuation: AmountValuation  # Displayed visually prominent directly underneath title, left-aligned
    evidence_url: str  # Exact source URL directly underneath dollar amount, left-aligned
    owner_name_raw: str
    owner_name_normalized: str
    matched_middle: str
    holder_name: str
    property_type: str
    reported_address: str
    reported_city: str
    reported_state: str
    reported_zip: str
    property_id: str
    difficulty: DifficultyGrade
    claim_channel: str
    agency_email: str = ""
    source_verified_live: bool = True
    character_wrap_detected: bool = False
    retrieved_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    notes: str = ""
    progress_stage: ClaimProgressStage = ClaimProgressStage.DISCOVERED
    progress_history: list[ProgressEvent] = field(default_factory=list)
    gmail_thread_id: str = ""
    last_checked_iso: str = ""

    @property
    def progress_percent(self) -> int:
        return STAGE_PROGRESS_PERCENT.get(self.progress_stage, (15, ""))[0]

    @property
    def progress_label(self) -> str:
        return STAGE_PROGRESS_PERCENT.get(self.progress_stage, (15, self.progress_stage.value))[1]

    def advance_progress(self, new_stage: ClaimProgressStage, summary: str) -> None:
        """Record a timestamped progress transition on this claim."""
        self.progress_stage = new_stage
        self.progress_history.append(
            ProgressEvent(
                timestamp_iso=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                stage=new_stage.value,
                summary=summary,
            )
        )


@dataclass
class PathExecutionReport:
    """Transparent audit entry showing what happened on each queried state / path."""

    source_id: str
    source_name: str
    scope: str
    status: QueryPathStatus
    matches_found: int
    raw_records_scanned: int
    elapsed_ms: int
    official_url: str
    detail: str
    http_status: Optional[int] = None


def sort_claim_records(records: list[ClaimRecord], order: SortOrder) -> list[ClaimRecord]:
    """
    Deterministic sorting across all results with ZERO filtering.
    - AMOUNT_DESC: Largest dollar amount -> Least (exact amounts tie-break above estimates)
    - AMOUNT_ASC: Least dollar amount -> Largest
    - DIFFICULTY_DESC: Hardest to claim -> Easiest to claim
    - DIFFICULTY_ASC: Easiest to claim -> Hardest to claim
    """
    if order == SortOrder.AMOUNT_DESC:
        return sorted(
            records,
            key=lambda r: (r.valuation.sort_value, not r.valuation.is_estimated, r.listing_title.lower()),
            reverse=True,
        )
    if order == SortOrder.AMOUNT_ASC:
        return sorted(
            records,
            key=lambda r: (r.valuation.sort_value, r.valuation.is_estimated, r.listing_title.lower()),
        )
    if order == SortOrder.DIFFICULTY_DESC:
        return sorted(
            records,
            key=lambda r: (r.difficulty.score, r.difficulty.tier, r.valuation.sort_value),
            reverse=True,
        )
    if order == SortOrder.DIFFICULTY_ASC:
        return sorted(
            records,
            key=lambda r: (r.difficulty.score, r.difficulty.tier, -r.valuation.sort_value),
        )
    return list(records)
