"""
Dynamic Auto-Form & Sworn Claimant Affidavit PDF Generator (In-Memory Only).

Generates per-claim auto-filled claim forms and sworn affidavits using ReportLab
directly into an in-memory bytes buffer (zero temp files or DB writes).
Automatically:
- Matches and injects the claim-specific predetermined previous address.
- Auto-fills and auto-updates all Setup Wizard personal information per claim.
- Includes exact verified dollar amount (or transparently labeled estimate + basis).
- Includes exact source evidence hyperlink and property ID.
- Lists attached supporting documents from the in-memory vault.
- Adds a Notary Acknowledgment block automatically for Tier 4/5 claims.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .models import ClaimRecord
from .vault import ClaimantProfile, EphemeralDocumentVault


def generate_claim_affidavit_pdf_bytes(
    claim: ClaimRecord,
    profile: ClaimantProfile,
    vault: Optional[EphemeralDocumentVault] = None,
    include_full_ssn: bool = False,
) -> tuple[bytes, str]:
    """
    Generate an auto-filled Claim Form & Sworn Claimant Affidavit PDF in RAM.
    Returns (pdf_bytes, suggested_filename).
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=LETTER,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.65 * inch,
        bottomMargin=0.65 * inch,
        title=f"Unclaimed Property Claim Affidavit - {claim.property_id}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ClaimTitle",
        parent=styles["Heading1"],
        fontSize=15,
        textColor=colors.HexColor("#0F172A"),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "ClaimSub",
        parent=styles["Normal"],
        fontSize=9.5,
        textColor=colors.HexColor("#475569"),
        spaceAfter=10,
    )
    section_style = ParagraphStyle(
        "SectionHead",
        parent=styles["Heading2"],
        fontSize=11,
        textColor=colors.HexColor("#1E3A8A"),
        spaceBefore=10,
        spaceAfter=5,
    )
    body_style = ParagraphStyle(
        "ClaimBody",
        parent=styles["Normal"],
        fontSize=9.5,
        leading=13.5,
        textColor=colors.HexColor("#1E293B"),
    )
    small_style = ParagraphStyle(
        "ClaimSmall",
        parent=styles["Normal"],
        fontSize=8.5,
        leading=11.5,
        textColor=colors.HexColor("#334155"),
    )

    matched_prev_addr, match_reason = profile.match_previous_address_for_claim(claim)
    attached_docs, missing_docs = vault.check_claim_readiness(claim) if vault else ([], list(claim.difficulty.required_doc_labels))
    ssn_display = profile.ssn_raw if (include_full_ssn and profile.ssn_raw.strip()) else profile.ssn_masked
    today_str = datetime.now(timezone.utc).strftime("%B %d, %Y")

    story = []
    story.append(Paragraph("UNCLAIMED PROPERTY CLAIM FORM &amp; SWORN AFFIDAVIT OF OWNERSHIP", title_style))
    story.append(
        Paragraph(
            f"Prepared: {today_str} | Jurisdiction: {_esc(claim.jurisdiction)} | Property ID: {_esc(claim.property_id)}",
            subtitle_style,
        )
    )

    # 1. Claim & Evidence Summary Table
    story.append(Paragraph("1. Claim Identification &amp; Verified Evidence", section_style))
    claim_rows = [
        ["Listing Title", _esc(claim.listing_title)],
        ["Claim Amount", _esc(claim.valuation.format_display_line())],
        ["Disclosed Raw Value", _esc(claim.valuation.disclosed_raw)],
        ["Source / Agency", _esc(claim.source_name)],
        ["Holder Name", _esc(claim.holder_name)],
        ["Property Type", _esc(claim.property_type)],
        ["Property / Reference ID", _esc(claim.property_id)],
        ["Owner Name on Record", _esc(claim.owner_name_normalized)],
        [
            "Reported Address on Record",
            _esc(
                ", ".join(
                    p for p in [claim.reported_address, claim.reported_city, claim.reported_state, claim.reported_zip] if p
                )
                or "(Not reported on public listing)"
            ),
        ],
        ["Exact Source Evidence URL", Paragraph(f'<font color="#1D4ED8">{_esc(claim.evidence_url)}</font>', small_style)],
        ["Claim Difficulty Grade", _esc(claim.difficulty.label)],
    ]
    if claim.valuation.is_estimated and claim.valuation.estimation_basis:
        claim_rows.insert(3, ["Estimation Basis", _esc(claim.valuation.estimation_basis)])

    t1 = Table(claim_rows, colWidths=[2.05 * inch, 4.95 * inch])
    t1.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F1F5F9")),
                ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#0F172A")),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (1, 0), (1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(t1)

    # 2. Claimant Personal Information (Auto-Filled from Setup Wizard)
    story.append(Paragraph("2. Claimant Personal Information (Auto-Filled)", section_style))
    dl_display = (
        f"{profile.drivers_license_number} ({profile.drivers_license_state.upper()})"
        if profile.drivers_license_number.strip()
        else "(Attached copy of Driver's License)"
    )
    profile_rows = [
        ["Claimant Legal Name", _esc(profile.full_legal_name or claim.owner_name_normalized)],
        ["Date of Birth", _esc(profile.date_of_birth or "(Provided on ID)")],
        ["Social Security Number", _esc(ssn_display)],
        ["Driver's License / ID", _esc(dl_display)],
        ["Current Mailing Address", _esc(profile.current_address_formatted or "(Enter in Setup Wizard)")],
        ["Phone / Email", _esc(f"{profile.phone or 'N/A'}  |  {profile.email or 'N/A'}")],
        [
            "Matched Previous Address\n(Specific to This Claim)",
            _esc(
                f"{matched_prev_addr.formatted_one_line()} [{match_reason}]"
                if matched_prev_addr
                else "(No previous address configured)"
            ),
        ],
    ]
    t2 = Table(profile_rows, colWidths=[2.05 * inch, 4.95 * inch])
    t2.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EFF6FF")),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (1, 0), (1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#BFDBFE")),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(t2)

    # Full Predetermined Previous Address Schedule
    if len(profile.previous_addresses) > 1:
        story.append(Paragraph("Additional Predetermined Previous Addresses on File:", small_style))
        for idx, addr in enumerate(profile.previous_addresses, start=1):
            marker = " (MATCHED TO CLAIM)" if matched_prev_addr and addr == matched_prev_addr else ""
            story.append(Paragraph(f"&nbsp;&nbsp;{idx}. {_esc(addr.formatted_one_line())}{marker}", small_style))

    # 3. Supporting Documentation Checklist
    story.append(Paragraph("3. Required Documentation &amp; Attached Evidence Packet", section_style))
    doc_rows = [["Document Requirement", "Status", "Attached Filename"]]
    attached_map = {d.doc_key: d for d in attached_docs}
    for req_key, req_label in zip(claim.difficulty.required_doc_keys, claim.difficulty.required_doc_labels):
        if req_key in attached_map:
            d = attached_map[req_key]
            doc_rows.append([_esc(req_label), "ATTACHED", _esc(f"{d.filename} ({d.size_bytes:,} bytes)")])
        else:
            doc_rows.append([_esc(req_label), "MISSING", "Upload in Document Vault before submitting"])

    t3 = Table(doc_rows, colWidths=[3.15 * inch, 1.15 * inch, 2.70 * inch])
    t3.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(t3)

    # 4. Dedicated Prior Residency & Proof of Previous Address Pre-Fill (when required)
    requires_prev_addr = "proof_of_address" in claim.difficulty.required_doc_keys
    claim_reported_addr = ", ".join(
        p for p in [claim.reported_address, claim.reported_city, claim.reported_state, claim.reported_zip] if p
    )
    specific_prev_address = (
        matched_prev_addr.formatted_one_line()
        if matched_prev_addr
        else (claim_reported_addr or "(Enter prior address in Setup Wizard)")
    )

    if requires_prev_addr:
        story.append(Paragraph("4. Proof of Previous Address &amp; Prior Residency Attestation (Pre-Filled)", section_style))
        prev_addr_rows = [
            ["Specific Previous Address\n(Pre-Filled for This Claim)", _esc(specific_prev_address)],
            ["Match Verification Basis", _esc(match_reason if matched_prev_addr else "Reported address on official claim record")],
            ["Address Reported by Holder", _esc(claim_reported_addr or "(Not published on listing)")],
            ["Proof Document Attached", _esc(attached_map["proof_of_address"].filename if "proof_of_address" in attached_map else "Pending upload in Document Vault")],
        ]
        t_prev = Table(prev_addr_rows, colWidths=[2.05 * inch, 4.95 * inch])
        t_prev.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#FEF3C7")),
                    ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#FFFBEB")),
                    ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                    ("FONTNAME", (1, 0), (1, 0), "Helvetica-Bold"),
                    ("FONTNAME", (1, 1), (1, -1), "Helvetica"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8.8),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#F59E0B")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(t_prev)
        story.append(Spacer(1, 0.08 * inch))

    # 5. Sworn Affidavit Declaration
    decl_num = "5" if requires_prev_addr else "4"
    story.append(Paragraph(f"{decl_num}. Sworn Declaration &amp; Indemnification Affidavit", section_style))
    prev_addr_clause = (
        f" I specifically swear and affirm that I previously resided at or maintained an account registered to "
        f"<b>{_esc(specific_prev_address)}</b> in connection with this claim, and that any attached proof-of-address "
        f"documentation accurately verifies my prior connection to that specific address."
        if requires_prev_addr
        else ""
    )
    affidavit_text = (
        f"I, <b>{_esc(profile.full_legal_name or claim.owner_name_normalized)}</b>, declare under penalty of perjury "
        f"under the laws of the United States and the jurisdiction of <b>{_esc(claim.jurisdiction)}</b> that I am the "
        f"rightful and lawful owner (or legally authorized claimant) of the unclaimed property described above "
        f"(Reference/Property ID: <b>{_esc(claim.property_id)}</b>, Holder: <b>{_esc(claim.holder_name)}</b>).{prev_addr_clause} "
        f"I verify that all personal information, prior address history, and supporting identification documents "
        f"submitted with this claim are true, accurate, and complete to the best of my knowledge. I agree to indemnify "
        f"and hold harmless the custodial agency against any valid competing claim to the same property."
    )
    story.append(Paragraph(affidavit_text, body_style))
    story.append(Spacer(1, 0.25 * inch))

    sig_table = Table(
        [
            ["Claimant Signature: ________________________________________", f"Date: {today_str}"],
            [f"Printed Name: {_esc(profile.full_legal_name or claim.owner_name_normalized)}", ""],
        ],
        colWidths=[4.8 * inch, 2.2 * inch],
    )
    sig_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9.5),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(sig_table)

    # 6. Conditional Notary Block for Tier 4 / Tier 5 or Notarized Affidavit Claims
    notary_num = "6" if requires_prev_addr else "5"
    if claim.difficulty.tier >= 4 or "notarized_affidavit" in claim.difficulty.required_doc_keys:
        story.append(Paragraph(f"{notary_num}. Notary Public Acknowledgment (Required for This Claim Tier)", section_style))
        notary_text = (
            "State of ____________________   County of ____________________<br/>"
            "Subscribed and sworn to before me on this _____ day of ______________, 20____, by "
            f"<b>{_esc(profile.full_legal_name or claim.owner_name_normalized)}</b>, who proved to me on the basis of "
            "satisfactory government photo identification to be the person whose name is subscribed to this instrument.<br/><br/>"
            "Notary Public Signature: ________________________________   Commission Expires: ____________   [OFFICIAL SEAL]"
        )
        story.append(Paragraph(notary_text, small_style))

    doc.build(story)
    pdf_bytes = buf.getvalue()
    buf.close()

    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in claim.property_id)[:40]
    filename = f"Claim_Affidavit_{claim.source_id}_{safe_id}.pdf"
    return pdf_bytes, filename


def _esc(text: str) -> str:
    """Escape XML special characters for ReportLab Paragraph markup."""
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
