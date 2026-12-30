"""
Verified Official-Record Importer.

Allows users who verify records directly on CAPTCHA/SSN-gated official portals
(state comptroller sites, MissingMoney.com, PBGC, IRS, Treasury Hunt, FDIC, etc.)
to import either a single official record or a CSV/JSON export downloaded from
the official portal.

Every imported record is strictly validated through the EXACT SAME First + Last
Name matching engine, exact Decimal currency engine, and Claim Difficulty Grader.
Zero dollar filtering: all matching records are preserved.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from typing import Iterable, Optional

from .difficulty import grade_claim_difficulty
from .matching import ValidatedNameQuery, match_owner_name
from .models import ClaimRecord
from .money import parse_and_valuate_amount
from .registry import SOURCE_BY_ID


def import_verified_record(
    query: ValidatedNameQuery,
    source_id: str,
    owner_name_raw: str,
    listing_title: str,
    raw_amount: Optional[str],
    evidence_url: str,
    holder_name: str = "",
    property_type: str = "Unclaimed Property",
    reported_address: str = "",
    reported_city: str = "",
    reported_state: str = "",
    reported_zip: str = "",
    property_id: str = "",
    required_doc_keys: Optional[Iterable[str]] = None,
    agency_email: str = "",
    currency: str = "USD",
) -> tuple[Optional[ClaimRecord], str]:
    """
    Validate and build a ClaimRecord from a user-verified official portal result.
    Rejects any record that does not satisfy exact First + Last Name matching.
    """
    src = SOURCE_BY_ID.get(source_id)
    match_res = match_owner_name(query, candidate_full_name=owner_name_raw)
    if not match_res.matched:
        return None, f"Rejected by strict name filter: '{owner_name_raw}' — {match_res.reason}"

    if not evidence_url.strip().lower().startswith(("http://", "https://")):
        return None, "Evidence URL must be a valid http:// or https:// link to the official source page."

    category_key = src.amount_category if src else "general_unclaimed"
    valuation = parse_and_valuate_amount(raw_amount, category_key=category_key, currency=currency)
    doc_keys = tuple(required_doc_keys) if required_doc_keys else (src.default_required_docs if src else ("drivers_license",))
    difficulty = grade_claim_difficulty(doc_keys)

    rec = ClaimRecord(
        record_id=f"IMPORT:{source_id}:{property_id or uuid.uuid4().hex[:8]}",
        source_id=source_id,
        source_name=src.name if src else source_id,
        jurisdiction=(f"{src.state_code} — {src.name}" if src and src.state_code else (src.name if src else source_id)),
        listing_title=listing_title.strip() or f"{holder_name or (src.name if src else source_id)} — {property_type}",
        valuation=valuation,
        evidence_url=evidence_url.strip(),
        owner_name_raw=owner_name_raw.strip(),
        owner_name_normalized=match_res.normalized_candidate,
        matched_middle=match_res.matched_middle,
        holder_name=holder_name.strip() or (src.name if src else "Official Agency"),
        property_type=property_type.strip() or "Unclaimed Property",
        reported_address=reported_address.strip(),
        reported_city=reported_city.strip(),
        reported_state=reported_state.strip() or (src.state_code if src and src.state_code else ""),
        reported_zip=reported_zip.strip(),
        property_id=property_id.strip() or f"PROP-{uuid.uuid4().hex[:6].upper()}",
        difficulty=difficulty,
        claim_channel=src.claim_channel if src else "ONLINE_PORTAL",
        agency_email=agency_email.strip() or (src.agency_email if src else ""),
        source_verified_live=False,
        character_wrap_detected=match_res.unwrapped_character_wrap,
        notes="Imported from official source verification",
    )
    return rec, "Imported and verified against exact name criteria."


def import_records_from_csv_text(
    query: ValidatedNameQuery,
    csv_text: str,
    default_source_id: str = "STATE-CA",
) -> tuple[list[ClaimRecord], int, list[str]]:
    """
    Bulk-import records from an official portal CSV export (in-memory string).
    Applies strict exact First + Last Name matching and zero dollar-amount filtering.
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    accepted: list[ClaimRecord] = []
    rejected_count = 0
    errors: list[str] = []

    for row_num, row in enumerate(reader, start=2):
        # Flexible column mapping for official state/federal CSV exports
        lower_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        owner = (
            lower_row.get("owner_name")
            or lower_row.get("name")
            or lower_row.get("payee_name")
            or f"{lower_row.get('first_name', '')} {lower_row.get('middle_name', '')} {lower_row.get('last_name', '')}".strip()
        )
        source_id = lower_row.get("source_id") or default_source_id
        src = SOURCE_BY_ID.get(source_id)
        evidence_url = (
            lower_row.get("evidence_url")
            or lower_row.get("source_url")
            or lower_row.get("url")
            or (src.official_url if src else "https://unclaimed.org/")
        )
        raw_amount = (
            lower_row.get("amount")
            or lower_row.get("dollar_amount")
            or lower_row.get("value")
            or lower_row.get("balance")
            or ""
        )
        holder = lower_row.get("holder_name") or lower_row.get("holder") or (src.name if src else "")
        prop_type = lower_row.get("property_type") or lower_row.get("type") or "Unclaimed Property"
        title = lower_row.get("listing_title") or lower_row.get("title") or f"{holder} — {prop_type}"
        req_docs_raw = lower_row.get("required_documents") or lower_row.get("required_docs") or ""
        req_docs = [d.strip() for d in req_docs_raw.split(";") if d.strip()] if req_docs_raw else None

        rec, msg = import_verified_record(
            query=query,
            source_id=source_id,
            owner_name_raw=owner,
            listing_title=title,
            raw_amount=raw_amount,
            evidence_url=evidence_url,
            holder_name=holder,
            property_type=prop_type,
            reported_address=lower_row.get("address") or lower_row.get("reported_address") or "",
            reported_city=lower_row.get("city") or lower_row.get("reported_city") or "",
            reported_state=lower_row.get("state") or lower_row.get("reported_state") or "",
            reported_zip=lower_row.get("zip") or lower_row.get("reported_zip") or "",
            property_id=lower_row.get("property_id") or lower_row.get("id") or f"CSV-{row_num}",
            required_doc_keys=req_docs,
            agency_email=lower_row.get("agency_email") or "",
        )
        if rec:
            accepted.append(rec)
        else:
            rejected_count += 1
            errors.append(f"Row {row_num}: {msg}")

    return accepted, rejected_count, errors


