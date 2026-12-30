"""
Embedded In-App Official Portal Verification Queue (PyQt6 + QWebEngineView).

Design guarantees:
- ZERO external Chrome/Firefox browser windows popping up: each official portal
  renders directly inside this single native desktop application window.
- ZERO CAPTCHA bypass, ZERO stealth/evasion scripts, ZERO auto-clicking CAPTCHAs:
  the user verifies every CAPTCHA / human check themselves in real time on the
  genuine official domain inside the embedded WebView.
- AUTOMATIC FORM PRE-FILL: when each official portal loads inside the embedded
  WebView, First Name, Last Name, and "Search All States" are automatically
  pre-filled into the portal's text inputs (dispatching native Angular/React/DOM
  input events) so the ONLY thing the user has to do is verify human / CAPTCHA
  and run the search.
- ONE-CLICK VISIBLE RESULT CAPTURE WITH STATE FILTERING: after the user completes
  verification and results appear on screen, clicking "Capture Page Results & Next"
  parses the visible rendered table, enforces strict exact First + Last Name
  matching (allowing optional middle name/initial + character wrap), filters by
  the application's selected US states, preserves exact Decimal dollar amounts
  with zero dollar filtering, and saves all matches directly into the user's
  named local profile & Tab 6 Claim Progress bars.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from .difficulty import grade_claim_difficulty
from .gmail_sync import GmailClaimSyncService
from .importer import import_verified_record
from .matching import ValidatedNameQuery, match_owner_name, validate_name_input
from .models import ClaimRecord, SourceAccessMode, SourceDefinition
from .money import parse_and_valuate_amount
from .profiles import LocalProfileManager
from .registry import ALL_SOURCES, SOURCE_BY_ID, STATE_BY_CODE
from .vault import EphemeralSessionStore


# States that do NOT fully participate in MissingMoney.com and should be checked directly
NON_MISSINGMONEY_STATES: frozenset[str] = frozenset({"CA", "NY", "DE", "GA", "HI"})


@dataclass(frozen=True)
class QueuePortalItem:
    """One official portal awaiting real-time human verification in the embedded queue."""

    source_id: str
    title: str
    url: str
    scope_badge: str
    hint: str


def build_verification_queue(
    selected_sources: list[SourceDefinition],
    use_missingmoney_shortcut: bool = True,
) -> list[QueuePortalItem]:
    """
    Build an ordered, deduplicated in-app verification queue:
    1. MissingMoney.com first (covers ~45 participating states in 1 human verification)
       whenever any participating US state is selected.
    2. Non-participating selected states (CA, NY, DE, GA, HI) directly.
    3. Selected official federal / global portals that require human verification
       (excluding private non-database custodians that have no search portal).
    """
    queue: list[QueuePortalItem] = []
    selected_states = [s for s in selected_sources if s.scope == "STATE" and s.state_code]
    participating_states = [s for s in selected_states if s.state_code not in NON_MISSINGMONEY_STATES]
    direct_only_states = [s for s in selected_states if s.state_code in NON_MISSINGMONEY_STATES]

    if use_missingmoney_shortcut and participating_states:
        codes_preview = ", ".join(s.state_code for s in participating_states[:8] if s.state_code)
        more = f" +{len(participating_states) - 8} more" if len(participating_states) > 8 else ""
        queue.append(
            QueuePortalItem(
                source_id="MISSINGMONEY-HUB",
                title=f"MissingMoney.com — Official NAUPA Hub ({len(participating_states)} States in 1 Search)",
                url="https://missingmoney.com/app/claim-search",
                scope_badge="MULTI-STATE (1 CAPTCHA)",
                hint=f"Pre-filled for All States; app filters captured results to your {len(selected_states)} selected state(s) ({codes_preview}{more}).",
            )
        )
        for st in direct_only_states:
            queue.append(
                QueuePortalItem(
                    source_id=st.source_id,
                    title=st.name,
                    url=st.search_url_template or st.official_url,
                    scope_badge=f"STATE — {st.state_code}",
                    hint=f"Direct state portal (not covered by MissingMoney). {st.disclosure_policy}",
                )
            )
    else:
        for st in selected_states:
            queue.append(
                QueuePortalItem(
                    source_id=st.source_id,
                    title=st.name,
                    url=st.search_url_template or st.official_url,
                    scope_badge=f"STATE — {st.state_code}",
                    hint=st.disclosure_policy or "Official state unclaimed property portal.",
                )
            )

    # Add selected non-state official portals that actually have a web search portal
    for src in selected_sources:
        if src.scope == "STATE":
            continue
        if src.access_mode == SourceAccessMode.PRIVATE_CUSTODIAN_INQUIRY:
            continue
        # Skip paths already fully searched live without CAPTCHA (US Copyright API, SEC)
        if src.source_id in ("PATH-14", "PATH-45"):
            continue
        queue.append(
            QueuePortalItem(
                source_id=src.source_id,
                title=src.name,
                url=src.search_url_template or src.official_url,
                scope_badge=src.scope,
                hint=src.disclosure_policy or src.description,
            )
        )

    return queue


def build_form_prefill_js(first_name: str, last_name: str) -> str:
    """
    Build safe client-side JavaScript to pre-fill ONLY First Name, Last Name,
    and 'All States' search controls on the loaded official portal (Angular /
    React / standard HTML forms). NEVER touches, clicks, or interacts with any
    CAPTCHA, Turnstile, reCAPTCHA, or submit button.
    """
    fn_json = json.dumps(first_name)
    ln_json = json.dumps(last_name)
    full_json = json.dumps(f"{first_name} {last_name}")
    return f"""
