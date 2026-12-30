"""
Claim Difficulty Grading Engine.

Grades every claim transparently from Easiest to Hardest based strictly on
the documentation burden required to recover the property:
- Level 1 (Easiest): Driver's License / Government Photo ID only.
- Level 2 (Easy): Driver's License + Social Security Card / SSN verification.
- Level 3 (Moderate): + Proof of Previous Address (utility bill, lease, tax return).
- Level 4 (Hard): + Notarized Affidavit / Original Ownership Proof / Financial Statement.
- Level 5 (Hardest): + Court Order / Probate / Death Certificate / Title or Multi-Agency Proof.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


# Canonical document keys and their individual difficulty weight
DOCUMENT_CATALOG: dict[str, tuple[str, int]] = {
    "drivers_license": ("Driver's License / Gov Photo ID", 10),
    "ssn_card": ("Social Security Card / SSN Verification", 15),
    "proof_of_address": ("Proof of Previous Address (Utility Bill / Tax Return / Lease)", 20),
    "signed_claim_form": ("Signed Claim Form", 5),
    "notarized_affidavit": ("Notarized Claimant Affidavit", 25),
    "account_ownership_proof": ("Original Account / Policy / Ownership Statement", 20),
    "w9_tax_form": ("IRS Form W-9 / Tax Identification", 10),
    "name_change_proof": ("Legal Name Change / Marriage Certificate", 15),
    "death_certificate": ("Certified Death Certificate", 25),
    "probate_authority": ("Court Order / Letters Testamentary / Probate Authority", 35),
    "physical_custody_proof": ("Receipt / Serial Number / Physical Ownership Proof", 25),
    "title_deed_proof": ("Title / Deed / Mineral Lease / Corporate Resolution", 30),
}


@dataclass(frozen=True)
class DifficultyGrade:
    """Computed difficulty rating for an individual claim."""

    tier: int  # 1 (Easiest) .. 5 (Hardest)
    score: int  # Numeric score for precise ascending/descending sorting
    label: str  # e.g., "Tier 1 — Easiest (ID Only)"
    required_doc_keys: tuple[str, ...]
    required_doc_labels: tuple[str, ...]
    explanation: str


def grade_claim_difficulty(required_doc_keys: Iterable[str]) -> DifficultyGrade:
    """
    Calculate deterministic claim difficulty strictly from required documents.
    Easiest = Driver's License only (score 10, Tier 1).
    Harder = score and tier increase as requested documents pile up.
    """
    unique_keys: list[str] = []
    for k in required_doc_keys:
        if k not in unique_keys:
            unique_keys.append(k)

    if not unique_keys:
        unique_keys = ["drivers_license"]

    labels: list[str] = []
    score = 0
    for key in unique_keys:
        if key in DOCUMENT_CATALOG:
            label, weight = DOCUMENT_CATALOG[key]
            labels.append(label)
            score += weight
        else:
            labels.append(key.replace("_", " ").title())
            score += 15

    # Small surcharge for document stack volume so more docs always rank harder
    doc_count = len(unique_keys)
    if doc_count > 1:
        score += (doc_count - 1) * 3

    key_set = set(unique_keys)
    if key_set <= {"drivers_license"}:
        tier = 1
        tier_label = "Tier 1 — Easiest (Driver's License Only)"
    elif score <= 32 and not (key_set & {"notarized_affidavit", "probate_authority", "death_certificate", "title_deed_proof"}):
        tier = 2
        tier_label = "Tier 2 — Easy (ID + Secondary Proof)"
    elif score <= 58 and not (key_set & {"probate_authority", "death_certificate"}):
        tier = 3
        tier_label = "Tier 3 — Moderate (ID + Address / Form Stack)"
    elif score <= 88 and "probate_authority" not in key_set:
        tier = 4
        tier_label = "Tier 4 — Hard (Notarized Affidavit / Multi-Doc Proof)"
    else:
        tier = 5
        tier_label = "Tier 5 — Hardest (Legal / Court / Extensive Documentation)"

    explanation = f"{doc_count} required document(s): " + ", ".join(labels)
    return DifficultyGrade(
        tier=tier,
        score=score,
        label=tier_label,
        required_doc_keys=tuple(unique_keys),
        required_doc_labels=tuple(labels),
        explanation=explanation,
    )
