"""
RAM-Only Ephemeral Setup Wizard Profile & Supporting Document Vault.

Zero database, zero SQL, zero Firebase, zero persistent disk storage:
- Personal affidavit fields, predetermined previous addresses, and uploaded
  sensitive documents (Driver's License, Social Security Card, Proof of Address,
  etc.) live strictly in volatile memory.
- Provides automatic per-claim previous-address matching so each claim's form
  and affidavit dynamically reflect the right prior residence.
- Provides secure in-memory zeroing (`secure_wipe()`) once all claims have been
  submitted/prepared in Gmail and alarms are configured.
"""

from __future__ import annotations

import mimetypes
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .difficulty import DOCUMENT_CATALOG
from .models import ClaimRecord


@dataclass
class PreviousAddress:
    """A predetermined previous address entered once in the Setup Wizard."""

    street: str
    city: str
    state: str
    zip_code: str
    years_lived: str = ""  # e.g., "2016-2021"
    label: str = ""        # e.g., "Former Austin Apartment"

    def formatted_one_line(self) -> str:
        parts = [self.street.strip(), self.city.strip(), f"{self.state.strip().upper()} {self.zip_code.strip()}".strip()]
        base = ", ".join(p for p in parts if p)
        if self.years_lived.strip():
            return f"{base} ({self.years_lived.strip()})"
        return base


@dataclass
class ClaimantProfile:
    """One-time Setup Wizard personal information required for affidavits (RAM-only)."""

    first_name: str = ""
    middle_name: str = ""
    last_name: str = ""
    date_of_birth: str = ""        # YYYY-MM-DD or MM/DD/YYYY
    ssn_raw: str = ""              # Kept strictly in RAM, masked in UI
    drivers_license_number: str = ""
    drivers_license_state: str = ""
    phone: str = ""
    email: str = ""
    current_street: str = ""
    current_city: str = ""
    current_state: str = ""
    current_zip: str = ""
    previous_addresses: list[PreviousAddress] = field(default_factory=list)
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def full_legal_name(self) -> str:
        return " ".join(p.strip() for p in (self.first_name, self.middle_name, self.last_name) if p.strip())

    @property
    def current_address_formatted(self) -> str:
        parts = [
            self.current_street.strip(),
            self.current_city.strip(),
            f"{self.current_state.strip().upper()} {self.current_zip.strip()}".strip(),
        ]
        return ", ".join(p for p in parts if p)

    @property
    def ssn_masked(self) -> str:
        digits = re.sub(r"\D", "", self.ssn_raw)
        if len(digits) >= 4:
            return f"***-**-{digits[-4:]}"
        return "(Not provided)"

    def is_complete_for_affidavit(self) -> tuple[bool, list[str]]:
        missing: list[str] = []
        if not self.first_name.strip() or not self.last_name.strip():
            missing.append("Legal First & Last Name")
        if not self.current_street.strip() or not self.current_city.strip() or not self.current_state.strip():
            missing.append("Current Mailing Address")
        if not self.email.strip():
            missing.append("Email Address")
        if not self.phone.strip():
            missing.append("Phone Number")
        return (len(missing) == 0), missing

    def match_previous_address_for_claim(self, claim: ClaimRecord) -> tuple[Optional[PreviousAddress], str]:
        """
        Automatically select the best predetermined previous address reflecting
        this specific individual claim (comparing zip, street tokens, city, state).
        """
        if not self.previous_addresses:
            return None, "No predetermined previous addresses configured in Setup Wizard."

        c_state = claim.reported_state.strip().upper()
        c_city = claim.reported_city.strip().lower()
        c_zip = re.sub(r"\D", "", claim.reported_zip)[:5]
        c_addr_tokens = set(re.findall(r"[a-z0-9]+", claim.reported_address.lower()))

        best_addr: Optional[PreviousAddress] = None
        best_score = -1
        best_reason = ""

        for addr in self.previous_addresses:
            score = 0
            reasons: list[str] = []
            a_state = addr.state.strip().upper()
            a_city = addr.city.strip().lower()
            a_zip = re.sub(r"\D", "", addr.zip_code)[:5]
            a_tokens = set(re.findall(r"[a-z0-9]+", addr.street.lower()))

            if c_zip and a_zip and c_zip == a_zip:
                score += 40
                reasons.append("ZIP match")
            if c_state and a_state and c_state == a_state:
                score += 25
                reasons.append(f"State match ({a_state})")
            if c_city and a_city and (c_city == a_city or c_city in a_city or a_city in c_city):
                score += 30
                reasons.append(f"City match ({addr.city})")
            if c_addr_tokens and a_tokens:
                overlap = c_addr_tokens & a_tokens
                if overlap:
                    score += min(50, len(overlap) * 15)
                    reasons.append("Street overlap")

            if score > best_score:
                best_score = score
                best_addr = addr
                best_reason = ", ".join(reasons) if reasons else "Primary predetermined address fallback"

        if best_score > 0 and best_addr:
            return best_addr, f"Auto-matched ({best_reason})"
        # Fallback to first predetermined address while stating transparently it's a fallback
        return self.previous_addresses[0], "No exact location field on record — defaulted to primary prior address"

    def wipe(self) -> None:
        """Clear all personal information from RAM."""
        self.first_name = ""
        self.middle_name = ""
        self.last_name = ""
        self.date_of_birth = ""
        self.ssn_raw = ""
        self.drivers_license_number = ""
        self.drivers_license_state = ""
        self.phone = ""
        self.email = ""
        self.current_street = ""
        self.current_city = ""
        self.current_state = ""
        self.current_zip = ""
        self.previous_addresses.clear()


