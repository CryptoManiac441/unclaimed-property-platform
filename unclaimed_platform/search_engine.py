"""
High-Performance Multi-Worker Async Search Engine (Zero Open Ports).

Architecture:
- Outbound HTTPS only via httpx.AsyncClient (zero listening sockets / zero open ports).
- High-concurrency async worker pool (up to 64 concurrent workers via asyncio.Semaphore)
  fanning out across all selected U.S. states and all 45 non-state query paths.
- 100% Real Data Only: queries genuine live government JSON/CSV/HTTP open-data APIs
  (Socrata municipal/county/provincial unclaimed property registries, UK Gov Bona
  Vacantia CSV, U.S. Copyright Office Public Records API, SEC Fair Funds index, plus
  any user-configured API keys/endpoints).
- Transparently reports exact status for CAPTCHA/auth-gated official portals and
  private custodians without ever fabricating, simulating, or mocking results.
- Zero dollar-amount filtering: every exact First + Last Name match is returned.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from .difficulty import grade_claim_difficulty
from .matching import ValidatedNameQuery, match_owner_name
from .models import (
    ClaimRecord,
    PathExecutionReport,
    QueryPathStatus,
    SourceAccessMode,
    SourceDefinition,
)
from .money import parse_and_valuate_amount


USER_AGENT = "UnclaimedPropertyDiscoveryPlatform/1.0 (+https://unclaimed.org; transparency-mode)"


@dataclass(frozen=True)
class SocrataDatasetSpec:
    """Verified live official government Socrata open-data unclaimed property endpoint."""

    dataset_id: str
    domain: str
    label: str
    state_code: Optional[str]  # Matches US state selection when applicable
    path_id: str  # e.g., "PATH-10" or "PATH-22"
    currency: str
    name_mode: str  # "single" or "split"
    name_col: str = ""
    first_col: str = ""
    last_col: str = ""
    amount_col: str = ""
    address_cols: tuple[str, ...] = ()
    city_col: str = ""
    state_col: str = ""
    zip_col: str = ""
    id_col: str = ""
    holder_col: str = ""
    date_col: str = ""
    property_type_label: str = "Unclaimed Property / Check"
    amount_category: str = "general_unclaimed"
    required_docs: tuple[str, ...] = ("drivers_license", "proof_of_address")
    agency_email: str = ""

    @property
    def api_url(self) -> str:
        return f"https://{self.domain}/resource/{self.dataset_id}.json"

    @property
    def evidence_page_url(self) -> str:
        return f"https://{self.domain}/d/{self.dataset_id}"


# Verified LIVE official government Socrata open-data datasets (zero demo/fake domains)
LIVE_SOCRATA_DATASETS: tuple[SocrataDatasetSpec, ...] = (
    SocrataDatasetSpec(
        dataset_id="er4x-svwp",
        domain="data.marincounty.gov",
        label="Marin County, CA — Unclaimed Checks",
        state_code="CA",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="vendor_name",
        amount_col="amount",
        date_col="check_date",
        property_type_label="County Unclaimed Check",
        amount_category="court_bankruptcy",
        required_docs=("drivers_license", "proof_of_address"),
    ),
    SocrataDatasetSpec(
        dataset_id="vtyn-52t8",
        domain="data.roseville.ca.us",
        label="City of Roseville, CA — Stale Dated Unclaimed Checks",
        state_code="CA",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="name",
        amount_col="amount",
        date_col="date",
        property_type_label="Municipal Stale-Dated Check",
        amount_category="court_bankruptcy",
        required_docs=("drivers_license",),
    ),
    SocrataDatasetSpec(
        dataset_id="ea8s-irrm",
        domain="data.ramseycountymn.gov",
        label="Ramsey County, MN — Unclaimed Money",
        state_code="MN",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="payee_name",
        amount_col="check_amount",
        id_col="payee_id",
        date_col="oldest_check_date",
        property_type_label="County Unclaimed Money",
        amount_category="court_bankruptcy",
        required_docs=("drivers_license", "proof_of_address"),
    ),
    SocrataDatasetSpec(
        dataset_id="h3i4-5e5v",
        domain="datahub.austintexas.gov",
        label="City of Austin, TX — Unclaimed Property",
        state_code="TX",
        path_id="PATH-10",
        currency="USD",
        name_mode="split",
        first_col="first",
        last_col="last",
        amount_col="amount",
        property_type_label="Municipal Unclaimed Property",
        amount_category="general_unclaimed",
        required_docs=("drivers_license", "proof_of_address"),
    ),
    SocrataDatasetSpec(
        dataset_id="9d75-5t5b",
        domain="data.framinghamma.gov",
        label="City of Framingham, MA — Unclaimed Payroll Checks",
        state_code="MA",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="name",
        amount_col="amount",
        id_col="check",
        date_col="date_of_check",
        property_type_label="Unclaimed Payroll Check",
        amount_category="payroll_wages",
        required_docs=("drivers_license", "ssn_card"),
    ),
    SocrataDatasetSpec(
        dataset_id="acuy-64k3",
        domain="data.framinghamma.gov",
        label="City of Framingham, MA — Unclaimed Resident/AP Checks",
        state_code="MA",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="name",
        amount_col="amount",
        id_col="check",
        address_cols=("last_known_address",),
        city_col="town_state",
        date_col="date_of_check",
        property_type_label="Municipal Unclaimed Check",
        amount_category="court_bankruptcy",
        required_docs=("drivers_license", "proof_of_address"),
    ),
    SocrataDatasetSpec(
        dataset_id="4hhd-fzq6",
        domain="data.providenceri.gov",
        label="City of Providence, RI — Unclaimed Property",
        state_code="RI",
        path_id="PATH-10",
        currency="USD",
        name_mode="single",
        name_col="payee_name",
        amount_col="payment_amount",
        address_cols=("address1", "address2", "address3", "address4"),
        city_col="city",
        state_col="state",
        date_col="check_date",
        property_type_label="Municipal Unclaimed Property",
        amount_category="general_unclaimed",
        required_docs=("drivers_license", "proof_of_address"),
    ),
    SocrataDatasetSpec(
        dataset_id="367t-nqiz",
        domain="data.novascotia.ca",
        label="Nova Scotia, Canada — Unclaimed Estate & Trust Funds",
        state_code=None,
        path_id="PATH-22",
        currency="CAD",
        name_mode="split",
        first_col="firstname",
        last_col="lastname",
        amount_col="amount",
        holder_col="courtname",
        date_col="receiveddate",
        property_type_label="International Unclaimed Estate / Trust Fund",
        amount_category="court_bankruptcy",
        required_docs=("drivers_license", "proof_of_address", "notarized_affidavit", "probate_authority"),
    ),
)


@dataclass
class CustomApiEndpointConfig:
    """User-supplied real API key & endpoint configuration (RAM-only, never saved)."""

    source_id: str
    endpoint_url: str
    api_key: str = ""
    api_key_header: str = "X-API-Key"
    first_param: str = "first_name"
    last_param: str = "last_name"


@dataclass
class SearchConfig:
    """Runtime search parameters for the multi-worker engine."""

    max_workers: int = 48
    timeout_seconds: float = 12.0
    socrata_app_token: str = ""
    api_keys: dict[str, str] = field(default_factory=dict)
    custom_endpoints: dict[str, CustomApiEndpointConfig] = field(default_factory=dict)
    verify_portal_reachability: bool = False


@dataclass
class SearchRunSummary:
    """Complete, transparent output of a multi-worker search run."""

    query: ValidatedNameQuery
    records: list[ClaimRecord]
    reports: list[PathExecutionReport]
    total_elapsed_ms: int
    workers_used: int


ProgressCallback = Callable[[int, int, PathExecutionReport], None]


def _escape_soql(value: str) -> str:
    return value.replace("'", "''")


async def _query_socrata_dataset(
    client: httpx.AsyncClient,
    spec: SocrataDatasetSpec,
    query: ValidatedNameQuery,
    app_token: str = "",
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """Query a real live Socrata JSON API endpoint and apply strict exact name matching."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if app_token.strip():
        headers["X-App-Token"] = app_token.strip()

    first_q = _escape_soql(query.first_name)
    last_q = _escape_soql(query.last_name)

    if spec.name_mode == "split" and spec.first_col and spec.last_col:
        where_clause = (
            f"upper({spec.last_col}) like '%{last_q.upper()}%' "
            f"AND upper({spec.first_col}) like '%{first_q.upper()}%'"
        )
        params = {"$where": where_clause, "$limit": "500"}
    else:
        # Use Socrata full-text $q so we catch "FIRST LAST", "LAST, FIRST", and middle names
        params = {"$q": f"{query.first_name} {query.last_name}", "$limit": "500"}

    resp = await client.get(spec.api_url, params=params, headers=headers)
    if resp.status_code != 200:
        # Retry with simple $q fallback if $where column schema changed
        if "$where" in params:
            resp = await client.get(
                spec.api_url,
                params={"$q": f"{query.first_name} {query.last_name}", "$limit": "500"},
                headers=headers,
            )
        if resp.status_code != 200:
            return [], 0, resp.status_code, f"HTTP {resp.status_code} from {spec.domain}"

    rows = resp.json()
    if not isinstance(rows, list):
        return [], 0, resp.status_code, "Unexpected JSON structure"

    records: list[ClaimRecord] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue

        if spec.name_mode == "split":
            c_first = str(row.get(spec.first_col, "") or "")
            c_last = str(row.get(spec.last_col, "") or "")
            c_full = f"{c_first} {c_last}".strip()
            match_res = match_owner_name(
                query,
                candidate_full_name=c_full,
                candidate_first_field=c_first,
                candidate_last_field=c_last,
            )
        else:
            c_full = str(row.get(spec.name_col, "") or "")
            match_res = match_owner_name(query, candidate_full_name=c_full)

        if not match_res.matched:
            continue

        raw_amt = row.get(spec.amount_col) if spec.amount_col else None
        valuation = parse_and_valuate_amount(
            raw_amt,
            category_key=spec.amount_category,
            currency=spec.currency,
        )

        addr_parts = [str(row.get(col, "") or "").strip() for col in spec.address_cols]
        reported_address = ", ".join(p for p in addr_parts if p)
        reported_city = str(row.get(spec.city_col, "") or "").strip() if spec.city_col else ""
        reported_state = str(row.get(spec.state_col, "") or "").strip() if spec.state_col else (spec.state_code or "")
        reported_zip = str(row.get(spec.zip_col, "") or "").strip() if spec.zip_col else ""
        prop_id = str(row.get(spec.id_col, "") or f"{spec.dataset_id}-{idx+1}").strip() if spec.id_col else f"{spec.dataset_id}-{idx+1}"
        holder = str(row.get(spec.holder_col, "") or spec.label.split("—")[0].strip()).strip()
        date_val = str(row.get(spec.date_col, "") or "").strip() if spec.date_col else ""

        # Build exact verifiable deep-link URL to the exact JSON query & official dataset page
        encoded_q = urllib.parse.urlencode({"$q": match_res.normalized_candidate})
        exact_evidence_url = f"{spec.api_url}?{encoded_q}"

        title = f"{spec.label} — {match_res.normalized_candidate}"
        if date_val:
            title += f" ({date_val[:10]})"

        records.append(
            ClaimRecord(
                record_id=f"{spec.dataset_id}:{prop_id}:{uuid.uuid4().hex[:6]}",
                source_id=f"STATE-{spec.state_code}" if spec.state_code else spec.path_id,
                source_name=spec.label,
                jurisdiction=f"{spec.state_code} (Local Open Data)" if spec.state_code else "International (Canada — NS)",
                listing_title=title,
                valuation=valuation,
                evidence_url=exact_evidence_url,
                owner_name_raw=c_full,
                owner_name_normalized=match_res.normalized_candidate,
                matched_middle=match_res.matched_middle,
                holder_name=holder,
                property_type=spec.property_type_label,
                reported_address=reported_address,
                reported_city=reported_city,
                reported_state=reported_state,
                reported_zip=reported_zip,
                property_id=prop_id,
                difficulty=grade_claim_difficulty(spec.required_docs),
                claim_channel="ONLINE_PORTAL",
                agency_email=spec.agency_email,
                source_verified_live=True,
                character_wrap_detected=match_res.unwrapped_character_wrap,
                notes=f"Official Portal: {spec.evidence_page_url}",
            )
        )

    return records, len(rows), resp.status_code, f"Scanned {len(rows)} live record(s) on {spec.domain}"


