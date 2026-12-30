"""
Local Named User Profile Storage (Zero SQL, Zero Firebase, Zero Cloud Database).

Stores a user's complete desktop workspace locally under their own name inside
`~/.unclaimed_property_profiles/<Safe_User_Name>/`:
  - `profile.json` (owner-only 0600 permissions):
      * Setup Wizard personal details & predetermined previous addresses
      * Tracked claims, exact Decimal amounts, progress stage (0%-100%), and timeline history
      * Staged/sent Gmail approvals, detected agency email responses, and response alarms
      * Daily Gmail response-check schedule (`last_daily_check_iso`, `daily_check_enabled`)
  - `documents/` (owner-only 0700 permissions):
      * Uploaded supporting documents (Driver's License, SSN card, Proof of Address, etc.)

No SQLite, no SQL, no Firebase, and no cloud telemetry. Profiles can be loaded on
relaunch to keep tracking daily response emails and claim progress, and deleted
cleanly once all claims are paid and closed.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .difficulty import grade_claim_difficulty
from .gmail_sync import GmailClaimSyncService, IncomingAgencyResponse, PendingEmailApproval, ResponseAlarm
from .models import ClaimProgressStage, ClaimRecord, ProgressEvent
from .money import AmountValuation
from .vault import ClaimantProfile, EphemeralSessionStore, PreviousAddress


DEFAULT_PROFILES_ROOT = Path.home() / ".unclaimed_property_profiles"


def sanitize_profile_name(raw_name: str) -> str:
    """Convert a user's full name (e.g., 'Chad Bruce') into a safe folder name ('Chad_Bruce')."""
    cleaned = re.sub(r"[^A-Za-z0-9 _\-]", "", (raw_name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_")
    if not cleaned:
        raise ValueError("Profile name must contain letters or numbers (e.g., 'Chad Bruce').")
    return cleaned[:64]


def _chmod_private(path: Path, is_dir: bool = False) -> None:
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


class LocalProfileManager:
    """Manages named local desktop profiles (JSON + local document folder, zero SQL/Firebase)."""

    def __init__(self, root_dir: Optional[Path] = None) -> None:
        self.root_dir = Path(root_dir) if root_dir else DEFAULT_PROFILES_ROOT
        self.root_dir.mkdir(parents=True, exist_ok=True)
        _chmod_private(self.root_dir, is_dir=True)

    def list_profiles(self) -> list[str]:
        """Return display names of all saved local user profiles."""
        if not self.root_dir.exists():
            return []
        names: list[str] = []
        for child in sorted(self.root_dir.iterdir()):
            if child.is_dir() and (child / "profile.json").is_file():
                try:
                    data = json.loads((child / "profile.json").read_text(encoding="utf-8"))
                    names.append(str(data.get("profile_display_name") or child.name.replace("_", " ")))
                except Exception:
                    names.append(child.name.replace("_", " "))
        return names

    def profile_dir(self, profile_name: str) -> Path:
        return self.root_dir / sanitize_profile_name(profile_name)

    def save_profile(
        self,
        profile_name: str,
        session: EphemeralSessionStore,
        gmail: GmailClaimSyncService,
        last_daily_check_iso: str = "",
        daily_check_enabled: bool = True,
    ) -> Path:
        """Atomically save the full workspace under the user's name."""
        pdir = self.profile_dir(profile_name)
        docs_dir = pdir / "documents"
        pdir.mkdir(parents=True, exist_ok=True)
        docs_dir.mkdir(parents=True, exist_ok=True)
        _chmod_private(pdir, is_dir=True)
        _chmod_private(docs_dir, is_dir=True)

        # Persist vault documents cleanly into owner-only documents/ folder
        saved_docs_meta: list[dict[str, Any]] = []
        active_doc_files: set[str] = set()
        for doc in session.vault.list_documents():
            safe_doc_fname = f"{sanitize_profile_name(doc.doc_key)}__{os.path.basename(doc.filename)}"
            doc_path = docs_dir / safe_doc_fname
            doc_path.write_bytes(bytes(doc.content))
            _chmod_private(doc_path, is_dir=False)
            active_doc_files.add(safe_doc_fname)
            saved_docs_meta.append(
                {
                    "doc_key": doc.doc_key,
                    "label": doc.label,
                    "filename": doc.filename,
                    "stored_filename": safe_doc_fname,
                    "mime_type": doc.mime_type,
                    "uploaded_at": doc.uploaded_at.isoformat(),
                }
            )
        # Clean up documents removed from the vault
        for existing in docs_dir.iterdir():
            if existing.is_file() and existing.name not in active_doc_files:
                existing.unlink(missing_ok=True)

        payload: dict[str, Any] = {
            "schema_version": 1,
            "profile_display_name": profile_name.strip(),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "daily_check_enabled": bool(daily_check_enabled),
            "last_daily_check_iso": last_daily_check_iso,
            "gmail_user_email": gmail.connected_email or session.gmail_user_email,
            "claimant_profile": {
                "first_name": session.profile.first_name,
                "middle_name": session.profile.middle_name,
                "last_name": session.profile.last_name,
                "date_of_birth": session.profile.date_of_birth,
                "ssn_raw": session.profile.ssn_raw,
                "drivers_license_number": session.profile.drivers_license_number,
                "drivers_license_state": session.profile.drivers_license_state,
                "phone": session.profile.phone,
                "email": session.profile.email,
                "current_street": session.profile.current_street,
                "current_city": session.profile.current_city,
                "current_state": session.profile.current_state,
                "current_zip": session.profile.current_zip,
                "previous_addresses": [
                    {
                        "street": a.street,
                        "city": a.city,
                        "state": a.state,
                        "zip_code": a.zip_code,
                        "years_lived": a.years_lived,
                        "label": a.label,
                    }
                    for a in session.profile.previous_addresses
                ],
            },
            "documents": saved_docs_meta,
            "claims": [_serialize_claim(c) for c in session.claims],
            "pending_approvals": [_serialize_approval(a) for a in gmail.pending_approvals.values()],
            "alarms": [_serialize_alarm(al) for al in gmail.alarms.values()],
            "detected_responses": [_serialize_response(r) for r in gmail.detected_responses],
        }

        target = pdir / "profile.json"
        tmp = pdir / "profile.json.tmp"
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _chmod_private(tmp, is_dir=False)
        tmp.replace(target)
        _chmod_private(target, is_dir=False)
        return target

    def load_profile(
        self,
        profile_name: str,
        session: EphemeralSessionStore,
        gmail: GmailClaimSyncService,
    ) -> dict[str, Any]:
        """Load a saved named profile back into session + gmail state."""
        pdir = self.profile_dir(profile_name)
        target = pdir / "profile.json"
        if not target.is_file():
            raise FileNotFoundError(f"Profile '{profile_name}' not found at {target}")

        data = json.loads(target.read_text(encoding="utf-8"))

        # Clear existing in-memory state cleanly (keep active OAuth token if already connected)
        active_token = gmail._access_token
        active_email = gmail._user_email
        session.wipe_all()
        gmail.wipe_all()
        if active_token:
            gmail._access_token = active_token
            gmail._user_email = active_email

        cp = data.get("claimant_profile") or {}
        session.profile = ClaimantProfile(
            first_name=cp.get("first_name", ""),
            middle_name=cp.get("middle_name", ""),
            last_name=cp.get("last_name", ""),
            date_of_birth=cp.get("date_of_birth", ""),
            ssn_raw=cp.get("ssn_raw", ""),
            drivers_license_number=cp.get("drivers_license_number", ""),
            drivers_license_state=cp.get("drivers_license_state", ""),
            phone=cp.get("phone", ""),
            email=cp.get("email", ""),
            current_street=cp.get("current_street", ""),
            current_city=cp.get("current_city", ""),
            current_state=cp.get("current_state", ""),
            current_zip=cp.get("current_zip", ""),
            previous_addresses=[
                PreviousAddress(
                    street=a.get("street", ""),
                    city=a.get("city", ""),
                    state=a.get("state", ""),
                    zip_code=a.get("zip_code", ""),
                    years_lived=a.get("years_lived", ""),
                    label=a.get("label", ""),
                )
                for a in cp.get("previous_addresses", [])
            ],
        )
        session.gmail_user_email = data.get("gmail_user_email", "")

        # Reload uploaded documents into RAM vault
        docs_dir = pdir / "documents"
        for dm in data.get("documents", []):
            stored = docs_dir / dm.get("stored_filename", "")
            if stored.is_file():
                session.vault.upload_bytes(
                    doc_key=dm.get("doc_key", "custom_document"),
                    filename=dm.get("filename", stored.name),
                    data=stored.read_bytes(),
                    mime_type=dm.get("mime_type", "application/octet-stream"),
                    custom_label=dm.get("label", ""),
                )

        # Reload tracked claims + progress bars
        session.claims = [_deserialize_claim(c) for c in data.get("claims", [])]

        # Reload Gmail approvals, alarms, & detected agency responses
        for apr_d in data.get("pending_approvals", []):
            apr = _deserialize_approval(apr_d)
            gmail.pending_approvals[apr.approval_id] = apr
        for alm_d in data.get("alarms", []):
            alm = _deserialize_alarm(alm_d)
            gmail.alarms[alm.alarm_id] = alm
        for resp_d in data.get("detected_responses", []):
            gmail.detected_responses.append(_deserialize_response(resp_d))

        return {
            "profile_display_name": data.get("profile_display_name", profile_name),
            "saved_at": data.get("saved_at", ""),
            "last_daily_check_iso": data.get("last_daily_check_iso", ""),
            "daily_check_enabled": bool(data.get("daily_check_enabled", True)),
            "claims_loaded": len(session.claims),
            "documents_loaded": len(session.vault.list_documents()),
        }

    def delete_profile(self, profile_name: str) -> bool:
        """Securely delete a saved local profile directory from disk."""
        pdir = self.profile_dir(profile_name)
        if not pdir.exists():
            return False
        # Overwrite sensitive files before unlinking
        for fpath in pdir.rglob("*"):
            if fpath.is_file():
                try:
                    size = fpath.stat().st_size
                    if size > 0:
                        fpath.write_bytes(b"\x00" * size)
                except OSError:
                    pass
        shutil.rmtree(pdir, ignore_errors=True)
        return True


def _serialize_claim(c: ClaimRecord) -> dict[str, Any]:
    return {
        "record_id": c.record_id,
        "source_id": c.source_id,
        "source_name": c.source_name,
        "jurisdiction": c.jurisdiction,
        "listing_title": c.listing_title,
        "valuation": {
            "exact_amount": str(c.valuation.exact_amount) if c.valuation.exact_amount is not None else None,
            "is_estimated": c.valuation.is_estimated,
            "disclosed_raw": c.valuation.disclosed_raw,
            "estimated_amount": str(c.valuation.estimated_amount) if c.valuation.estimated_amount is not None else None,
            "estimation_basis": c.valuation.estimation_basis,
            "currency": c.valuation.currency,
        },
        "evidence_url": c.evidence_url,
        "owner_name_raw": c.owner_name_raw,
        "owner_name_normalized": c.owner_name_normalized,
        "matched_middle": c.matched_middle,
        "holder_name": c.holder_name,
        "property_type": c.property_type,
        "reported_address": c.reported_address,
        "reported_city": c.reported_city,
        "reported_state": c.reported_state,
        "reported_zip": c.reported_zip,
        "property_id": c.property_id,
        "required_doc_keys": list(c.difficulty.required_doc_keys),
        "claim_channel": c.claim_channel,
        "agency_email": c.agency_email,
        "source_verified_live": c.source_verified_live,
        "character_wrap_detected": c.character_wrap_detected,
        "retrieved_at": c.retrieved_at.isoformat(),
        "notes": c.notes,
        "progress_stage": c.progress_stage.value,
        "progress_history": [
            {"timestamp_iso": ev.timestamp_iso, "stage": ev.stage, "summary": ev.summary}
            for ev in c.progress_history
        ],
        "gmail_thread_id": c.gmail_thread_id,
        "last_checked_iso": c.last_checked_iso,
    }


def _deserialize_claim(d: dict[str, Any]) -> ClaimRecord:
    vd = d.get("valuation") or {}
    val = AmountValuation(
        exact_amount=Decimal(vd["exact_amount"]) if vd.get("exact_amount") is not None else None,
        is_estimated=bool(vd.get("is_estimated", False)),
        disclosed_raw=str(vd.get("disclosed_raw", "")),
        estimated_amount=Decimal(vd["estimated_amount"]) if vd.get("estimated_amount") is not None else None,
        estimation_basis=str(vd.get("estimation_basis", "")),
        currency=str(vd.get("currency", "USD")),
    )
    stage_str = d.get("progress_stage", ClaimProgressStage.DISCOVERED.value)
    try:
        stage = ClaimProgressStage(stage_str)
    except ValueError:
        stage = ClaimProgressStage.DISCOVERED

    try:
        ret_dt = datetime.fromisoformat(d.get("retrieved_at", ""))
    except Exception:
        ret_dt = datetime.now(timezone.utc)

    return ClaimRecord(
        record_id=d["record_id"],
        source_id=d["source_id"],
        source_name=d["source_name"],
        jurisdiction=d["jurisdiction"],
        listing_title=d["listing_title"],
        valuation=val,
        evidence_url=d["evidence_url"],
        owner_name_raw=d.get("owner_name_raw", ""),
        owner_name_normalized=d.get("owner_name_normalized", ""),
        matched_middle=d.get("matched_middle", ""),
        holder_name=d.get("holder_name", ""),
        property_type=d.get("property_type", ""),
        reported_address=d.get("reported_address", ""),
        reported_city=d.get("reported_city", ""),
        reported_state=d.get("reported_state", ""),
        reported_zip=d.get("reported_zip", ""),
        property_id=d.get("property_id", ""),
        difficulty=grade_claim_difficulty(d.get("required_doc_keys") or ["drivers_license"]),
        claim_channel=d.get("claim_channel", "ONLINE_PORTAL"),
        agency_email=d.get("agency_email", ""),
        source_verified_live=bool(d.get("source_verified_live", True)),
        character_wrap_detected=bool(d.get("character_wrap_detected", False)),
        retrieved_at=ret_dt,
        notes=d.get("notes", ""),
        progress_stage=stage,
        progress_history=[
            ProgressEvent(
                timestamp_iso=ev.get("timestamp_iso", ""),
                stage=ev.get("stage", ""),
                summary=ev.get("summary", ""),
            )
            for ev in d.get("progress_history", [])
        ],
        gmail_thread_id=d.get("gmail_thread_id", ""),
        last_checked_iso=d.get("last_checked_iso", ""),
    )


def _serialize_approval(a: PendingEmailApproval) -> dict[str, Any]:
    return {
        "approval_id": a.approval_id,
        "claim_record_id": a.claim_record_id,
        "property_id": a.property_id,
        "email_kind": a.email_kind,
        "to_email": a.to_email,
        "subject": a.subject,
        "body_text": a.body_text,
        "attachment_names": list(a.attachment_names),
        "raw_mime_b64": base64.b64encode(a.raw_mime_bytes).decode("ascii"),
        "gmail_draft_id": a.gmail_draft_id,
        "gmail_thread_id": a.gmail_thread_id,
        "gmail_sent_message_id": a.gmail_sent_message_id,
        "status": a.status,
        "created_at": a.created_at.isoformat(),
        "sent_at": a.sent_at.isoformat() if a.sent_at else None,
        "response_classification": a.response_classification,
    }


def _deserialize_approval(d: dict[str, Any]) -> PendingEmailApproval:
    raw_bytes = base64.b64decode(d.get("raw_mime_b64", "")) if d.get("raw_mime_b64") else b""
    try:
        created = datetime.fromisoformat(d.get("created_at", ""))
    except Exception:
        created = datetime.now(timezone.utc)
    sent = None
    if d.get("sent_at"):
        try:
            sent = datetime.fromisoformat(d["sent_at"])
        except Exception:
            sent = None
    return PendingEmailApproval(
        approval_id=d["approval_id"],
        claim_record_id=d.get("claim_record_id", ""),
        property_id=d.get("property_id", ""),
        email_kind=d.get("email_kind", "INITIAL_CLAIM"),
        to_email=d.get("to_email", ""),
        subject=d.get("subject", ""),
        body_text=d.get("body_text", ""),
        attachment_names=list(d.get("attachment_names", [])),
        raw_mime_bytes=raw_bytes,
        gmail_draft_id=d.get("gmail_draft_id", ""),
        gmail_thread_id=d.get("gmail_thread_id", ""),
        gmail_sent_message_id=d.get("gmail_sent_message_id", ""),
        status=d.get("status", "PENDING_HUMAN_APPROVAL"),
        created_at=created,
        sent_at=sent,
        response_classification=d.get("response_classification", ""),
    )


def _serialize_alarm(al: ResponseAlarm) -> dict[str, Any]:
    return {
        "alarm_id": al.alarm_id,
        "claim_record_id": al.claim_record_id,
        "property_id": al.property_id,
        "source_name": al.source_name,
        "trigger_at": al.trigger_at.isoformat(),
        "reason": al.reason,
        "status": al.status,
        "gmail_thread_id": al.gmail_thread_id,
        "calendar_event_id": al.calendar_event_id,
    }


def _deserialize_alarm(d: dict[str, Any]) -> ResponseAlarm:
    try:
        trig = datetime.fromisoformat(d.get("trigger_at", ""))
    except Exception:
        trig = datetime.now(timezone.utc)
    return ResponseAlarm(
        alarm_id=d["alarm_id"],
        claim_record_id=d.get("claim_record_id", ""),
        property_id=d.get("property_id", ""),
        source_name=d.get("source_name", ""),
        trigger_at=trig,
        reason=d.get("reason", ""),
        status=d.get("status", "ARMED"),
        gmail_thread_id=d.get("gmail_thread_id", ""),
        calendar_event_id=d.get("calendar_event_id", ""),
    )


def _serialize_response(r: IncomingAgencyResponse) -> dict[str, Any]:
    return {
        "gmail_message_id": r.gmail_message_id,
        "gmail_thread_id": r.gmail_thread_id,
        "sender": r.sender,
        "subject": r.subject,
        "snippet": r.snippet,
        "received_at": r.received_at,
        "classification": r.classification,
        "matched_property_id": r.matched_property_id,
    }


def _deserialize_response(d: dict[str, Any]) -> IncomingAgencyResponse:
    return IncomingAgencyResponse(
        gmail_message_id=d.get("gmail_message_id", ""),
        gmail_thread_id=d.get("gmail_thread_id", ""),
        sender=d.get("sender", ""),
        subject=d.get("subject", ""),
        snippet=d.get("snippet", ""),
        received_at=d.get("received_at", ""),
        classification=d.get("classification", "GENERAL_STATUS_UPDATE"),
        matched_property_id=d.get("matched_property_id", ""),
    )
