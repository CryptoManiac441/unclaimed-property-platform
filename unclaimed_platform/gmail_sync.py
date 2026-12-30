"""
Zero-Port Gmail API Sync, Human-in-the-Loop Approval Gate, Automated Prepared
Responses, and Response Alarms.

Design guarantees:
- ZERO OPEN PORTS: Uses outbound HTTPS calls to Google Gmail REST API & Google
  Calendar API with in-memory OAuth 2.0 Bearer token / PKCE manual code exchange
  (never starts a localhost OAuth server).
- STRICT HUMAN-IN-THE-LOOP APPROVAL: Neither initial claim emails nor automated
  prepared reply emails can ever be sent automatically. Every message is staged
  as a Gmail Draft + PendingEmailApproval item and requires explicit human
  approval (`human_confirmed=True`) to send.
- ZERO DATABASE: All queue state and tokens stay strictly in RAM; once drafts
  and Calendar/Gmail alarms are created inside the user's Google account, local
  session RAM can be securely wiped with nothing saved locally.
"""

from __future__ import annotations

import base64
import email.encoders
import hashlib
import secrets
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import httpx

from .forms import generate_claim_affidavit_pdf_bytes
from .models import ClaimProgressStage, ClaimRecord
from .vault import ClaimantProfile, EphemeralDocumentVault, UploadedDocument


def is_daily_check_due(last_daily_check_iso: str, interval_hours: int = 24) -> bool:
    """Return True if no daily Gmail check has run yet or >= interval_hours have elapsed."""
    if not (last_daily_check_iso or "").strip():
        return True
    try:
        last_dt = datetime.fromisoformat(last_daily_check_iso.strip())
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        elapsed = datetime.now(timezone.utc) - last_dt
        return elapsed >= timedelta(hours=interval_hours)
    except Exception:
        return True


GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3/calendars/primary"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
REQUIRED_SCOPES = (
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
)


@dataclass
class PendingEmailApproval:
    """An outbound claim or prepared reply email locked behind Human-in-the-Loop approval."""

    approval_id: str
    claim_record_id: str
    property_id: str
    email_kind: str  # "INITIAL_CLAIM" or "PREPARED_AUTO_REPLY"
    to_email: str
    subject: str
    body_text: str
    attachment_names: list[str]
    raw_mime_bytes: bytes
    gmail_draft_id: str = ""
    gmail_thread_id: str = ""
    gmail_sent_message_id: str = ""
    status: str = "PENDING_HUMAN_APPROVAL"  # PENDING_HUMAN_APPROVAL | SENT | REJECTED
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    sent_at: Optional[datetime] = None
    response_classification: str = ""


@dataclass
class ResponseAlarm:
    """An active response alarm / follow-up reminder for a submitted claim."""

    alarm_id: str
    claim_record_id: str
    property_id: str
    source_name: str
    trigger_at: datetime
    reason: str
    status: str = "ARMED"  # ARMED | TRIGGERED_RESPONSE_RECEIVED | DISMISSED
    gmail_thread_id: str = ""
    calendar_event_id: str = ""


@dataclass
class IncomingAgencyResponse:
    """A real reply detected in Gmail from an unclaimed property agency or custodian."""

    gmail_message_id: str
    gmail_thread_id: str
    sender: str
    subject: str
    snippet: str
    received_at: str
    classification: str
    matched_property_id: str


def build_pkce_auth_url(
    client_id: str,
    redirect_uri: str = "urn:ietf:wg:oauth:2.0:oob",
) -> tuple[str, str]:
    """
    Build a zero-port OAuth 2.0 PKCE authorization URL.
    Returns (authorization_url, code_verifier) so the user can sign in via their
    browser and paste the authorization code without opening ANY local port.
    """
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    params = {
        "client_id": client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(REQUIRED_SCOPES),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "online",
        "prompt": "consent",
    }
    return f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}", verifier