(function() {{
  const FIRST = {fn_json};
  const LAST = {ln_json};
  const FULL = {full_json};

  function setNativeValue(el, value) {{
    if (!el || el.disabled || el.readOnly) return false;
    const proto = el.tagName === 'TEXTAREA'
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) {{
      setter.call(el, value);
    }} else {{
      el.value = value;
    }}
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
    return true;
  }}

  function describeInput(el) {{
    let lblText = '';
    if (el.id) {{
      const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (lbl) lblText = lbl.innerText || '';
    }}
    if (!lblText && el.closest('label')) {{
      lblText = el.closest('label').innerText || '';
    }}
    const attrs = [
      el.name || '',
      el.id || '',
      el.placeholder || '',
      el.getAttribute('aria-label') || '',
      el.getAttribute('formcontrolname') || '',
      el.getAttribute('data-testid') || '',
      lblText
    ].join(' ').toLowerCase();
    return attrs;
  }}

  let filledFirst = false;
  let filledLast = false;
  let filledFull = false;

  const inputs = Array.from(document.querySelectorAll('input[type="text"], input[type="search"], input:not([type])'));
  for (const el of inputs) {{
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) continue;
    const desc = describeInput(el);
    // Never touch captcha/code/city/zip/ssn/email inputs
    if (/(captcha|turnstile|recaptcha|city|zip|postal|ssn|social|email|phone|case|property.?id)/.test(desc)) continue;

    if (!filledLast && /(last.?name|lastname|last or business|surname|family.?name|l_name|f_name|creditor.?last)/.test(desc)) {{
      if (setNativeValue(el, LAST)) filledLast = true;
      continue;
    }}
    if (!filledFirst && /(first.?name|firstname|given.?name|forename|f_first|creditor.?first)/.test(desc)) {{
      if (setNativeValue(el, FIRST)) filledFirst = true;
      continue;
    }}
  }}

  // Fallback for single-field owner/creditor name inputs (e.g. FDIC / U.S. Courts UCF)
  if (!filledFirst && !filledLast) {{
    for (const el of inputs) {{
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) continue;
      const desc = describeInput(el);
      if (/(captcha|turnstile|recaptcha|city|zip|postal|ssn|email|phone|case|property.?id)/.test(desc)) continue;
      if (/(owner|payee|creditor|claimant|full.?name|search.?name|^\\s*name\\s*$)/.test(desc)) {{
        if (setNativeValue(el, FULL)) {{ filledFull = true; break; }}
      }}
    }}
  }}

  // Ensure State/Province dropdown selects "All States" when available
  let selectedAllStates = false;
  const selects = Array.from(document.querySelectorAll('select'));
  for (const sel of selects) {{
    const desc = describeInput(sel);
    if (!/(state|province|jurisdiction)/.test(desc)) continue;
    const opts = Array.from(sel.options);
    const allOpt = opts.find(o => /all\\s*states|all\\s*jurisdictions|^\\s*all\\s*$/i.test(o.text || o.value || ''));
    if (allOpt) {{
      sel.value = allOpt.value;
      sel.dispatchEvent(new Event('change', {{ bubbles: true }}));
      selectedAllStates = true;
    }}
  }}

  return JSON.stringify({{
    filledFirst: filledFirst,
    filledLast: filledLast,
    filledFull: filledFull,
    selectedAllStates: selectedAllStates
  }});
}})();
"""


EXTRACT_VISIBLE_TABLE_JS = """
(function() {
  const extracted = [];

  // 1. Standard HTML tables
  const tables = Array.from(document.querySelectorAll('table'));
  for (const tbl of tables) {
    const headers = Array.from(tbl.querySelectorAll('thead th, tr:first-child th')).map(
      th => (th.innerText || '').trim().toLowerCase()
    );
    const rows = Array.from(tbl.querySelectorAll('tbody tr, tr')).filter(
      tr => tr.querySelectorAll('td').length >= 2
    );
    for (const tr of rows) {
      const cells = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
      if (cells.length < 2) continue;
      const obj = { _cells: cells, _headers: headers };
      cells.forEach((val, idx) => {
        const h = headers[idx] || ('col_' + idx);
        obj[h] = val;
      });
      // Capture any direct row hyperlink
      const link = tr.querySelector('a[href]');
      if (link && link.href) obj._row_url = link.href;
      extracted.push(obj);
    }
  }

  // 2. Card / grid / Angular mat-row or role="row" fallback (MissingMoney / Kelmar SPAs)
  if (extracted.length === 0) {
    const headerCells = Array.from(document.querySelectorAll('[role="columnheader"], mat-header-cell')).map(
      h => (h.innerText || '').trim().toLowerCase()
    );
    const ariaRows = Array.from(document.querySelectorAll('[role="row"], mat-row')).filter(
      r => r.querySelectorAll('[role="cell"], [role="gridcell"], mat-cell').length >= 2
    );
    for (const r of ariaRows) {
      const cells = Array.from(r.querySelectorAll('[role="cell"], [role="gridcell"], mat-cell')).map(
        c => (c.innerText || '').trim()
      );
      const obj = { _cells: cells, _headers: headerCells };
      cells.forEach((val, idx) => {
        const h = headerCells[idx] || ('col_' + idx);
        obj[h] = val;
      });
      const link = r.querySelector('a[href]');
      if (link && link.href) obj._row_url = link.href;
      extracted.push(obj);
    }
  }

  return JSON.stringify({
    page_url: window.location.href,
    page_title: document.title || '',
    rows: extracted.slice(0, 1000)
  });
})();
"""


_US_STATE_CODE_SET: frozenset[str] = frozenset(STATE_BY_CODE.keys())
_STATE_NAME_TO_CODE: dict[str, str] = {
    s.name.replace(" Unclaimed Property", "").split("(")[0].strip().upper(): s.state_code
    for s in ALL_SOURCES
    if s.scope == "STATE" and s.state_code
}


def _extract_state_code_from_text(text: str) -> str:
    """Detect a 2-letter US state code or full state name inside a table cell."""
    if not text:
        return ""
    up = text.strip().upper()
    if up in _US_STATE_CODE_SET:
        return up
    # Look for ", TX " or " TX 78701" or standalone 2-letter state token at end
    m = re.search(r"(?:^|[,\s])([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?|\s*$)", up)
    if m and m.group(1) in _US_STATE_CODE_SET:
        return m.group(1)
    for full_name, code in _STATE_NAME_TO_CODE.items():
        if full_name and full_name in up:
            return code
    return ""


def parse_captured_visible_rows(
    query: ValidatedNameQuery,
    portal_item: QueuePortalItem,
    page_url: str,
    raw_rows: list[dict[str, Any]],
    allowed_state_codes: Optional[set[str]] = None,
) -> tuple[list[ClaimRecord], int, int]:
    """
    Parse rows captured from the user's verified visible WebView page:
    - Enforces strict exact First + Last Name matching (with optional middle
      name/initial up to 3 tokens + character wrap).
    - Filters by `allowed_state_codes` when provided (so searching "All States"
      on MissingMoney shows ONLY the states selected in the application!).
    - Zero dollar-amount filtering (keeps every exact match down to $0.01).

    Returns (accepted_records, rejected_name_count, filtered_out_state_count).
    """
    accepted: list[ClaimRecord] = []
    rejected_name = 0
    filtered_state = 0

    for idx, row in enumerate(raw_rows, start=1):
        if not isinstance(row, dict):
            continue
        cells: list[str] = [str(c or "").strip() for c in row.get("_cells", [])]
        # Build header-keyed lookup
        kv: dict[str, str] = {
            str(k).lower(): str(v or "").strip()
            for k, v in row.items()
            if not str(k).startswith("_")
        }

        # Identify candidate owner name
        owner_candidate = ""
        for k, v in kv.items():
            if any(tok in k for tok in ("owner", "name", "payee", "claimant", "creditor")) and "holder" not in k and "co-owner" not in k:
                if v:
                    owner_candidate = v
                    break
        if not owner_candidate:
            # Scan cells for any cell matching exact First + Last Name
            for cell in cells:
                if match_owner_name(query, candidate_full_name=cell).matched:
                    owner_candidate = cell
                    break

        match_res = match_owner_name(query, candidate_full_name=owner_candidate)
        if not match_res.matched:
            rejected_name += 1
            continue

        # Identify reported state (used for application state-selection filtering)
        row_state = ""
        for k, v in kv.items():
            if "state" in k or "jurisdiction" in k or "province" in k:
                code = _extract_state_code_from_text(v)
                if code:
                    row_state = code
                    break
        if not row_state:
            for k, v in kv.items():
                if "address" in k or "city" in k or "location" in k:
                    code = _extract_state_code_from_text(v)
                    if code:
                        row_state = code
                        break
        if not row_state and portal_item.source_id.startswith("STATE-"):
            row_state = portal_item.source_id.replace("STATE-", "")

        # Enforce the application's state selection filter on multi-state / state results!
        if allowed_state_codes is not None and row_state and row_state not in allowed_state_codes:
            filtered_state += 1
            continue

        # Extract dollar amount / bracket
        raw_amount = ""
        for k, v in kv.items():
            if any(tok in k for tok in ("amount", "value", "balance", "dollar")):
                raw_amount = v
                break
        if not raw_amount:
            for cell in cells:
                if "$" in cell or re.search(r"\b(?:over|under)\s+\$?\d", cell, flags=re.I):
                    raw_amount = cell
                    break

        holder = ""
        for k, v in kv.items():
            if any(tok in k for tok in ("holder", "reported by", "company", "institution", "business")):
                holder = v
                break

        prop_type = ""
        for k, v in kv.items():
            if any(tok in k for tok in ("type", "indicator", "description", "property")):
                if "id" not in k and v and v != owner_candidate:
                    prop_type = v
                    break

        prop_id = ""
        for k, v in kv.items():
            if any(tok in k for tok in ("property id", "property_id", "claim id", "id", "reference", "case")):
                if v:
                    prop_id = v
                    break
        if not prop_id:
            prop_id = f"{portal_item.source_id}-{idx}-{uuid.uuid4().hex[:4].upper()}"

        address = next((v for k, v in kv.items() if "address" in k and v), "")
        city = next((v for k, v in kv.items() if "city" in k and v), "")
        zip_code = next((v for k, v in kv.items() if "zip" in k or "postal" in k and v), "")

        # Map back to exact state SourceDefinition when captured from MissingMoney.com
        resolved_src = (
            STATE_BY_CODE.get(row_state)
            if (portal_item.source_id == "MISSINGMONEY-HUB" and row_state in STATE_BY_CODE)
            else SOURCE_BY_ID.get(portal_item.source_id)
        )
        src_id = resolved_src.source_id if resolved_src else portal_item.source_id
        src_name = resolved_src.name if resolved_src else portal_item.title
        cat_key = resolved_src.amount_category if resolved_src else "general_unclaimed"
        req_docs = resolved_src.default_required_docs if resolved_src else ("drivers_license", "proof_of_address")
        agency_email = resolved_src.agency_email if resolved_src else ""

        valuation = parse_and_valuate_amount(raw_amount, category_key=cat_key, currency="USD")
        evidence_url = str(row.get("_row_url") or page_url or portal_item.url)
        jurisdiction = f"{row_state} — {src_name}" if row_state else src_name
        title = f"{holder or src_name} — {prop_type or 'Unclaimed Property'}"

        accepted.append(
            ClaimRecord(
                record_id=f"VERIFIED:{src_id}:{prop_id}",
                source_id=src_id,
                source_name=src_name,
                jurisdiction=jurisdiction,
                listing_title=title,
                valuation=valuation,
                evidence_url=evidence_url,
                owner_name_raw=owner_candidate,
                owner_name_normalized=match_res.normalized_candidate,
                matched_middle=match_res.matched_middle,
                holder_name=holder or src_name,
                property_type=prop_type or "Unclaimed Property",
                reported_address=address,
                reported_city=city,
                reported_state=row_state,
                reported_zip=zip_code,
                property_id=prop_id,
                difficulty=grade_claim_difficulty(req_docs),
                claim_channel=resolved_src.claim_channel if resolved_src else "ONLINE_PORTAL",
                agency_email=agency_email,
                source_verified_live=True,
                character_wrap_detected=match_res.unwrapped_character_wrap,
                notes=f"Captured after human verification in In-App Queue ({portal_item.title})",
            )
        )

    return accepted, rejected_name, filtered_state


def launch_embedded_queue_window(
    query: ValidatedNameQuery,
    queue_items: list[QueuePortalItem],
    profile_name: str = "",
    allowed_state_codes: Optional[set[str]] = None,
) -> int:
    """
    Launch the native PyQt6 + QWebEngineView In-App Verification Queue window.
    - Auto-pre-fills First Name, Last Name, and 'All States' on every portal load.
    - User ONLY verifies human / CAPTCHA and triggers search in the embedded pane.
    - Clicking 'Capture Results & Next' reads visible verified results, filters by
      exact name + selected states, saves them to the named profile, removes the
      completed portal, and floats the next portal to the top!
    """
    try:
        from PyQt6.QtCore import Qt, QTimer, QUrl
        from PyQt6.QtGui import QFont
        from PyQt6.QtWebEngineWidgets import QWebEngineView
        from PyQt6.QtWidgets import (
            QApplication,
            QDialog,
            QDialogButtonBox,
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QListWidget,
            QListWidgetItem,
            QMainWindow,
            QMessageBox,
            QPushButton,
            QSplitter,
            QVBoxLayout,
            QWidget,
        )
    except ImportError as exc:
        raise RuntimeError(
            "Embedded In-App WebView requires PyQt6 and PyQt6-WebEngine.\n"
            "Install them once inside your virtual environment:\n\n"
            "  .venv/bin/pip install PyQt6 PyQt6-WebEngine\n"
        ) from exc

    app = QApplication.instance() or QApplication(sys.argv)
    prefill_js = build_form_prefill_js(query.first_name, query.last_name)

    class LogClaimDialog(QDialog):
        def __init__(self, parent: QWidget, item: QueuePortalItem, current_url: str) -> None:
            super().__init__(parent)
            self.setWindowTitle(f"Save Verified Claim — {item.title}")
            self.setMinimumWidth(520)
            layout = QFormLayout(self)

            default_src_id = "STATE-CA" if item.source_id == "MISSINGMONEY-HUB" else item.source_id
            self.source_id_edit = QLineEdit(default_src_id)
            self.owner_edit = QLineEdit(query.display_name)
            self.title_edit = QLineEdit(f"{item.title} — Claim")
            self.amount_edit = QLineEdit("")
            self.amount_edit.setPlaceholderText("Exact amount (e.g. $142.50) or bracket (e.g. Over $100)")
            self.url_edit = QLineEdit(current_url or item.url)
            self.holder_edit = QLineEdit("")
            self.prop_id_edit = QLineEdit("")
            self.addr_edit = QLineEdit("")
            self.city_edit = QLineEdit("")
            self.state_edit = QLineEdit("")
            self.zip_edit = QLineEdit("")
            self.docs_edit = QLineEdit("drivers_license;proof_of_address")

            layout.addRow("Source ID (e.g. STATE-TX, PATH-06):", self.source_id_edit)
            layout.addRow("Owner Name Shown on Portal:", self.owner_edit)
            layout.addRow("Listing Title:", self.title_edit)
            layout.addRow("Dollar Amount / Bracket:", self.amount_edit)
            layout.addRow("Exact Source Evidence URL:", self.url_edit)
            layout.addRow("Holder / Institution:", self.holder_edit)
            layout.addRow("Property / Reference ID:", self.prop_id_edit)
            layout.addRow("Reported Street Address:", self.addr_edit)
            layout.addRow("Reported City:", self.city_edit)
            layout.addRow("Reported State (2-letter):", self.state_edit)
            layout.addRow("Reported ZIP:", self.zip_edit)
            layout.addRow("Required Docs (;-separated):", self.docs_edit)

            btns = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
            )
            btns.accepted.connect(self.accept)
            btns.rejected.connect(self.reject)
            layout.addRow(btns)

    class EmbeddedVerificationQueueWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle(
                f"In-App Verification Queue — {query.display_name} (Auto-Pre-Filled | Human CAPTCHA Only)"
            )
            self.resize(1280, 860)

            self.remaining: list[QueuePortalItem] = list(queue_items)
            self.verified_count = 0
            self.claims_logged = 0
            self.profile_mgr = LocalProfileManager()
            self.target_profile = profile_name.strip() or query.display_name

            root = QWidget()
            self.setCentralWidget(root)
            outer = QVBoxLayout(root)
            outer.setContentsMargins(8, 8, 8, 8)
            outer.setSpacing(6)

            # Top Action Bar
            top_bar = QHBoxLayout()
            self.status_lbl = QLabel("")
            self.status_lbl.setFont(QFont("Helvetica", 10, QFont.Weight.Bold))
            top_bar.addWidget(self.status_lbl, 1)

            btn_refill = QPushButton("Re-Fill Name & All States")
            btn_refill.clicked.connect(self._run_form_prefill)
            top_bar.addWidget(btn_refill)

            self.btn_capture_next = QPushButton("Capture Page Results → Next Portal")
            self.btn_capture_next.setStyleSheet("background-color:#2563EB;color:white;font-weight:bold;padding:6px 12px;")
            self.btn_capture_next.clicked.connect(lambda: self._capture_visible_results(advance=True))
            top_bar.addWidget(self.btn_capture_next)

            self.btn_manual_log = QPushButton("+ Manual Log")
            self.btn_manual_log.setStyleSheet("background-color:#0F766E;color:white;font-weight:bold;padding:6px 10px;")
            self.btn_manual_log.clicked.connect(lambda: self._log_claim(advance=False))
            top_bar.addWidget(self.btn_manual_log)

            self.btn_done_next = QPushButton("No Match / Done → Next Portal")
            self.btn_done_next.setStyleSheet("background-color:#047857;color:white;font-weight:bold;padding:6px 12px;")
            self.btn_done_next.clicked.connect(self._advance_queue)
            top_bar.addWidget(self.btn_done_next)

            outer.addLayout(top_bar)

            # Hint / Pre-Fill Status Strip
            self.hint_lbl = QLabel("")
            self.hint_lbl.setStyleSheet("background-color:#EFF6FF;color:#1E3A8A;padding:6px 10px;border:1px solid #BFDBFE;")
            self.hint_lbl.setWordWrap(True)
            outer.addWidget(self.hint_lbl)

            # Main Splitter: Left = Floating Queue List | Right = Embedded Official WebView
            splitter = QSplitter(Qt.Orientation.Horizontal)
            outer.addWidget(splitter, 1)

            left_box = QWidget()
            left_lay = QVBoxLayout(left_box)
            left_lay.setContentsMargins(0, 0, 0, 0)
            self.queue_header = QLabel("")
            self.queue_header.setFont(QFont("Helvetica", 10, QFont.Weight.Bold))
            left_lay.addWidget(self.queue_header)

            self.queue_list = QListWidget()
            self.queue_list.itemDoubleClicked.connect(self._jump_to_clicked_item)
            left_lay.addWidget(self.queue_list, 1)

            skip_btn = QPushButton("Skip / Move Top to Back of Queue")
            skip_btn.clicked.connect(self._defer_top_to_back)
            left_lay.addWidget(skip_btn)

            splitter.addWidget(left_box)

            self.webview = QWebEngineView()
            self.webview.loadFinished.connect(self._on_page_loaded)
            splitter.addWidget(self.webview)
            splitter.setSizes([300, 980])

            self._refresh_queue_ui_and_load_top()

        def _on_page_loaded(self, ok: bool) -> None:
            if not ok or not self.remaining:
                return
            # Auto-pre-fill immediately and retry at 700ms & 1800ms for Angular/React SPAs
            self._run_form_prefill()
            QTimer.singleShot(700, self._run_form_prefill)
            QTimer.singleShot(1800, self._run_form_prefill)

        def _run_form_prefill(self) -> None:
            if not self.remaining:
                return
            self.webview.page().runJavaScript(prefill_js, self._on_prefill_done)

        def _on_prefill_done(self, result: Any) -> None:
            if not result or not self.remaining:
                return
            try:
                info = json.loads(str(result))
            except Exception:
                return
            filled_parts = []
            if info.get("filledLast"):
                filled_parts.append(f"Last='{query.last_name}'")
            if info.get("filledFirst"):
                filled_parts.append(f"First='{query.first_name}'")
            if info.get("filledFull"):
                filled_parts.append(f"Name='{query.display_name}'")
            if info.get("selectedAllStates"):
                filled_parts.append("State='All States'")
            if filled_parts:
                top = self.remaining[0]
                self.hint_lbl.setText(
                    f"AUTO-PREFILLED ({', '.join(filled_parts)}) on {top.title} — "
                    f"Verify CAPTCHA & click Search below, then click 'Capture Page Results → Next Portal'."
                )

        def _refresh_queue_ui_and_load_top(self) -> None:
            self.queue_list.clear()
            for idx, item in enumerate(self.remaining, start=1):
                prefix = "▶ ACTIVE: " if idx == 1 else f"{idx}. "
                lw_item = QListWidgetItem(f"{prefix}{item.title}\n   [{item.scope_badge}]")
                self.queue_list.addItem(lw_item)

            if not self.remaining:
                self.queue_header.setText("Verification Queue (0 Remaining — Complete!)")
                self.status_lbl.setText(
                    f"All {self.verified_count} portal(s) verified! {self.claims_logged} exact-name claim(s) saved to '{self.target_profile}'."
                )
                self.hint_lbl.setText(
                    "Queue complete! Close this window to view all captured matches, affidavits, and Tab 6 Claim Progress bars."
                )
                self.btn_done_next.setEnabled(False)
                self.btn_capture_next.setEnabled(False)
                self.btn_manual_log.setEnabled(False)
                self.webview.setHtml(
                    "<div style='font-family:sans-serif;padding:40px;color:#0F172A;'>"
                    "<h1>All Queued Portals Verified</h1>"
                    f"<p>Verified <b>{self.verified_count}</b> portal(s) and saved <b>{self.claims_logged}</b> verified exact-name claim(s) "
                    f"into local profile <b>{self.target_profile}</b>.</p>"
                    "<p>Close this window now to view your updated dashboard, pre-filled affidavits, and per-claim progress bars.</p>"
                    "</div>"
                )
                return

            top = self.remaining[0]
            self.queue_header.setText(f"Verification Queue ({len(self.remaining)} Remaining)")
            self.status_lbl.setText(
                f"Active #1 of {len(self.remaining)} | Verified: {self.verified_count} | Captured Claims: {self.claims_logged}"
            )
            self.hint_lbl.setText(
                f"Loading {top.title} — Name '{query.display_name}' & 'All States' will auto-fill. "
                f"Only verify human / CAPTCHA, then click 'Capture Page Results → Next Portal'.  |  {top.hint}"
            )
            self.queue_list.setCurrentRow(0)
            self.webview.setUrl(QUrl(top.url))

        def _save_claims_to_profile(self, new_records: list[ClaimRecord]) -> int:
            if not new_records:
                return 0
            session = EphemeralSessionStore()
            gmail = GmailClaimSyncService()
            last_chk = ""
            daily_en = True
            try:
                meta = self.profile_mgr.load_profile(self.target_profile, session, gmail)
                last_chk = meta.get("last_daily_check_iso", "")
                daily_en = bool(meta.get("daily_check_enabled", True))
            except FileNotFoundError:
                session.profile.first_name = query.first_name
                session.profile.last_name = query.last_name

            existing_keys = {(c.source_id, c.property_id, c.owner_name_normalized) for c in session.claims}
            added = 0
            for rec in new_records:
                k = (rec.source_id, rec.property_id, rec.owner_name_normalized)
                if k not in existing_keys:
                    session.claims.append(rec)
                    existing_keys.add(k)
                    added += 1

            self.profile_mgr.save_profile(
                self.target_profile,
                session,
                gmail,
                last_daily_check_iso=last_chk,
                daily_check_enabled=daily_en,
            )
            return added

        def _capture_visible_results(self, advance: bool = True) -> None:
            if not self.remaining:
                return
            top = self.remaining[0]

            def _on_extracted(raw_json: Any) -> None:
                try:
                    payload = json.loads(str(raw_json or "{}"))
                except Exception:
                    payload = {}
                rows = payload.get("rows", []) if isinstance(payload, dict) else []
                page_url = str(payload.get("page_url") or top.url)
                accepted, rejected_name, filtered_state = parse_captured_visible_rows(
                    query=query,
                    portal_item=top,
                    page_url=page_url,
                    raw_rows=rows,
                    allowed_state_codes=allowed_state_codes,
                )
                added = self._save_claims_to_profile(accepted)
                self.claims_logged += added
                QMessageBox.information(
                    self,
                    "Page Capture Complete",
                    f"Captured {added} exact-name claim(s) matching your selected state(s) into profile '{self.target_profile}'.\n"
                    f"(Scanned {len(rows)} visible row(s) | Excluded {rejected_name} non-exact name(s) | Filtered {filtered_state} unselected state(s))",
                )
                if advance:
                    self._advance_queue()

            self.webview.page().runJavaScript(EXTRACT_VISIBLE_TABLE_JS, _on_extracted)

        def _advance_queue(self) -> None:
            if not self.remaining:
                return
            self.remaining.pop(0)
            self.verified_count += 1
            self._refresh_queue_ui_and_load_top()

        def _defer_top_to_back(self) -> None:
            if len(self.remaining) <= 1:
                return
            first = self.remaining.pop(0)
            self.remaining.append(first)
            self._refresh_queue_ui_and_load_top()

        def _jump_to_clicked_item(self, _item: QListWidgetItem) -> None:
            row = self.queue_list.currentRow()
            if 0 < row < len(self.remaining):
                chosen = self.remaining.pop(row)
                self.remaining.insert(0, chosen)
                self._refresh_queue_ui_and_load_top()

        def _log_claim(self, advance: bool) -> None:
            if not self.remaining:
                return
            top = self.remaining[0]
            current_url = self.webview.url().toString()
            dlg = LogClaimDialog(self, top, current_url)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return

            docs = [d.strip() for d in dlg.docs_edit.text().split(";") if d.strip()]
            rec, msg = import_verified_record(
                query=query,
                source_id=dlg.source_id_edit.text().strip().upper() or top.source_id,
                owner_name_raw=dlg.owner_edit.text(),
                listing_title=dlg.title_edit.text(),
                raw_amount=dlg.amount_edit.text(),
                evidence_url=dlg.url_edit.text(),
                holder_name=dlg.holder_edit.text(),
                property_id=dlg.prop_id_edit.text(),
                reported_address=dlg.addr_edit.text(),
                reported_city=dlg.city_edit.text(),
                reported_state=dlg.state_edit.text(),
                reported_zip=dlg.zip_edit.text(),
                required_doc_keys=docs,
            )
            if not rec:
                QMessageBox.warning(self, "Exact-Name Validation Rejected", msg)
                return

            added = self._save_claims_to_profile([rec])
            self.claims_logged += added
            QMessageBox.information(
                self,
                "Claim Saved to Profile",
                f"Saved verified claim '{rec.listing_title}' ({rec.valuation.format_display_line()}) "
                f"into profile '{self.target_profile}'.",
            )
            if advance:
                self._advance_queue()
            else:
                self.status_lbl.setText(
                    f"Active #1 of {len(self.remaining)} | Verified: {self.verified_count} | Captured Claims: {self.claims_logged}"
                )

    win = EmbeddedVerificationQueueWindow()
    win.show()
    return app.exec()


def main() -> int:
    parser = argparse.ArgumentParser(description="Embedded In-App Official Portal Verification Queue")
    parser.add_argument("--first", required=True, help="Exact First Name")
    parser.add_argument("--last", required=True, help="Exact Last Name")
    parser.add_argument("--profile", default="", help="Named local profile to save verified claims into")
    parser.add_argument("--sources", default="ALL", help="ALL or comma-separated source IDs")
    parser.add_argument("--selected-states", default="ALL", help="ALL or comma-separated 2-letter US state codes to filter captured results")
    parser.add_argument("--no-missingmoney-shortcut", action="store_true", help="List every state separately")
    args = parser.parse_args()

    query = validate_name_input(args.first, args.last)
    if args.sources.strip().upper() == "ALL":
        selected = list(ALL_SOURCES)
    else:
        ids = [s.strip() for s in args.sources.split(",") if s.strip()]
        selected = [SOURCE_BY_ID[i] for i in ids if i in SOURCE_BY_ID]

    allowed_states: Optional[set[str]] = None
    if args.selected_states.strip().upper() != "ALL":
        allowed_states = {s.strip().upper() for s in args.selected_states.split(",") if s.strip()}

    queue = build_verification_queue(selected, use_missingmoney_shortcut=not args.no_missingmoney_shortcut)
    return launch_embedded_queue_window(
        query,
        queue,
        profile_name=args.profile,
        allowed_state_codes=allowed_states,
    )


if __name__ == "__main__":
    sys.exit(main())
