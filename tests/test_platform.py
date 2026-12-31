"""
Comprehensive Automated Verification Suite for the Unclaimed Property Platform.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from unclaimed_platform.difficulty import grade_claim_difficulty
from unclaimed_platform.forms import generate_claim_affidavit_pdf_bytes
from unclaimed_platform.gmail_sync import (
    GmailClaimSyncService,
    IncomingAgencyResponse,
    build_pkce_auth_url,
    classify_agency_response,
)
from unclaimed_platform.importer import import_records_from_csv_text, import_verified_record
from unclaimed_platform.matching import match_owner_name, validate_name_input
from unclaimed_platform.models import ClaimRecord, SortOrder, sort_claim_records
from unclaimed_platform.money import format_usd, parse_and_valuate_amount
from unclaimed_platform.registry import NON_STATE_45_PATHS, US_STATE_SOURCES
from unclaimed_platform.vault import ClaimantProfile, EphemeralDocumentVault, EphemeralSessionStore, PreviousAddress


# ---------------------------------------------------------------------------
# 1. Registry Completeness (All 50 States + DC + PR + All 45 Query Paths)
# ---------------------------------------------------------------------------
def test_registry_has_all_50_states_and_all_45_paths() -> None:
    state_codes = {s.state_code for s in US_STATE_SOURCES}
    assert len(US_STATE_SOURCES) == 52  # 50 states + DC + PR
    for code in ("AL", "AK", "CA", "NY", "TX", "FL", "WY", "DC", "PR"):
        assert code in state_codes

    assert len(NON_STATE_45_PATHS) == 45
    numbers = [p.category_number for p in NON_STATE_45_PATHS]
    assert numbers == list(range(1, 46))
    assert "IRS" in NON_STATE_45_PATHS[0].name
    assert "Digital & Intellectual Property" in NON_STATE_45_PATHS[44].name


# ---------------------------------------------------------------------------
# 2. Strict Name Validation & Exact Match + Character Wrap + Middle Name
# ---------------------------------------------------------------------------
def test_strict_name_input_validation() -> None:
    q = validate_name_input("John", "Smith")
    assert q.first_name == "John"
    assert q.last_name == "Smith"

    # Character wrap inside input field unwraps cleanly
    q_wrapped = validate_name_input("Jo\nhn", "Sm-\nith")
    assert q_wrapped.first_name == "John"
    assert q_wrapped.last_name == "Smith"

    # Must reject missing names, middle names in input, or invalid characters
    with pytest.raises(ValueError):
        validate_name_input("", "Smith")
    with pytest.raises(ValueError):
        validate_name_input("John Michael", "Smith")
    with pytest.raises(ValueError):
        validate_name_input("John", "Smith Jr")
    with pytest.raises(ValueError):
        validate_name_input("John123", "Smith")


def test_exact_name_matching_middle_names_and_character_wraps() -> None:
    q = validate_name_input("John", "Smith")

    # Exact 2-name matches
    assert match_owner_name(q, "John Smith").matched is True
    assert match_owner_name(q, "SMITH, JOHN").matched is True
    assert match_owner_name(q, "  john   smith  ").matched is True

    # Allowed middle initial / middle name (max 3 tokens)
    m_init = match_owner_name(q, "John A. Smith")
    assert m_init.matched is True
    assert m_init.matched_middle == "A"

    m_mid = match_owner_name(q, "SMITH, JOHN ALEXANDER")
    assert m_mid.matched is True
    assert m_mid.matched_middle == "ALEXANDER"

    # Character wraps on first name and last name
    m_wrap1 = match_owner_name(q, "Jo\nhn Sm\nith")
    assert m_wrap1.matched is True
    assert m_wrap1.unwrapped_character_wrap is True

    m_wrap2 = match_owner_name(q, "Jo-\nhn A. Sm-\nith")
    assert m_wrap2.matched is True
    assert m_wrap2.matched_middle == "A"

    m_wrap3 = match_owner_name(q, "Jo\u00adhn Smith")
    assert m_wrap3.matched is True

    m_wrap4 = match_owner_name(q, "John\nSmith")
    assert m_wrap4.matched is True

    # Strict rejections: partial matches, wrong first/last, 4+ tokens
    assert match_owner_name(q, "Jon Smith").matched is False
    assert match_owner_name(q, "Johnny Smith").matched is False
    assert match_owner_name(q, "John Smithson").matched is False
    assert match_owner_name(q, "John A B Smith").matched is False
    assert match_owner_name(q, "Smith John").matched is False


# ---------------------------------------------------------------------------
# 3. Exact Decimal Currency Precision & Transparent Undisclosed Estimation
# ---------------------------------------------------------------------------
def test_exact_decimal_precision_and_zero_filtering() -> None:
    tiny = parse_and_valuate_amount("$0.01")
    assert tiny.exact_amount == Decimal("0.01")
    assert tiny.is_estimated is False
    assert tiny.format_display_line() == "$0.01"

    big = parse_and_valuate_amount("$12,345.67")
    assert big.exact_amount == Decimal("12345.67")
    assert big.format_display_line() == "$12,345.67"

    # Verify exact decimal sum (no 0.1 + 0.2 float bug)
    v1 = parse_and_valuate_amount("0.10")
    v2 = parse_and_valuate_amount("0.20")
    assert (v1.exact_amount + v2.exact_amount) == Decimal("0.30")
    assert format_usd(v1.exact_amount + v2.exact_amount) == "$0.30"


def test_undisclosed_and_bracketed_amount_estimation() -> None:
    over_100 = parse_and_valuate_amount("Over $100", category_key="general_unclaimed")
    assert over_100.exact_amount is None
    assert over_100.is_estimated is True
    assert over_100.estimated_amount is not None
    assert over_100.estimated_amount > Decimal("100.00")

    under_50 = parse_and_valuate_amount("Under $50", category_key="general_unclaimed")
    assert under_50.is_estimated is True
    assert Decimal("0.01") <= under_50.estimated_amount < Decimal("50.00")

    rng = parse_and_valuate_amount("$100 - $500", category_key="payroll_wages")
    assert rng.is_estimated is True
    assert Decimal("100.00") <= rng.estimated_amount <= Decimal("500.00")

    blank = parse_and_valuate_amount("", category_key="pension_retirement")
    assert blank.is_estimated is True
    assert blank.estimated_amount == Decimal("3400.00")
    assert "PBGC" in blank.estimation_basis


# ---------------------------------------------------------------------------
# 4. Difficulty Grading & Ascending/Descending Sorting
# ---------------------------------------------------------------------------
def test_difficulty_grading_and_sorting() -> None:
    easiest = grade_claim_difficulty(["drivers_license"])
    easy = grade_claim_difficulty(["drivers_license", "ssn_card"])
    moderate = grade_claim_difficulty(["drivers_license", "ssn_card", "proof_of_address"])
    hard = grade_claim_difficulty(["drivers_license", "ssn_card", "proof_of_address", "notarized_affidavit"])
    hardest = grade_claim_difficulty(
        ["drivers_license", "ssn_card", "proof_of_address", "notarized_affidavit", "death_certificate", "probate_authority"]
    )

    assert easiest.tier == 1
    assert easiest.score < easy.score < moderate.score < hard.score < hardest.score
    assert hardest.tier == 5

    q = validate_name_input("Jane", "Doe")
    r_small_easy, _ = import_verified_record(
        q, "STATE-CA", "Jane Doe", "Small Easy Refund", "$0.50", "https://claimit.ca.gov/r/1",
        required_doc_keys=["drivers_license"],
    )
    r_large_hard, _ = import_verified_record(
        q, "STATE-NY", "Jane M. Doe", "Large Hard Estate", "$4,500.25", "https://ouf.osc.ny.gov/r/2",
        required_doc_keys=["drivers_license", "ssn_card", "proof_of_address", "notarized_affidavit", "probate_authority"],
    )
    r_mid_mod, _ = import_verified_record(
        q, "STATE-TX", "DOE, JANE", "Medium Utility Deposit", "$125.00", "https://claimittexas.gov/r/3",
        required_doc_keys=["drivers_license", "proof_of_address"],
    )
    assert r_small_easy and r_large_hard and r_mid_mod
    items = [r_small_easy, r_large_hard, r_mid_mod]

    # Amount Descending & Ascending
    assert [c.property_id for c in sort_claim_records(items, SortOrder.AMOUNT_DESC)] == [
        r_large_hard.property_id, r_mid_mod.property_id, r_small_easy.property_id
    ]
    assert [c.property_id for c in sort_claim_records(items, SortOrder.AMOUNT_ASC)] == [
        r_small_easy.property_id, r_mid_mod.property_id, r_large_hard.property_id
    ]

    # Difficulty Descending (Hardest -> Easiest) & Ascending (Easiest -> Hardest)
    assert [c.property_id for c in sort_claim_records(items, SortOrder.DIFFICULTY_DESC)] == [
        r_large_hard.property_id, r_mid_mod.property_id, r_small_easy.property_id
    ]
    assert [c.property_id for c in sort_claim_records(items, SortOrder.DIFFICULTY_ASC)] == [
        r_small_easy.property_id, r_mid_mod.property_id, r_large_hard.property_id
    ]


# ---------------------------------------------------------------------------
# 5. RAM-Only Setup Wizard, Previous Address Auto-Match, PDF Form & Wipe
# ---------------------------------------------------------------------------
def test_wizard_address_matching_pdf_and_secure_wipe() -> None:
    session = EphemeralSessionStore()
    session.profile = ClaimantProfile(
        first_name="Jane",
        middle_name="M",
        last_name="Doe",
        date_of_birth="1985-04-12",
        ssn_raw="123-45-6789",
        drivers_license_number="D9998887",
        drivers_license_state="CA",
        phone="555-0100",
        email="jane.doe@example.com",
        current_street="100 Main St",
        current_city="Seattle",
        current_state="WA",
        current_zip="98101",
        previous_addresses=[
            PreviousAddress("742 Evergreen Ter", "Austin", "TX", "78701", "2015-2019"),
            PreviousAddress("500 Market St", "San Francisco", "CA", "94105", "2019-2023"),
        ],
    )
    session.vault.upload_bytes("drivers_license", "dl.png", b"FAKE_DL_IMAGE_BYTES", "image/png")
    session.vault.upload_bytes("ssn_card", "ssn.pdf", b"FAKE_SSN_BYTES", "application/pdf")

    q = validate_name_input("Jane", "Doe")
    ca_claim, _ = import_verified_record(
        q, "STATE-CA", "Jane M. Doe", "CA Escrow Surplus", "$812.40", "https://claimit.ca.gov/123",
        reported_address="500 Market St", reported_city="San Francisco", reported_state="CA", reported_zip="94105",
        required_doc_keys=["drivers_license", "ssn_card", "notarized_affidavit"],
    )
    tx_claim, _ = import_verified_record(
        q, "STATE-TX", "Jane Doe", "TX Utility Refund", "$45.10", "https://claimittexas.gov/456",
        reported_address="742 Evergreen", reported_city="Austin", reported_state="TX", reported_zip="78701",
        required_doc_keys=["drivers_license"],
    )
    assert ca_claim and tx_claim

    matched_ca, _ = session.profile.match_previous_address_for_claim(ca_claim)
    matched_tx, _ = session.profile.match_previous_address_for_claim(tx_claim)
    assert matched_ca and matched_ca.state == "CA"
    assert matched_tx and matched_tx.state == "TX"

    # Generate PDF strictly in RAM
    pdf_bytes, pdf_name = generate_claim_affidavit_pdf_bytes(ca_claim, session.profile, session.vault)
    assert pdf_bytes.startswith(b"%PDF-1.")
    assert pdf_name.endswith(".pdf")
    assert len(pdf_bytes) > 1500

    # Secure RAM wipe zeroes all document bytes and clears PII
    dl_buf_ref = session.vault.get("drivers_license").content
    stats = session.wipe_all()
    assert stats["documents_wiped"] == 2
    assert len(dl_buf_ref) == 0
    assert session.profile.ssn_raw == ""
    assert session.profile.previous_addresses == []


# ---------------------------------------------------------------------------
# 6. Gmail Human-in-the-Loop Gate, Automated Prepared Reply, & Zero-Port PKCE
# ---------------------------------------------------------------------------
def test_gmail_human_in_the_loop_and_prepared_reply() -> None:
    auth_url, verifier = build_pkce_auth_url("test-client-id.apps.googleusercontent.com")
    assert "urn%3Aietf%3Awg%3Aoauth%3A2.0%3Aoob" in auth_url
    assert "localhost" not in auth_url
    assert len(verifier) >= 43

    gmail = GmailClaimSyncService()
    profile = ClaimantProfile(
        first_name="Jane", last_name="Doe", email="jane@example.com",
        current_street="100 Main St", current_city="Seattle", current_state="WA", current_zip="98101",
        previous_addresses=[PreviousAddress("500 Market St", "San Francisco", "CA", "94105")],
    )
    vault = EphemeralDocumentVault()
    vault.upload_bytes("drivers_license", "dl.jpg", b"DL_BYTES", "image/jpeg")

    q = validate_name_input("Jane", "Doe")
    claim, _ = import_verified_record(
        q, "STATE-CA", "Jane Doe", "Bank Balance", "$320.00", "https://claimit.ca.gov/999",
        property_id="CA-999", agency_email="claims@sco.ca.gov", required_doc_keys=["drivers_license"],
    )
    assert claim

    approval, alarm = gmail.prepare_claim_submission_draft(
        claim=claim, profile=profile, vault=vault, sync_to_gmail_drafts=False, create_calendar_alarm=False
    )
    assert approval.status == "PENDING_HUMAN_APPROVAL"
    assert len(approval.attachment_names) == 2  # PDF affidavit + drivers_license
    assert alarm.status == "ARMED"

    # MUST block sending when human_confirmed=False
    with pytest.raises(PermissionError):
        gmail.send_approved_email(approval.approval_id, human_confirmed=False)

    # Response classification & prepared automated reply (also locked behind approval)
    cls = classify_agency_response("Re: CA-999", "Please provide proof of previous address / utility bill.")
    assert cls == "ADDRESS_VERIFICATION_REQUIRED"

    inc = IncomingAgencyResponse(
        gmail_message_id="msg-1",
        gmail_thread_id="thr-1",
        sender="claims@sco.ca.gov",
        subject="Re: Claim CA-999",
        snippet="Please provide proof of previous address.",
        received_at="2026-12-30",
        classification=cls,
        matched_property_id="CA-999",
    )
    reply_apr = gmail.prepare_automated_reply_draft(
        incoming=inc, claim=claim, profile=profile, vault=vault, sync_to_gmail_drafts=False
    )
    assert reply_apr.email_kind == "PREPARED_AUTO_REPLY"
    assert reply_apr.status == "PENDING_HUMAN_APPROVAL"
    assert "500 Market St" in reply_apr.body_text
    with pytest.raises(PermissionError):
        gmail.send_approved_email(reply_apr.approval_id, human_confirmed=False)


# ---------------------------------------------------------------------------
# 7. CSV Importer Strict Name Filter & Zero Dollar Filtering
# ---------------------------------------------------------------------------
def test_csv_importer_enforces_exact_name_and_keeps_tiny_amounts() -> None:
    q = validate_name_input("John", "Smith")
    csv_data = (
        "owner_name,amount,evidence_url,holder_name,property_id\n"
        "John Smith,$0.01,https://claimit.ca.gov/1,Bank A,P1\n"
        "John Q. Smith,$500.00,https://claimit.ca.gov/2,Bank B,P2\n"
        "Johnny Smith,$9999.00,https://claimit.ca.gov/3,Bank C,P3\n"
        "John A B Smith,$250.00,https://claimit.ca.gov/4,Bank D,P4\n"
    )
    accepted, rejected, _ = import_records_from_csv_text(q, csv_data, default_source_id="STATE-CA")
    assert len(accepted) == 2
    assert rejected == 2
    amounts = sorted(r.valuation.exact_amount for r in accepted)
    assert amounts == [Decimal("0.01"), Decimal("500.00")]


# ---------------------------------------------------------------------------
# 8. Named Local Profile Save/Load/Delete, Per-Claim Progress Bars & 24h Sync
# ---------------------------------------------------------------------------
def test_named_local_profile_persistence_progress_bars_and_daily_check(tmp_path) -> None:
    from datetime import datetime, timedelta, timezone
    from unclaimed_platform.gmail_sync import is_daily_check_due
    from unclaimed_platform.models import ClaimProgressStage
    from unclaimed_platform.profiles import LocalProfileManager

    # Verify 24h daily check schedule logic
    assert is_daily_check_due("") is True
    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert is_daily_check_due(recent, interval_hours=24) is False
    overdue = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    assert is_daily_check_due(overdue, interval_hours=24) is True

    # Build a full session with a claim requiring proof_of_address
    session = EphemeralSessionStore()
    gmail = GmailClaimSyncService()
    session.profile = ClaimantProfile(
        first_name="Chad",
        last_name="Bruce",
        email="chad@example.com",
        phone="555-0199",
        current_street="100 Pine St",
        current_city="Austin",
        current_state="TX",
        current_zip="78701",
        previous_addresses=[
            PreviousAddress("422 Oak Ave", "Dallas", "TX", "75201", "2018-2022"),
        ],
    )
    session.vault.upload_bytes("drivers_license", "dl.png", b"DL_TEST", "image/png")
    session.vault.upload_bytes("proof_of_address", "utility.pdf", b"UTIL_TEST", "application/pdf")

    q = validate_name_input("Chad", "Bruce")
    claim, _ = import_verified_record(
        q,
        "STATE-TX",
        "Chad Bruce",
        "TX Utility Capital Credit",
        "$245.50",
        "https://www.claimittexas.gov/claim/TX-77",
        reported_address="422 Oak Ave",
        reported_city="Dallas",
        reported_state="TX",
        reported_zip="75201",
        property_id="TX-77",
        required_doc_keys=["drivers_license", "proof_of_address"],
        agency_email="up.claim.status@cpa.texas.gov",
    )
    assert claim
    assert claim.progress_percent == 15

    # Staging draft advances progress bar to 50% and embeds pre-filled prior address in PDF
    pdf_bytes, _ = generate_claim_affidavit_pdf_bytes(claim, session.profile, session.vault)
    assert pdf_bytes.startswith(b"%PDF-1.")
    approval, alarm = gmail.prepare_claim_submission_draft(
        claim=claim, profile=session.profile, vault=session.vault,
        sync_to_gmail_drafts=False, create_calendar_alarm=False,
    )
    assert claim.progress_stage == ClaimProgressStage.DRAFT_STAGED
    assert claim.progress_percent == 50
    assert "422 Oak Ave" in approval.body_text
    session.claims.append(claim)

    # Save named local profile under "Chad Bruce" (zero SQL / zero Firebase)
    mgr = LocalProfileManager(root_dir=tmp_path)
    saved_file = mgr.save_profile("Chad Bruce", session, gmail, last_daily_check_iso=overdue, daily_check_enabled=True)
    assert saved_file.is_file()
    assert "Chad Bruce" in mgr.list_profiles()

    # Load into brand-new session & verify progress bar, prior address, vault docs, & approvals restored
    session2 = EphemeralSessionStore()
    gmail2 = GmailClaimSyncService()
    meta = mgr.load_profile("Chad Bruce", session2, gmail2)
    assert meta["claims_loaded"] == 1
    assert meta["documents_loaded"] == 2
    assert session2.claims[0].progress_percent == 50
    assert session2.profile.previous_addresses[0].street == "422 Oak Ave"
    assert len(gmail2.pending_approvals) == 1
    assert len(gmail2.alarms) == 1

    # Securely delete saved profile
    assert mgr.delete_profile("Chad Bruce") is True
    assert mgr.list_profiles() == []


# ---------------------------------------------------------------------------
# 9. In-App Verification Queue Deduplication & Leading-Decimal Currency Parse
# ---------------------------------------------------------------------------
def test_verification_queue_deduplication_and_leading_decimal() -> None:
    from unclaimed_platform.portal_queue import NON_MISSINGMONEY_STATES, build_verification_queue
    from unclaimed_platform.registry import ALL_SOURCES

    # Leading-decimal parsing (.50 / $.50)
    half_dollar = parse_and_valuate_amount("$.50")
    assert half_dollar.exact_amount == Decimal("0.50")
    assert half_dollar.format_display_line() == "$0.50"

    # Smart verification queue puts MissingMoney #1 and only direct non-participating states after it
    queue = build_verification_queue(list(ALL_SOURCES), use_missingmoney_shortcut=True)
    assert queue[0].source_id == "MISSINGMONEY-HUB"
    assert "missingmoney.com" in queue[0].url
    state_ids = [item.source_id for item in queue if item.source_id.startswith("STATE-")]
    assert set(state_ids) == {f"STATE-{code}" for code in NON_MISSINGMONEY_STATES}
    # Includes official federal portals like FDIC, US Courts, DOL, VA
    ids = {item.source_id for item in queue}
    assert "PATH-06" in ids  # FDIC
    assert "PATH-07" in ids  # U.S. Bankruptcy Courts
    assert "PATH-04" in ids  # DOL WOW


def test_form_prefill_js_and_state_filtered_capture() -> None:
    from unclaimed_platform.portal_queue import (
        QueuePortalItem,
        build_form_prefill_js,
        parse_captured_visible_rows,
    )

    js = build_form_prefill_js("Chad", "Bruce")
    assert '"Chad"' in js
    assert '"Bruce"' in js
    assert "city" in js.lower()  # Explicitly excluded so City stays blank for broad search
    assert r"all\s*states" in js.lower()

    q = validate_name_input("Chad", "Bruce")
    hub = QueuePortalItem(
        source_id="MISSINGMONEY-HUB",
        title="MissingMoney.com",
        url="https://missingmoney.com/app/claim-search",
        scope_badge="MULTI-STATE",
        hint="",
    )
    sample_visible_rows = [
        {
            "owner name": "BRUCE, CHAD A.",
            "amount": "$0.05",
            "holder": "Acme Bank",
            "state": "TX",
            "property id": "TX-101",
            "_cells": ["BRUCE, CHAD A.", "$0.05", "Acme Bank", "TX", "TX-101"],
        },
        {
            "owner name": "Ch\nad Bruce",
            "amount": "Over $100",
            "holder": "Pacific Utility",
            "state": "FL",
            "property id": "FL-202",
            "_cells": ["Ch\nad Bruce", "Over $100", "Pacific Utility", "FL", "FL-202"],
        },
        {
            "owner name": "CHAD BRUCE CARPET CITY",
            "amount": "$500.00",
            "holder": "Corp",
            "state": "TX",
            "property id": "TX-303",
            "_cells": ["CHAD BRUCE CARPET CITY", "$500.00", "Corp", "TX", "TX-303"],
        },
    ]

    # When user selected ONLY TX in the app, FL is filtered out and TX exact match ($0.05) is kept
    accepted_tx, rej_name, filt_state = parse_captured_visible_rows(
        q, hub, "https://missingmoney.com/app/claim-search", sample_visible_rows, allowed_state_codes={"TX"}
    )
    assert len(accepted_tx) == 1
    assert accepted_tx[0].source_id == "STATE-TX"
    assert accepted_tx[0].valuation.exact_amount == Decimal("0.05")
    assert rej_name == 1
    assert filt_state == 1

    # When user selected ALL states (allowed_state_codes=None), BOTH TX and character-wrapped FL match
    accepted_all, rej_name2, filt_state2 = parse_captured_visible_rows(
        q, hub, "https://missingmoney.com/app/claim-search", sample_visible_rows, allowed_state_codes=None
    )
    assert len(accepted_all) == 2
    assert rej_name2 == 1
    assert filt_state2 == 0


# ---------------------------------------------------------------------------
# 10. Guest Playwright Runner Dynamic State Routing (Zero Accounts / Broad Search)
# ---------------------------------------------------------------------------
def test_guest_playwright_dynamic_state_routing() -> None:
    from unclaimed_platform.playwright_runner import HOLDOUT_STATE_PORTALS, build_guest_target_queue
    from unclaimed_platform.registry import STATE_BY_CODE, US_STATE_SOURCES

    # 1. Choosing ONLY holdout states (TX, CA) queues ONLY TX & CA (no MissingMoney)
    tx_ca = build_guest_target_queue([STATE_BY_CODE["TX"], STATE_BY_CODE["CA"]], include_federal_portals=False)
    assert [t.target_id for t in tx_ca] == ["STATE-CA", "STATE-TX"]

    # 2. Choosing ONLY participating states (FL, OH) queues ONLY 1 MissingMoney pass
    fl_oh = build_guest_target_queue([STATE_BY_CODE["FL"], STATE_BY_CODE["OH"]], include_federal_portals=False)
    assert len(fl_oh) == 1
    assert fl_oh[0].target_id == "MISSINGMONEY-HUB"
    assert set(fl_oh[0].covered_states) == {"FL", "OH"}

    # 3. Choosing ALL states routes 1 MissingMoney pass + exactly the holdout portals
    all_st = build_guest_target_queue(list(US_STATE_SOURCES), include_federal_portals=False)
    assert all_st[0].target_id == "MISSINGMONEY-HUB"
    holdout_ids = {t.target_id for t in all_st[1:]}
    assert holdout_ids == {f"STATE-{c}" for c in HOLDOUT_STATE_PORTALS}

    # 4. Verify 10-second sleep between consecutive CAPTCHA tabs is enabled by default
    from unclaimed_platform.playwright_runner import GuestPlaywrightRunner
    assert GuestPlaywrightRunner().inter_captcha_sleep_sec == 10