def exchange_pkce_code_for_token(
    client_id: str,
    client_secret: str,
    auth_code: str,
    code_verifier: str,
    redirect_uri: str = "urn:ietf:wg:oauth:2.0:oob",
) -> str:
    """Exchange a pasted OAuth authorization code for an in-memory access token (zero ports)."""
    data = {
        "client_id": client_id.strip(),
        "code": auth_code.strip(),
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if client_secret.strip():
        data["client_secret"] = client_secret.strip()

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(GOOGLE_TOKEN_URL, data=data)
        resp.raise_for_status()
        payload = resp.json()
        token = payload.get("access_token", "")
        if not token:
            raise ValueError("Google OAuth token exchange did not return an access_token.")
        return token


def classify_agency_response(subject: str, body_or_snippet: str) -> str:
    """Classify an incoming agency email reply to tailor the prepared response draft."""
    text = f"{subject} {body_or_snippet}".lower()
    if any(k in text for k in ("approved", "check issued", "payment issued", "direct deposit", "disbursed", "paid")):
        return "CLAIM_APPROVED_PAYMENT"
    if any(k in text for k in ("notary", "notarized", "notarization", "medallion")):
        return "NOTARIZATION_REQUIRED"
    if any(k in text for k in ("previous address", "proof of address", "utility bill", "residence", "residency")):
        return "ADDRESS_VERIFICATION_REQUIRED"
    if any(k in text for k in ("additional documentation", "missing document", "please provide", "copy of", "social security", "driver", "w-9", "affidavit")):
        return "ADDITIONAL_DOCUMENTS_REQUESTED"
    if any(k in text for k in ("denied", "rejected", "unable to verify", "insufficient")):
        return "CLARIFICATION_OR_APPEAL_NEEDED"
    return "GENERAL_STATUS_UPDATE"


def _build_mime_message(
    to_email: str,
    from_email: str,
    subject: str,
    body_text: str,
    attachments: list[tuple[str, str, bytes]],
    in_reply_to: str = "",
) -> bytes:
    """Assemble an RFC 2822 MIME message with binary PDF/document attachments strictly in RAM."""
    msg = MIMEMultipart()
    msg["To"] = to_email
    if from_email:
        msg["From"] = from_email
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    msg.attach(MIMEText(body_text, "plain", "utf-8"))

    for filename, mime_type, content_bytes in attachments:
        maintype, _, subtype = (mime_type or "application/octet-stream").partition("/")
        part = MIMEBase(maintype, subtype or "octet-stream")
        part.set_payload(content_bytes)
        email.encoders.encode_base64(part)
        part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
        msg.attach(part)

    return msg.as_bytes()


class GmailClaimSyncService:
    """
    Manages Gmail connection, claim draft preparation, human-in-the-loop sending,
    inbox reply polling, automated prepared replies, and follow-up alarms.
    Zero open ports | Zero local DB.
    """

    def __init__(self) -> None:
        self._access_token: str = ""
        self._user_email: str = ""
        self.pending_approvals: dict[str, PendingEmailApproval] = {}
        self.alarms: dict[str, ResponseAlarm] = {}
        self.detected_responses: list[IncomingAgencyResponse] = []

    @property
    def is_connected(self) -> bool:
        return bool(self._access_token.strip())

    @property
    def connected_email(self) -> str:
        return self._user_email

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def connect_with_access_token(self, access_token: str) -> str:
        """
        Validate a Google OAuth 2.0 access token against Gmail's real `/profile`
        endpoint (outbound HTTPS only, zero open ports).
        """
        token = access_token.strip()
        if not token:
            raise ValueError("Gmail OAuth access token cannot be empty.")
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(
                f"{GMAIL_API_BASE}/profile",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Gmail API authentication failed (HTTP {resp.status_code}): {resp.text[:240]}")
            email_addr = resp.json().get("emailAddress", "")
        self._access_token = token
        self._user_email = email_addr
        return email_addr

    def prepare_claim_submission_draft(
        self,
        claim: ClaimRecord,
        profile: ClaimantProfile,
        vault: EphemeralDocumentVault,
        override_to_email: str = "",
        alarm_days: int = 14,
        sync_to_gmail_drafts: bool = True,
        create_calendar_alarm: bool = True,
    ) -> tuple[PendingEmailApproval, ResponseAlarm]:
        """
        Auto-fill the claim affidavit PDF, attach all matching uploaded documents
        from RAM, create a Gmail Draft (if connected), and arm a response alarm.
        NEVER auto-sends — always stays in PENDING_HUMAN_APPROVAL until approved!
        """
        to_email = (override_to_email or claim.agency_email or "").strip()
        if not to_email:
            to_email = "agency-claims-address-required@example.invalid"

        matched_prev, match_reason = profile.match_previous_address_for_claim(claim)
        attached_docs, missing_docs = vault.check_claim_readiness(claim)
        pdf_bytes, pdf_name = generate_claim_affidavit_pdf_bytes(claim, profile, vault)

        attachments: list[tuple[str, str, bytes]] = [(pdf_name, "application/pdf", pdf_bytes)]
        for doc in attached_docs:
            attachments.append((doc.filename, doc.mime_type, bytes(doc.content)))

        subject = (
            f"Unclaimed Property Claim Submission — {claim.owner_name_normalized} "
            f"[Ref: {claim.property_id} | {claim.jurisdiction}]"
        )
        body_lines = [
            f"To the Unclaimed Property / Claims Office ({claim.source_name}),",
            "",
            f"I am submitting a formal unclaimed property claim for Property / Reference ID: {claim.property_id}.",
            "",
            "CLAIM SUMMARY:",
            f"  - Listing Title: {claim.listing_title}",
            f"  - Claim Amount: {claim.valuation.format_display_line()}",
            f"  - Holder Name: {claim.holder_name}",
            f"  - Exact Source Evidence URL: {claim.evidence_url}",
            "",
            "CLAIMANT DETAILS (AUTO-FILLED):",
            f"  - Legal Name: {profile.full_legal_name or claim.owner_name_normalized}",
            f"  - Current Mailing Address: {profile.current_address_formatted or '(Provide in Setup Wizard)'}",
            f"  - Matched Previous Address for This Claim: {matched_prev.formatted_one_line() if matched_prev else 'N/A'} ({match_reason})",
            f"  - Phone: {profile.phone or 'N/A'}",
            f"  - Email: {profile.email or self._user_email or 'N/A'}",
            "",
            f"ATTACHED DOCUMENTS ({len(attachments)}):",
        ]
        for fname, _, _ in attachments:
            body_lines.append(f"  - {fname}")
        if missing_docs:
            body_lines.extend(
                [
                    "",
                    "NOTE — MISSING REQUESTED DOCUMENTS (Upload in Document Vault before approving):",
                    *[f"  * {m}" for m in missing_docs],
                ]
            )
        body_lines.extend(
            [
                "",
                "Please reply directly to this email thread with claim confirmation or any additional",
                "verification instructions required to release these funds.",
                "",
                "Sincerely,",
                profile.full_legal_name or claim.owner_name_normalized,
            ]
        )
        body_text = "\n".join(body_lines)
        raw_mime = _build_mime_message(
            to_email=to_email,
            from_email=self._user_email or profile.email,
            subject=subject,
            body_text=body_text,
            attachments=attachments,
        )

        approval = PendingEmailApproval(
            approval_id=f"APR-{uuid.uuid4().hex[:8].upper()}",
            claim_record_id=claim.record_id,
            property_id=claim.property_id,
            email_kind="INITIAL_CLAIM",
            to_email=to_email,
            subject=subject,
            body_text=body_text,
            attachment_names=[a[0] for a in attachments],
            raw_mime_bytes=raw_mime,
            status="PENDING_HUMAN_APPROVAL",
        )

        # Save real Gmail Draft in the user's Gmail account (NOT sent yet!)
        if sync_to_gmail_drafts and self.is_connected:
            raw_b64 = base64.urlsafe_b64encode(raw_mime).decode("ascii")
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    f"{GMAIL_API_BASE}/drafts",
                    headers=self._headers(),
                    json={"message": {"raw": raw_b64}},
                )
                resp.raise_for_status()
                data = resp.json()
                approval.gmail_draft_id = data.get("id", "")
                approval.gmail_thread_id = (data.get("message") or {}).get("threadId", "")

        self.pending_approvals[approval.approval_id] = approval

        # Arm response follow-up alarm (and sync to Google Calendar if connected)
        trigger_dt = datetime.now(timezone.utc) + timedelta(days=max(1, alarm_days))
        alarm = ResponseAlarm(
            alarm_id=f"ALM-{uuid.uuid4().hex[:8].upper()}",
            claim_record_id=claim.record_id,
            property_id=claim.property_id,
            source_name=claim.source_name,
            trigger_at=trigger_dt,
            reason=f"Check Gmail for response on claim {claim.property_id} ({claim.valuation.format_display_line()})",
            gmail_thread_id=approval.gmail_thread_id,
        )
        if create_calendar_alarm and self.is_connected:
            alarm.calendar_event_id = self._try_create_calendar_alarm(alarm, claim)
        self.alarms[alarm.alarm_id] = alarm

        # Advance per-claim progress bar to 50% (Draft Staged)
        if approval.gmail_thread_id:
            claim.gmail_thread_id = approval.gmail_thread_id
        if claim.progress_percent < 50:
            claim.advance_progress(
                ClaimProgressStage.DRAFT_STAGED,
                f"Auto-filled PDF + {len(attachments)} attachment(s) staged for human approval ({approval.approval_id}).",
            )

        return approval, alarm

    def send_approved_email(
        self,
        approval_id: str,
        human_confirmed: bool,
        claim: Optional[ClaimRecord] = None,
    ) -> PendingEmailApproval:
        """
        STRICT HUMAN-IN-THE-LOOP SEND GATE.
        Will NEVER transmit an email unless `human_confirmed=True` is explicitly
        passed by a human confirmation action in the UI.
        """
        if not human_confirmed:
            raise PermissionError(
                "Human-in-the-loop approval is MANDATORY. Automated sending without explicit human confirmation is blocked."
            )
        approval = self.pending_approvals.get(approval_id)
        if not approval:
            raise KeyError(f"Unknown approval item: {approval_id}")
        if approval.status == "SENT":
            return approval
        if not self.is_connected:
            raise RuntimeError("Connect Gmail with your OAuth 2.0 access token before sending approved drafts.")
        if approval.to_email.endswith(".invalid") or "@" not in approval.to_email:
            raise ValueError(f"Set a valid recipient agency email address before sending (currently: {approval.to_email}).")

        with httpx.Client(timeout=20.0) as client:
            if approval.gmail_draft_id:
                resp = client.post(
                    f"{GMAIL_API_BASE}/drafts/send",
                    headers=self._headers(),
                    json={"id": approval.gmail_draft_id},
                )
            else:
                raw_b64 = base64.urlsafe_b64encode(approval.raw_mime_bytes).decode("ascii")
                payload: dict[str, str] = {"raw": raw_b64}
                if approval.gmail_thread_id:
                    payload["threadId"] = approval.gmail_thread_id
                resp = client.post(
                    f"{GMAIL_API_BASE}/messages/send",
                    headers=self._headers(),
                    json=payload,
                )
            resp.raise_for_status()
            sent_data = resp.json()

        approval.gmail_sent_message_id = sent_data.get("id", "")
        approval.gmail_thread_id = sent_data.get("threadId", approval.gmail_thread_id)
        approval.status = "SENT"
        approval.sent_at = datetime.now(timezone.utc)

        if claim is not None:
            claim.gmail_thread_id = approval.gmail_thread_id or claim.gmail_thread_id
            if claim.progress_percent < 65:
                claim.advance_progress(
                    ClaimProgressStage.SUBMITTED,
                    f"Human-approved email sent via Gmail (Msg ID: {approval.gmail_sent_message_id}). Daily response check active.",
                )
        return approval

    def reject_pending_email(self, approval_id: str) -> None:
        """Cancel/reject a pending draft without sending."""
        approval = self.pending_approvals.get(approval_id)
        if approval and approval.status == "PENDING_HUMAN_APPROVAL":
            approval.status = "REJECTED"

    def poll_gmail_for_responses(
        self,
        claims_by_property_id: dict[str, ClaimRecord],
        profile: ClaimantProfile,
        vault: EphemeralDocumentVault,
    ) -> tuple[list[IncomingAgencyResponse], list[PendingEmailApproval]]:
        """
        Poll Gmail inbox for agency replies referencing tracked Property IDs or
        claim threads. For every real incoming reply:
        1. Triggers an immediate Response Alarm.
        2. Classifies the agency request and automatically advances the claim's
           progress bar (80% Response Received or 90% Approved/Payment Issued).
        3. Prepares a tailored Automated Response Draft locked behind
           Human-in-the-Loop approval (never auto-sent!).
        """
        if not self.is_connected:
            raise RuntimeError("Gmail is not connected. Connect with OAuth 2.0 access token first.")

        new_responses: list[IncomingAgencyResponse] = []
        prepared_replies: list[PendingEmailApproval] = []
        seen_ids = {r.gmail_message_id for r in self.detected_responses}
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        with httpx.Client(timeout=20.0) as client:
            for prop_id, claim in claims_by_property_id.items():
                claim.last_checked_iso = now_iso
                query_str = f'"{prop_id}" -from:me'
                list_resp = client.get(
                    f"{GMAIL_API_BASE}/messages",
                    headers=self._headers(),
                    params={"q": query_str, "maxResults": "10"},
                )
                if list_resp.status_code != 200:
                    continue
                for msg_stub in list_resp.json().get("messages", []):
                    msg_id = msg_stub.get("id", "")
                    if not msg_id or msg_id in seen_ids:
                        continue
                    detail_resp = client.get(
                        f"{GMAIL_API_BASE}/messages/{msg_id}",
                        headers=self._headers(),
                        params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date", "Message-ID"]},
                    )
                    if detail_resp.status_code != 200:
                        continue
                    md = detail_resp.json()
                    headers_map = {
                        h["name"].lower(): h["value"]
                        for h in (md.get("payload") or {}).get("headers", [])
                        if "name" in h and "value" in h
                    }
                    sender = headers_map.get("from", "Unknown Agency")
                    subject = headers_map.get("subject", f"Re: Claim {prop_id}")
                    date_hdr = headers_map.get("date", "")
                    snippet = md.get("snippet", "")
                    thread_id = md.get("threadId", "")
                    rfc_msg_id = headers_map.get("message-id", "")

                    classification = classify_agency_response(subject, snippet)
                    inc = IncomingAgencyResponse(
                        gmail_message_id=msg_id,
                        gmail_thread_id=thread_id,
                        sender=sender,
                        subject=subject,
                        snippet=snippet,
                        received_at=date_hdr,
                        classification=classification,
                        matched_property_id=prop_id,
                    )
                    self.detected_responses.append(inc)
                    new_responses.append(inc)
                    seen_ids.add(msg_id)

                    # Automatically advance per-claim progress bar from agency response
                    if thread_id:
                        claim.gmail_thread_id = thread_id
                    if classification == "CLAIM_APPROVED_PAYMENT":
                        claim.advance_progress(
                            ClaimProgressStage.APPROVED_PAYMENT,
                            f"Agency approval/payment email detected from {sender}: {subject}",
                        )
                    elif claim.progress_percent < 90:
                        claim.advance_progress(
                            ClaimProgressStage.RESPONSE_RECEIVED,
                            f"Agency response ({classification}) from {sender}: {subject}",
                        )

                    # Trigger immediate response alarm
                    imm_alarm = ResponseAlarm(
                        alarm_id=f"ALM-REPLY-{uuid.uuid4().hex[:6].upper()}",
                        claim_record_id=claim.record_id,
                        property_id=prop_id,
                        source_name=claim.source_name,
                        trigger_at=datetime.now(timezone.utc),
                        reason=f"AGENCY RESPONSE RECEIVED ({classification}) from {sender}",
                        status="TRIGGERED_RESPONSE_RECEIVED",
                        gmail_thread_id=thread_id,
                    )
                    self.alarms[imm_alarm.alarm_id] = imm_alarm

                    # Automatically prepare reply draft (LOCKED behind human approval!)
                    reply_approval = self.prepare_automated_reply_draft(
                        incoming=inc,
                        claim=claim,
                        profile=profile,
                        vault=vault,
                        in_reply_to=rfc_msg_id,
                        sync_to_gmail_drafts=True,
                    )
                    prepared_replies.append(reply_approval)

        return new_responses, prepared_replies

    def prepare_automated_reply_draft(
        self,
        incoming: IncomingAgencyResponse,
        claim: ClaimRecord,
        profile: ClaimantProfile,
        vault: EphemeralDocumentVault,
        in_reply_to: str = "",
        sync_to_gmail_drafts: bool = True,
    ) -> PendingEmailApproval:
        """
        Generate a tailored prepared response to an incoming agency message.
        Always created in PENDING_HUMAN_APPROVAL state — NEVER sent automatically!
        """
        matched_prev, _ = profile.match_previous_address_for_claim(claim)
        attached_docs, _ = vault.check_claim_readiness(claim)
        attachments: list[tuple[str, str, bytes]] = []

        cls = incoming.classification
        if cls == "ADDRESS_VERIFICATION_REQUIRED":
            reply_focus = (
                f"In response to your address verification request for Claim {claim.property_id}, "
                f"my verified previous address associated with this record is:\n"
                f"  {matched_prev.formatted_one_line() if matched_prev else '(Update in Setup Wizard)'}\n"
                f"My current mailing address is:\n  {profile.current_address_formatted}\n"
                "I have attached my supporting proof-of-address and identification documents."
            )
            for doc in attached_docs:
                attachments.append((doc.filename, doc.mime_type, bytes(doc.content)))
        elif cls == "NOTARIZATION_REQUIRED":
            pdf_bytes, pdf_name = generate_claim_affidavit_pdf_bytes(claim, profile, vault)
            attachments.append((pdf_name, "application/pdf", pdf_bytes))
            reply_focus = (
                f"Thank you for notifying me that Claim {claim.property_id} requires notarization. "
                "I have prepared the updated Claimant Affidavit with Notary Acknowledgment block "
                "and will execute notarization and return the notarized copy promptly."
            )
        elif cls == "ADDITIONAL_DOCUMENTS_REQUESTED":
            pdf_bytes, pdf_name = generate_claim_affidavit_pdf_bytes(claim, profile, vault)
            attachments.append((pdf_name, "application/pdf", pdf_bytes))
            for doc in attached_docs:
                attachments.append((doc.filename, doc.mime_type, bytes(doc.content)))
            reply_focus = (
                f"Thank you for reviewing Claim {claim.property_id}. Please find attached the "
                "updated auto-filled Claimant Affidavit along with my requested verification documents."
            )
        elif cls == "CLAIM_APPROVED_PAYMENT":
            reply_focus = (
                f"Thank you for confirming approval/payment for Claim {claim.property_id}. "
                f"Please confirm that payment is being directed to my current address: {profile.current_address_formatted}."
            )
        else:
            reply_focus = (
                f"Thank you for the update regarding Claim {claim.property_id} ({claim.listing_title}). "
                "Please let me know if any additional documentation is needed to finalize disbursement."
            )

        body = (
            f"Hello,\n\n{reply_focus}\n\n"
            f"Reference ID: {claim.property_id}\n"
            f"Claimant: {profile.full_legal_name or claim.owner_name_normalized}\n"
            f"Phone: {profile.phone or 'N/A'}\n\n"
            "Sincerely,\n"
            f"{profile.full_legal_name or claim.owner_name_normalized}"
        )
        reply_subj = incoming.subject if incoming.subject.lower().startswith("re:") else f"Re: {incoming.subject}"
        raw_mime = _build_mime_message(
            to_email=incoming.sender,
            from_email=self._user_email or profile.email,
            subject=reply_subj,
            body_text=body,
            attachments=attachments,
            in_reply_to=in_reply_to,
        )

        approval = PendingEmailApproval(
            approval_id=f"REPLY-{uuid.uuid4().hex[:8].upper()}",
            claim_record_id=claim.record_id,
            property_id=claim.property_id,
            email_kind="PREPARED_AUTO_REPLY",
            to_email=incoming.sender,
            subject=reply_subj,
            body_text=body,
            attachment_names=[a[0] for a in attachments],
            raw_mime_bytes=raw_mime,
            gmail_thread_id=incoming.gmail_thread_id,
            status="PENDING_HUMAN_APPROVAL",
            response_classification=cls,
        )

        if sync_to_gmail_drafts and self.is_connected:
            raw_b64 = base64.urlsafe_b64encode(raw_mime).decode("ascii")
            msg_obj: dict[str, str] = {"raw": raw_b64}
            if incoming.gmail_thread_id:
                msg_obj["threadId"] = incoming.gmail_thread_id
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    f"{GMAIL_API_BASE}/drafts",
                    headers=self._headers(),
                    json={"message": msg_obj},
                )
                if resp.status_code == 200:
                    approval.gmail_draft_id = resp.json().get("id", "")

        self.pending_approvals[approval.approval_id] = approval
        return approval

    def _try_create_calendar_alarm(self, alarm: ResponseAlarm, claim: ClaimRecord) -> str:
        """Optionally persist a follow-up alarm in Google Calendar (zero local DB)."""
        start_iso = alarm.trigger_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (alarm.trigger_at + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        event_body = {
            "summary": f"Unclaimed Property Response Alarm: {claim.property_id} ({claim.valuation.format_display_line()})",
            "description": (
                f"{alarm.reason}\n"
                f"Source: {claim.source_name}\n"
                f"Evidence URL: {claim.evidence_url}\n"
                f"Gmail Thread ID: {alarm.gmail_thread_id or 'Draft pending send'}"
            ),
            "start": {"dateTime": start_iso},
            "end": {"dateTime": end_iso},
            "reminders": {
                "useDefault": False,
                "overrides": [
                    {"method": "popup", "minutes": 0},
                    {"method": "email", "minutes": 60},
                ],
            },
        }
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    f"{CALENDAR_API_BASE}/events",
                    headers=self._headers(),
                    json=event_body,
                )
                if resp.status_code in (200, 201):
                    return resp.json().get("id", "")
        except Exception:
            pass
        return ""

    def wipe_all(self) -> None:
        """Clear OAuth tokens and all in-memory queues (nothing saved locally)."""
        self._access_token = ""
        self._user_email = ""
        self.pending_approvals.clear()
        self.alarms.clear()
        self.detected_responses.clear()