@dataclass
class UploadedDocument:
    """Supporting document stored strictly in RAM as a mutable bytearray for secure wiping."""

    doc_key: str        # Key in DOCUMENT_CATALOG (e.g., "drivers_license", "ssn_card") or custom key
    label: str
    filename: str
    mime_type: str
    content: bytearray  # Mutable buffer so secure_wipe() overwrites every byte with 0x00
    uploaded_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def size_bytes(self) -> int:
        return len(self.content)

    def zero_memory(self) -> None:
        for i in range(len(self.content)):
            self.content[i] = 0
        self.content.clear()


class EphemeralDocumentVault:
    """
    In-memory vault for Driver's License, Social Security Card, Proof of Address,
    and any other claim documentation. Never writes uploaded documents to disk.
    """

    def __init__(self) -> None:
        self._documents: dict[str, UploadedDocument] = {}

    def upload_from_file(self, doc_key: str, file_path: str, custom_label: str = "") -> UploadedDocument:
        """Read a local file into RAM (never copying or persisting it into any DB)."""
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"Document file not found: {file_path}")
        with open(file_path, "rb") as fh:
            raw = bytearray(fh.read())
        filename = os.path.basename(file_path)
        mime, _ = mimetypes.guess_type(filename)
        return self.upload_bytes(
            doc_key=doc_key,
            filename=filename,
            data=raw,
            mime_type=mime or "application/octet-stream",
            custom_label=custom_label,
        )

    def upload_bytes(
        self,
        doc_key: str,
        filename: str,
        data: bytes | bytearray,
        mime_type: str = "application/octet-stream",
        custom_label: str = "",
    ) -> UploadedDocument:
        """Store raw document bytes directly in RAM."""
        if doc_key in self._documents:
            self._documents[doc_key].zero_memory()
        label = custom_label.strip() or (
            DOCUMENT_CATALOG[doc_key][0] if doc_key in DOCUMENT_CATALOG else doc_key.replace("_", " ").title()
        )
        doc = UploadedDocument(
            doc_key=doc_key,
            label=label,
            filename=filename,
            mime_type=mime_type,
            content=bytearray(data),
        )
        self._documents[doc_key] = doc
        return doc

    def remove(self, doc_key: str) -> None:
        doc = self._documents.pop(doc_key, None)
        if doc:
            doc.zero_memory()

    def get(self, doc_key: str) -> Optional[UploadedDocument]:
        return self._documents.get(doc_key)

    def list_documents(self) -> list[UploadedDocument]:
        return list(self._documents.values())

    def check_claim_readiness(self, claim: ClaimRecord) -> tuple[list[UploadedDocument], list[str]]:
        """
        Return (attached_docs, missing_doc_labels) for a specific claim based on
        the claim's required document list.
        """
        attached: list[UploadedDocument] = []
        missing_labels: list[str] = []
        for req_key in claim.difficulty.required_doc_keys:
            doc = self._documents.get(req_key)
            if doc:
                attached.append(doc)
            else:
                lbl = DOCUMENT_CATALOG[req_key][0] if req_key in DOCUMENT_CATALOG else req_key
                missing_labels.append(lbl)
        return attached, missing_labels

    def secure_wipe(self) -> int:
        """Overwrite every uploaded document byte in RAM with zeros and clear the vault."""
        count = len(self._documents)
        for doc in self._documents.values():
            doc.zero_memory()
        self._documents.clear()
        return count


@dataclass
class EphemeralSessionStore:
    """
    Single top-level RAM-only session container.
    Zero SQL, zero Firebase, zero disk persistence. Calling `wipe_all()` erases
    all claimant PII, uploaded documents, OAuth tokens, and cached claim results.
    """

    profile: ClaimantProfile = field(default_factory=ClaimantProfile)
    vault: EphemeralDocumentVault = field(default_factory=EphemeralDocumentVault)
    claims: list[ClaimRecord] = field(default_factory=list)
    gmail_access_token: str = ""
    gmail_user_email: str = ""

    def wipe_all(self) -> dict[str, int]:
        """Securely wipe all sensitive data from RAM once claims & alarms are set in Gmail."""
        wiped_docs = self.vault.secure_wipe()
        wiped_claims = len(self.claims)
        self.profile.wipe()
        self.claims.clear()
        self.gmail_access_token = ""
        self.gmail_user_email = ""
        return {"documents_wiped": wiped_docs, "claims_cleared": wiped_claims}