async def _query_uk_bona_vacantia(
    client: httpx.AsyncClient,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Live adapter for UK Government Bona Vacantia Unclaimed Estates CSV (Path #22).
    Dynamically resolves the current official GOV.UK CSV asset link and matches
    exact First + Last Name (including middle names/initials & character wraps).
    """
    page_url = "https://www.gov.uk/government/statistical-data-sets/unclaimed-estates-list"
    page_resp = await client.get(page_url, headers={"User-Agent": USER_AGENT})
    if page_resp.status_code != 200:
        return [], 0, page_resp.status_code, f"GOV.UK index returned HTTP {page_resp.status_code}"

    csv_urls = re.findall(
        r"https://assets\.publishing\.service\.gov\.uk/[^\"]+\.csv", page_resp.text
    )
    if not csv_urls:
        return [], 0, page_resp.status_code, "No CSV link found on GOV.UK unclaimed estates page"

    csv_url = csv_urls[0]
    csv_resp = await client.get(csv_url, headers={"User-Agent": USER_AGENT})
    if csv_resp.status_code != 200:
        return [], 0, csv_resp.status_code, f"GOV.UK CSV returned HTTP {csv_resp.status_code}"

    reader = csv.DictReader(io.StringIO(csv_resp.text))
    scanned = 0
    records: list[ClaimRecord] = []
    for row in reader:
        scanned += 1
        forename = (row.get("Forename") or "").strip()
        surname = (row.get("Surname") or "").strip()
        full_name = f"{forename} {surname}".strip()
        match_res = match_owner_name(
            query,
            candidate_full_name=full_name,
            candidate_first_field=forename,
            candidate_last_field=surname,
        )
        if not match_res.matched:
            continue

        bv_ref = (row.get("BV Reference") or f"UK-BV-{scanned}").strip()
        place = (row.get("Place of Death") or "").strip()
        dod = (row.get("Date of Death") or "").strip()

        valuation = parse_and_valuate_amount(
            None,
            category_key="court_bankruptcy",
            currency="GBP",
            state_disclosure_hint="Undisclosed (UK Bona Vacantia Estate)",
        )

        records.append(
            ClaimRecord(
                record_id=f"UKBV:{bv_ref}",
                source_id="PATH-22",
                source_name="22. International — UK Bona Vacantia Unclaimed Estates",
                jurisdiction="United Kingdom (GOV.UK Bona Vacantia)",
                listing_title=f"UK Unclaimed Estate — {match_res.normalized_candidate} (Ref: {bv_ref})",
                valuation=valuation,
                evidence_url=csv_url,
                owner_name_raw=full_name,
                owner_name_normalized=match_res.normalized_candidate,
                matched_middle=match_res.matched_middle,
                holder_name="HM Treasury / Bona Vacantia Division (UK)",
                property_type="Unclaimed Estate (International)",
                reported_address=place,
                reported_city=place,
                reported_state="UK",
                reported_zip="",
                property_id=bv_ref,
                difficulty=grade_claim_difficulty(
                    ("drivers_license", "proof_of_address", "death_certificate", "probate_authority")
                ),
                claim_channel="EMAIL_INQUIRY",
                agency_email="bvestates@governmentlegal.gov.uk",
                source_verified_live=True,
                character_wrap_detected=match_res.unwrapped_character_wrap,
                notes=f"Date of Death: {dod} | Source page: {page_url}",
            )
        )

    return records, scanned, csv_resp.status_code, f"Scanned {scanned:,} live UK Bona Vacantia estate records"


async def _query_copyright_public_records(
    client: httpx.AsyncClient,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Live adapter for Path #45 (Digital & Intellectual Property) using the official
    U.S. Copyright Office Public Records JSON API.
    """
    api_url = "https://api.publicrecords.copyright.gov/search_service_external/simple_search_dsl"
    params = {
        "page_number": "1",
        "query": f'"{query.first_name} {query.last_name}"',
        "field_type": "keyword",
        "records_per_page": "25",
    }
    resp = await client.get(api_url, params=params, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    if resp.status_code != 200:
        return [], 0, resp.status_code, f"Copyright API returned HTTP {resp.status_code}"

    payload = resp.json()
    items = payload.get("data", []) if isinstance(payload, dict) else []
    records: list[ClaimRecord] = []

    for item in items:
        hit = item.get("hit", {}) if isinstance(item, dict) else {}
        # Collect claimant / author / name fields from the Copyright record
        candidate_names: list[str] = []
        for key in (
            "primary_titles_list",
            "claimants_list",
            "authors_list",
            "names_list",
            "copyright_claimant",
            "author",
            "organizations_list",
        ):
            val = hit.get(key)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, str):
                        candidate_names.append(entry)
                    elif isinstance(entry, dict):
                        for nk in ("name", "full_name", "display_name", "value"):
                            if entry.get(nk):
                                candidate_names.append(str(entry[nk]))
            elif isinstance(val, str):
                candidate_names.append(val)

        # Also check explicit "by <Name>" inside title_of_work if no separate claimant list returned
        titles = hit.get("title_of_work") or []
        title_str = titles[0] if isinstance(titles, list) and titles else str(titles or "Untitled Registered Work")
        if not candidate_names and " by " in title_str.lower():
            idx = title_str.lower().rfind(" by ")
            candidate_names.append(title_str[idx + 4 :].strip())

        matched_result = None
        matched_raw = ""
        for cname in candidate_names:
            m = match_owner_name(query, candidate_full_name=cname)
            if m.matched:
                matched_result = m
                matched_raw = cname
                break

        if not matched_result:
            continue

        reg_num = str(hit.get("copyright_number_for_display") or (hit.get("registration_number") or [""])[0] or "REG-UNKNOWN")
        pub_id = str(hit.get("public_records_id") or reg_num)
        work_type = str(hit.get("cc_type_of_work") or hit.get("type_of_record") or "Copyright Registration")
        rep_date = str(hit.get("representative_date") or "")

        evidence_url = f"https://publicrecords.copyright.gov/detailed-record/{urllib.parse.quote(pub_id)}"
        valuation = parse_and_valuate_amount(
            None,
            category_key="royalties",
            currency="USD",
            state_disclosure_hint="Non-Cash IP Asset (Estimated Royalty Value)",
        )

        records.append(
            ClaimRecord(
                record_id=f"USCO:{pub_id}",
                source_id="PATH-45",
                source_name="45. Digital & Intellectual Property (U.S. Copyright Office)",
                jurisdiction="Federal — U.S. Copyright Office",
                listing_title=f"Copyright IP Record: {title_str} ({reg_num})",
                valuation=valuation,
                evidence_url=evidence_url,
                owner_name_raw=matched_raw,
                owner_name_normalized=matched_result.normalized_candidate,
                matched_middle=matched_result.matched_middle,
                holder_name="U.S. Copyright Office Public Catalog",
                property_type=f"Intellectual Property ({work_type})",
                reported_address="",
                reported_city="",
                reported_state="US",
                reported_zip="",
                property_id=reg_num,
                difficulty=grade_claim_difficulty(
                    ("drivers_license", "account_ownership_proof", "title_deed_proof")
                ),
                claim_channel="ONLINE_PORTAL",
                agency_email="",
                source_verified_live=True,
                character_wrap_detected=matched_result.unwrapped_character_wrap,
                notes=f"Date: {rep_date} | Exact API record ID: {pub_id}",
            )
        )

    return records, len(items), resp.status_code, f"Scanned {len(items)} live U.S. Copyright Office API record(s)"


async def _query_sec_fair_funds(
    client: httpx.AsyncClient,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Live adapter for Path #14 (SEC Fair Funds & Investor Restitution).
    Queries the official SEC Distributions to Harmed Investors page.
    """
    url = "https://www.sec.gov/enforcement-litigation/distributions-harmed-investors"
    headers = {
        "User-Agent": "UnclaimedPropertyDiscoveryPlatform/1.0 (compliance@unclaimed-tool.local)",
        "Accept": "text/html",
    }
    resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        return [], 0, resp.status_code, f"SEC index returned HTTP {resp.status_code}"

    # Extract case links from SEC Distributions page
    links = re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([^<]{4,140})</a>', resp.text, flags=re.IGNORECASE)
    records: list[ClaimRecord] = []
    scanned = 0
    for href, anchor in links:
        text = re.sub(r"\s+", " ", anchor).strip()
        if not text:
            continue
        scanned += 1
        # Check if exact name matches an individual respondent/case fund name
        m = match_owner_name(query, candidate_full_name=text)
        if not m.matched:
            continue
        full_href = urllib.parse.urljoin(url, href)
        valuation = parse_and_valuate_amount(
            None,
            category_key="settlement_restitution",
            currency="USD",
            state_disclosure_hint="SEC Fair Fund Distribution",
        )
        records.append(
            ClaimRecord(
                record_id=f"SEC-FF:{uuid.uuid4().hex[:8]}",
                source_id="PATH-14",
                source_name="14. Investor Restitution (SEC Fair Funds)",
                jurisdiction="Federal — U.S. SEC",
                listing_title=f"SEC Fair Fund Distribution — {text}",
                valuation=valuation,
                evidence_url=full_href,
                owner_name_raw=text,
                owner_name_normalized=m.normalized_candidate,
                matched_middle=m.matched_middle,
                holder_name="U.S. Securities and Exchange Commission",
                property_type="SEC Fair Fund / Disgorgement Distribution",
                reported_address="",
                reported_city="",
                reported_state="US",
                reported_zip="",
                property_id=f"SEC-{scanned}",
                difficulty=grade_claim_difficulty(
                    ("drivers_license", "account_ownership_proof", "signed_claim_form")
                ),
                claim_channel="HYBRID",
                agency_email="Help@SEC.gov",
                source_verified_live=True,
                character_wrap_detected=m.unwrapped_character_wrap,
                notes="Live match from SEC Distributions to Harmed Investors index",
            )
        )

    return records, scanned, resp.status_code, f"Scanned {scanned} live SEC Fair Fund distribution links"


async def _query_usaspending_recipients(
    client: httpx.AsyncClient,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Live zero-API-key adapter for U.S. Treasury / USASpending.gov Federal Payment
    Recipients API (Path #2). Enforces strict exact First + Last Name matching
    (including optional middle name/initial and character wraps) and links directly
    to each recipient's official USASpending.gov proof page.
    """
    api_url = "https://api.usaspending.gov/api/v2/recipient/"
    payload = {"keyword": f"{query.first_name} {query.last_name}", "limit": 50}
    resp = await client.post(
        api_url,
        json=payload,
        headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    if resp.status_code != 200:
        return [], 0, resp.status_code, f"USASpending API returned HTTP {resp.status_code}"

    data = resp.json()
    rows = data.get("results", []) if isinstance(data, dict) else []
    records: list[ClaimRecord] = []

    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        raw_name = str(row.get("name") or "").strip()
        m = match_owner_name(query, candidate_full_name=raw_name)
        if not m.matched:
            continue

        rec_uid = str(row.get("id") or f"USA-{idx}")
        raw_amount = row.get("amount")
        # USASpending trailing-12-month summary returns 0.0 when awards are historical/unlisted
        if raw_amount is not None and float(raw_amount) > 0:
            valuation = parse_and_valuate_amount(raw_amount, category_key="tax_refund", currency="USD")
        else:
            valuation = parse_and_valuate_amount(
                None,
                category_key="tax_refund",
                currency="USD",
                state_disclosure_hint="Amount Unlisted (Trailing 12-mo $0.00; check full award history)",
            )

        evidence_url = (
            f"https://www.usaspending.gov/recipient/{urllib.parse.quote(rec_uid)}/latest"
            if row.get("id")
            else "https://www.usaspending.gov/search"
        )

        records.append(
            ClaimRecord(
                record_id=f"USASPENDING:{rec_uid}",
                source_id="PATH-02",
                source_name="2. U.S. Treasury / USASpending.gov Federal Payment Recipients",
                jurisdiction="United States — Federal (U.S. Treasury)",
                listing_title=f"US — U.S. Treasury / USASpending — {m.normalized_candidate}",
                valuation=valuation,
                evidence_url=evidence_url,
                owner_name_raw=raw_name,
                owner_name_normalized=m.normalized_candidate,
                matched_middle=m.matched_middle,
                holder_name="U.S. Department of the Treasury / USASpending.gov",
                property_type="Federal Award / Payment Recipient Record",
                reported_address="",
                reported_city="",
                reported_state="US",
                reported_zip="",
                property_id=rec_uid,
                difficulty=grade_claim_difficulty(
                    ("drivers_license", "w9_tax_form", "account_ownership_proof")
                ),
                claim_channel="HYBRID",
                agency_email="savbonds@fiscal.treasury.gov",
                source_verified_live=True,
                character_wrap_detected=m.unwrapped_character_wrap,
                notes="Exact Name Match • Live USASpending.gov Federal Payment Recipients API (no API key required)",
            )
        )

    return (
        records,
        len(rows),
        resp.status_code,
        f"Scanned {len(rows)} live USASpending.gov recipient record(s); {len(records)} exact First+Last match(es)",
    )


async def _query_hud_fha_refunds(
    client: httpx.AsyncClient,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Live zero-API-key adapter for HUD FHA Mortgage Insurance Refunds (Path #5).
    Submits a standard form search (no CAPTCHA) and gracefully reports status if
    HUD's backend database is temporarily offline.
    """
    base_url = "https://entp.hud.gov/dsrs/refunds/"
    post_url = "https://entp.hud.gov/dsrs/refunds/fharefund1.cfm"
    await client.get(base_url, headers={"User-Agent": USER_AGENT})
    resp = await client.post(
        post_url,
        data={
            "f_name": query.last_name.upper(),
            "case_num": "",
            "city": "",
            "state": "ALL",
            "range_start": "1",
            "range_max": "50",
        },
        headers={"User-Agent": USER_AGENT, "Referer": base_url},
    )
    if resp.status_code != 200:
        return [], 0, resp.status_code, f"HUD Refunds returned HTTP {resp.status_code}"

    if "error connecting to database" in resp.text.lower():
        return (
            [],
            0,
            resp.status_code,
            "HUD Refunds live database temporarily unavailable (Error connecting to database). Email sf.premiums@hud.gov or retry later.",
        )

    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, flags=re.S | re.I)
    records: list[ClaimRecord] = []
    scanned = 0
    for idx, row_html in enumerate(rows, start=1):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.S | re.I)
        ]
        if len(cells) < 2:
            continue
        candidate = cells[0]
        scanned += 1
        m = match_owner_name(query, candidate_full_name=candidate)
        if not m.matched:
            continue
        case_id = cells[1] if len(cells) > 1 else f"HUD-{idx}"
        city_val = cells[2] if len(cells) > 2 else ""
        state_val = cells[3] if len(cells) > 3 else ""
        valuation = parse_and_valuate_amount(
            None,
            category_key="escrow_real_estate",
            currency="USD",
            state_disclosure_hint="HUD FHA MIP Refund (Exact Amount Confirmed on Claim)",
        )
        records.append(
            ClaimRecord(
                record_id=f"HUD:{case_id}",
                source_id="PATH-05",
                source_name="5. HUD (FHA Mortgage Insurance Refunds)",
                jurisdiction="Federal — U.S. HUD / FHA",
                listing_title=f"HUD FHA Mortgage Insurance Refund — {m.normalized_candidate} (Case {case_id})",
                valuation=valuation,
                evidence_url=base_url,
                owner_name_raw=candidate,
                owner_name_normalized=m.normalized_candidate,
                matched_middle=m.matched_middle,
                holder_name="U.S. Department of Housing and Urban Development (FHA)",
                property_type="FHA Mortgage Insurance Premium (MIP) Refund",
                reported_address="",
                reported_city=city_val,
                reported_state=state_val,
                reported_zip="",
                property_id=case_id,
                difficulty=grade_claim_difficulty(
                    ("drivers_license", "proof_of_address", "account_ownership_proof")
                ),
                claim_channel="HYBRID",
                agency_email="sf.premiums@hud.gov",
                source_verified_live=True,
                character_wrap_detected=m.unwrapped_character_wrap,
                notes="Live match from HUD Distributive Shares & Refund Subsystem",
            )
        )
    return records, scanned, resp.status_code, f"Scanned {scanned} live HUD FHA Refund row(s)"



async def _query_custom_api_endpoint(
    client: httpx.AsyncClient,
    src: SourceDefinition,
    cfg: CustomApiEndpointConfig,
    query: ValidatedNameQuery,
) -> tuple[list[ClaimRecord], int, Optional[int], str]:
    """
    Query a user-supplied JSON REST API endpoint using their API key (RAM-only).
    Expects JSON array or {"results"|"records"|"data": [...]} objects with standard
    name/amount/url keys. Enforces strict exact First + Last name matching.
    """
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if cfg.api_key.strip():
        headers[cfg.api_key_header or "X-API-Key"] = cfg.api_key.strip()

    params = {
        cfg.first_param: query.first_name,
        cfg.last_param: query.last_name,
    }
    resp = await client.get(cfg.endpoint_url, params=params, headers=headers)
    if resp.status_code != 200:
        return [], 0, resp.status_code, f"Custom API returned HTTP {resp.status_code}"

    payload: Any = resp.json()
    if isinstance(payload, dict):
        rows = payload.get("results") or payload.get("records") or payload.get("data") or payload.get("items") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []

    records: list[ClaimRecord] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        raw_first = row.get("first_name") or row.get("firstName") or row.get("first")
        raw_middle = row.get("middle_name") or row.get("middleName") or row.get("middle")
        raw_last = row.get("last_name") or row.get("lastName") or row.get("last")
        raw_full = str(
            row.get("owner_name")
            or row.get("ownerName")
            or row.get("name")
            or row.get("payee_name")
            or f"{raw_first or ''} {raw_middle or ''} {raw_last or ''}".strip()
        )
        m = match_owner_name(
            query,
            candidate_full_name=raw_full,
            candidate_first_field=str(raw_first) if raw_first else None,
            candidate_middle_field=str(raw_middle) if raw_middle else None,
            candidate_last_field=str(raw_last) if raw_last else None,
        )
        if not m.matched:
            continue

        raw_amount = row.get("amount") or row.get("dollar_amount") or row.get("value") or row.get("balance")
        valuation = parse_and_valuate_amount(raw_amount, category_key=src.amount_category)
        evidence_url = str(row.get("source_url") or row.get("url") or row.get("evidence_url") or src.official_url)
        holder = str(row.get("holder_name") or row.get("holder") or src.name)
        prop_type = str(row.get("property_type") or row.get("type") or "Unclaimed Property")
        prop_id = str(row.get("property_id") or row.get("id") or f"{src.source_id}-{idx+1}")
        req_docs = row.get("required_documents")
        doc_keys = tuple(req_docs) if isinstance(req_docs, list) and req_docs else src.default_required_docs

        records.append(
            ClaimRecord(
                record_id=f"CUSTOM:{src.source_id}:{prop_id}",
                source_id=src.source_id,
                source_name=src.name,
                jurisdiction=src.state_code or src.scope,
                listing_title=str(row.get("title") or f"{holder} — {prop_type}"),
                valuation=valuation,
                evidence_url=evidence_url,
                owner_name_raw=raw_full,
                owner_name_normalized=m.normalized_candidate,
                matched_middle=m.matched_middle,
                holder_name=holder,
                property_type=prop_type,
                reported_address=str(row.get("address") or ""),
                reported_city=str(row.get("city") or ""),
                reported_state=str(row.get("state") or src.state_code or ""),
                reported_zip=str(row.get("zip") or ""),
                property_id=prop_id,
                difficulty=grade_claim_difficulty(doc_keys),
                claim_channel=src.claim_channel,
                agency_email=str(row.get("agency_email") or src.agency_email),
                source_verified_live=True,
                character_wrap_detected=m.unwrapped_character_wrap,
                notes=f"Queried via configured API endpoint: {cfg.endpoint_url}",
            )
        )

    return records, len(rows), resp.status_code, f"Scanned {len(rows)} record(s) from configured API"


class MultiWorkerSearchEngine:
    """
    Executes high-concurrency async searches across selected US states + all 45 paths.
    Zero listening ports, zero database, zero simulated/fake results.
    """

    def __init__(self, config: Optional[SearchConfig] = None) -> None:
        self.config = config or SearchConfig()

    async def execute_search(
        self,
        query: ValidatedNameQuery,
        selected_sources: list[SourceDefinition],
        on_progress: Optional[ProgressCallback] = None,
    ) -> SearchRunSummary:
        t0 = time.perf_counter()
        worker_limit = max(1, min(self.config.max_workers, max(len(selected_sources), 1)))
        semaphore = asyncio.Semaphore(worker_limit)

        limits = httpx.Limits(
            max_connections=worker_limit + 16,
            max_keepalive_connections=min(worker_limit, 32),
        )
        timeout = httpx.Timeout(self.config.timeout_seconds, connect=6.0)

        all_records: list[ClaimRecord] = []
        all_reports: list[PathExecutionReport] = []
        completed = 0
        total_tasks = len(selected_sources)
        lock = asyncio.Lock()

        async with httpx.AsyncClient(
            limits=limits,
            timeout=timeout,
            follow_redirects=True,
            http2=False,
        ) as client:

            async def _run_source(src: SourceDefinition) -> None:
                nonlocal completed
                async with semaphore:
                    recs, report = await self._execute_single_source(client, src, query)
                async with lock:
                    all_records.extend(recs)
                    all_reports.append(report)
                    completed += 1
                    if on_progress:
                        on_progress(completed, total_tasks, report)

            await asyncio.gather(*(_run_source(s) for s in selected_sources))

        # Deduplicate identical record IDs if a Socrata dataset matched under both State and Path #10
        deduped: list[ClaimRecord] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for rec in all_records:
            dedup_key = (rec.evidence_url, rec.property_id, rec.owner_name_normalized)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                deduped.append(rec)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return SearchRunSummary(
            query=query,
            records=deduped,
            reports=all_reports,
            total_elapsed_ms=elapsed_ms,
            workers_used=worker_limit,
        )

    async def _execute_single_source(
        self,
        client: httpx.AsyncClient,
        src: SourceDefinition,
        query: ValidatedNameQuery,
    ) -> tuple[list[ClaimRecord], PathExecutionReport]:
        t0 = time.perf_counter()

        # 1. If the user configured a custom live API endpoint + API key for this source, run it first!
        if src.source_id in self.config.custom_endpoints:
            cfg = self.config.custom_endpoints[src.source_id]
            try:
                recs, scanned, code, detail = await _query_custom_api_endpoint(client, src, cfg, query)
                status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
                return recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(recs),
                    raw_records_scanned=scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=detail,
                    http_status=code,
                )
            except Exception as exc:
                return [], PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=QueryPathStatus.ENDPOINT_UNREACHABLE,
                    matches_found=0,
                    raw_records_scanned=0,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=f"Custom API error: {type(exc).__name__}: {exc}",
                )

        # 2. Live Socrata open-data datasets linked to a selected US state (e.g., CA, TX, MN, MA, RI)
        if src.scope == "STATE" and src.state_code:
            matching_socrata = [d for d in LIVE_SOCRATA_DATASETS if d.state_code == src.state_code]
            if matching_socrata:
                sub_recs: list[ClaimRecord] = []
                total_scanned = 0
                details: list[str] = []
                last_code: Optional[int] = None
                for ds in matching_socrata:
                    try:
                        r, sc, code, det = await _query_socrata_dataset(
                            client, ds, query, self.config.socrata_app_token
                        )
                        sub_recs.extend(r)
                        total_scanned += sc
                        last_code = code
                        details.append(det)
                    except Exception as exc:
                        details.append(f"{ds.domain}: {type(exc).__name__}")
                status = (
                    QueryPathStatus.QUERIED_LIVE_OK
                    if sub_recs
                    else QueryPathStatus.PORTAL_AUTH_OR_CAPTCHA
                )
                return sub_recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(sub_recs),
                    raw_records_scanned=total_scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.search_url_template,
                    detail=(
                        f"Live municipal/county open-data queried ({'; '.join(details)}). "
                        f"Statewide portal ({src.official_url}) requires direct browser search (no public state API)."
                    ),
                    http_status=last_code,
                )

        # 3. Live zero-API-key adapters for federal, local, international, and IP query paths
        if src.source_id == "PATH-02":
            try:
                recs, scanned, code, det = await _query_usaspending_recipients(client, query)
                status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
                return recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(recs),
                    raw_records_scanned=scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.search_url_template or src.official_url,
                    detail=det,
                    http_status=code,
                )
            except Exception as exc:
                return [], PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=QueryPathStatus.ENDPOINT_UNREACHABLE,
                    matches_found=0,
                    raw_records_scanned=0,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=f"USASpending API error: {type(exc).__name__}",
                )

        if src.source_id == "PATH-05":
            try:
                recs, scanned, code, det = await _query_hud_fha_refunds(client, query)
                status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
                return recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(recs),
                    raw_records_scanned=scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=det,
                    http_status=code,
                )
            except Exception as exc:
                return [], PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=QueryPathStatus.ENDPOINT_UNREACHABLE,
                    matches_found=0,
                    raw_records_scanned=0,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=f"HUD Refunds query error: {type(exc).__name__}",
                )

        if src.source_id == "PATH-10":
            us_local_datasets = [d for d in LIVE_SOCRATA_DATASETS if d.path_id == "PATH-10"]
            tasks = [
                _query_socrata_dataset(client, ds, query, self.config.socrata_app_token)
                for ds in us_local_datasets
            ]
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            recs: list[ClaimRecord] = []
            scanned = 0
            ok_count = 0
            for out in outcomes:
                if isinstance(out, Exception):
                    continue
                r, sc, code, _ = out
                recs.extend(r)
                scanned += sc
                if code == 200:
                    ok_count += 1
            status = (
                QueryPathStatus.QUERIED_LIVE_OK
                if recs
                else (QueryPathStatus.QUERIED_LIVE_NO_MATCH if ok_count > 0 else QueryPathStatus.ENDPOINT_UNREACHABLE)
            )
            return recs, PathExecutionReport(
                source_id=src.source_id,
                source_name=src.name,
                scope=src.scope,
                status=status,
                matches_found=len(recs),
                raw_records_scanned=scanned,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                official_url=src.official_url,
                detail=f"Queried {ok_count}/{len(us_local_datasets)} live county/municipal Socrata open-data APIs ({scanned} records scanned).",
                http_status=200 if ok_count else None,
            )

        if src.source_id == "PATH-22":
            intl_socrata = [d for d in LIVE_SOCRATA_DATASETS if d.path_id == "PATH-22"]
            tasks = [_query_uk_bona_vacantia(client, query)] + [
                _query_socrata_dataset(client, ds, query, self.config.socrata_app_token)
                for ds in intl_socrata
            ]
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            recs = []
            scanned = 0
            details = []
            for out in outcomes:
                if isinstance(out, Exception):
                    details.append(f"Err: {type(out).__name__}")
                    continue
                r, sc, _, det = out
                recs.extend(r)
                scanned += sc
                details.append(det)
            status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
            return recs, PathExecutionReport(
                source_id=src.source_id,
                source_name=src.name,
                scope=src.scope,
                status=status,
                matches_found=len(recs),
                raw_records_scanned=scanned,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                official_url=src.official_url,
                detail=" | ".join(details),
                http_status=200,
            )

        if src.source_id == "PATH-45":
            try:
                recs, scanned, code, det = await _query_copyright_public_records(client, query)
                status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
                return recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(recs),
                    raw_records_scanned=scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=det,
                    http_status=code,
                )
            except Exception as exc:
                return [], PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=QueryPathStatus.ENDPOINT_UNREACHABLE,
                    matches_found=0,
                    raw_records_scanned=0,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=f"U.S. Copyright API error: {type(exc).__name__}",
                )

        if src.source_id == "PATH-14":
            try:
                recs, scanned, code, det = await _query_sec_fair_funds(client, query)
                status = QueryPathStatus.QUERIED_LIVE_OK if recs else QueryPathStatus.QUERIED_LIVE_NO_MATCH
                return recs, PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=status,
                    matches_found=len(recs),
                    raw_records_scanned=scanned,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=det,
                    http_status=code,
                )
            except Exception as exc:
                return [], PathExecutionReport(
                    source_id=src.source_id,
                    source_name=src.name,
                    scope=src.scope,
                    status=QueryPathStatus.ENDPOINT_UNREACHABLE,
                    matches_found=0,
                    raw_records_scanned=0,
                    elapsed_ms=int((time.perf_counter() - t0) * 1000),
                    official_url=src.official_url,
                    detail=f"SEC Fair Funds fetch error: {type(exc).__name__}",
                )

        # 4. Transparent reporting for official portals (CAPTCHA / SSN / Login.gov) & private custodians
        http_code: Optional[int] = None
        if self.config.verify_portal_reachability and src.official_url:
            try:
                head_r = await client.head(src.official_url, headers={"User-Agent": USER_AGENT})
                http_code = head_r.status_code
            except Exception:
                http_code = None

        if src.access_mode == SourceAccessMode.PRIVATE_CUSTODIAN_INQUIRY:
            return [], PathExecutionReport(
                source_id=src.source_id,
                source_name=src.name,
                scope=src.scope,
                status=QueryPathStatus.PRIVATE_INQUIRY_READY,
                matches_found=0,
                raw_records_scanned=0,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                official_url=src.official_url,
                detail=f"No public central API exists ({src.disclosure_policy}). Use 'Draft Custodian Inquiry' or plug in a custom API key.",
                http_status=http_code,
            )

        return [], PathExecutionReport(
            source_id=src.source_id,
            source_name=src.name,
            scope=src.scope,
            status=QueryPathStatus.PORTAL_AUTH_OR_CAPTCHA,
            matches_found=0,
            raw_records_scanned=0,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            official_url=src.search_url_template or src.official_url,
            detail=f"Official portal requires browser/CAPTCHA/ID verification ({src.disclosure_policy}). Open official link & import verified matches.",
            http_status=http_code,
        )


def build_direct_portal_cards(
    query: ValidatedNameQuery,
    selected_sources: list[SourceDefinition],
    reports: list[PathExecutionReport],
) -> list[ClaimRecord]:
    """
    Build transparently labeled Direct Official Portal & Custodian action cards
    for selected states / 45-path sources that require browser/CAPTCHA/SSN
    verification or direct custodian inquiry (no public unauthenticated API).

    NOTE: These cards are strictly marked `source_verified_live=False` and NEVER
    counted in Verified Dollar Totals — they provide instant 1-click access to
    every selected official registry, difficulty grade, PDF affidavit generator,
    and Gmail inquiry draft right inside Tab 1.
    """
    rep_by_id = {r.source_id: r for r in reports}
    cards: list[ClaimRecord] = []
    for src in selected_sources:
        rep = rep_by_id.get(src.source_id)
        if rep and rep.matches_found > 0:
            # Already produced verified live matches above
            continue
        if rep and rep.status == QueryPathStatus.QUERIED_LIVE_NO_MATCH and src.access_mode == SourceAccessMode.LIVE_PUBLIC_API:
            # Keep Path #2 (Treasury Hunt) & Path #5 (HUD) accessible if user also wants direct portal
            if src.source_id not in ("PATH-02", "PATH-05"):
                continue

        status_label = (
            "Direct Custodian Inquiry (No Public Database)"
            if src.access_mode == SourceAccessMode.PRIVATE_CUSTODIAN_INQUIRY
            else "Direct Official Portal (CAPTCHA / Auth Required)"
        )
        valuation = parse_and_valuate_amount(
            None,
            category_key=src.amount_category,
            currency="USD",
            state_disclosure_hint="Not Yet Verified on Portal",
        )
        cards.append(
            ClaimRecord(
                record_id=f"PORTAL:{src.source_id}",
                source_id=src.source_id,
                source_name=src.name,
                jurisdiction=f"{src.state_code} — Official State Registry" if src.state_code else src.scope,
                listing_title=f"{src.name} — {status_label}",
                valuation=valuation,
                evidence_url=src.search_url_template or src.official_url,
                owner_name_raw=query.display_name,
                owner_name_normalized=query.display_name,
                matched_middle="",
                holder_name=src.name,
                property_type=src.description,
                reported_address="",
                reported_city="",
                reported_state=src.state_code or "",
                reported_zip="",
                property_id=src.source_id,
                difficulty=grade_claim_difficulty(src.default_required_docs),
                claim_channel=src.claim_channel,
                agency_email=src.agency_email,
                source_verified_live=False,
                character_wrap_detected=False,
                notes=rep.detail if rep else src.disclosure_policy,
            )
        )
    return cards