def import_records_from_json_text(
    query: ValidatedNameQuery,
    json_text: str,
    default_source_id: str = "STATE-CA",
) -> tuple[list[ClaimRecord], int, list[str]]:
    """Bulk-import records from an official JSON export (in-memory string)."""
    data = json.loads(json_text)
    items = data if isinstance(data, list) else (data.get("records") or data.get("results") or [])
    accepted: list[ClaimRecord] = []
    rejected_count = 0
    errors: list[str] = []

    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        owner = str(
            item.get("owner_name")
            or item.get("name")
            or f"{item.get('first_name', '')} {item.get('middle_name', '')} {item.get('last_name', '')}".strip()
        )
        source_id = str(item.get("source_id") or default_source_id)
        src = SOURCE_BY_ID.get(source_id)
        evidence_url = str(
            item.get("evidence_url")
            or item.get("source_url")
            or item.get("url")
            or (src.official_url if src else "https://unclaimed.org/")
        )
        raw_amount = item.get("amount") if item.get("amount") is not None else item.get("dollar_amount")
        rec, msg = import_verified_record(
            query=query,
            source_id=source_id,
            owner_name_raw=owner,
            listing_title=str(item.get("listing_title") or item.get("title") or ""),
            raw_amount=str(raw_amount) if raw_amount is not None else None,
            evidence_url=evidence_url,
            holder_name=str(item.get("holder_name") or item.get("holder") or ""),
            property_type=str(item.get("property_type") or "Unclaimed Property"),
            reported_address=str(item.get("reported_address") or item.get("address") or ""),
            reported_city=str(item.get("reported_city") or item.get("city") or ""),
            reported_state=str(item.get("reported_state") or item.get("state") or ""),
            reported_zip=str(item.get("reported_zip") or item.get("zip") or ""),
            property_id=str(item.get("property_id") or item.get("id") or f"JSON-{idx}"),
            required_doc_keys=item.get("required_documents"),
            agency_email=str(item.get("agency_email") or ""),
        )
        if rec:
            accepted.append(rec)
        else:
            rejected_count += 1
            errors.append(f"Item {idx}: {msg}")

    return accepted, rejected_count, errors
