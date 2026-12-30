"""
Embedded In-App Official Portal Verification Queue (PyQt6 + QWebEngineView).

Design guarantees:
- ZERO external Chrome/Firefox browser windows popping up: each official portal
  renders directly inside this single native desktop application window.
- ZERO CAPTCHA bypass, ZERO stealth/evasion scripts, ZERO hidden Playwright bots:
  the user verifies every CAPTCHA / Login.gov check themselves in real time on
  the genuine official domain inside the embedded WebView.
- Smart Queue Deduplication: puts MissingMoney.com #1 (1 human verification covers
  ~45 participating states + DC + PR at once), followed by non-participating states
  (CA, NY, DE, GA, HI) and selected official federal/global portals.
- Floating Queue UX: as soon as you finish a portal (Verified / No Match OR Save
  Found Claim), that portal disappears from the queue and the next portal floats
  straight to the top into its place until 0 remain.
- Directly saves any confirmed claims into the user's named local profile JSON
  so Tab 1 Results and Tab 6 Per-Claim Progress Bars stay automatically in sync.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Optional

from .importer import import_verified_record
from .matching import ValidatedNameQuery, validate_name_input
from .models import SourceAccessMode, SourceDefinition
from .profiles import LocalProfileManager
from .registry import ALL_SOURCES, NON_STATE_45_PATHS, SOURCE_BY_ID, US_STATE_SOURCES
from .gmail_sync import GmailClaimSyncService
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
                hint=f"1 human verification searches {len(participating_states)} participating states at once ({codes_preview}{more}).",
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


def launch_embedded_queue_window(
    query: ValidatedNameQuery,
    queue_items: list[QueuePortalItem],
    profile_name: str = "",
) -> int:
    """
    Launch the native PyQt6 + QWebEngineView In-App Verification Queue window.
    Zero external browser windows pop up; the user verifies each portal right
    inside the app and completed items disappear so the next floats to the top.
    """
    try:
        from PyQt6.QtCore import Qt, QUrl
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
                f"In-App Verification Queue — {query.display_name} (No External Browser Windows)"
            )
            self.resize(1260, 840)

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

            for btn_txt, copy_val in [
                (f"Copy First ({query.first_name})", query.first_name),
                (f"Copy Last ({query.last_name})", query.last_name),
                (f"Copy Full ({query.display_name})", query.display_name),
            ]:
                b = QPushButton(btn_txt)
                b.clicked.connect(lambda _checked=False, v=copy_val: QApplication.clipboard().setText(v))
                top_bar.addWidget(b)

            self.btn_log_stay = QPushButton("+ Log Claim (Stay)")
            self.btn_log_stay.setStyleSheet("background-color:#0F766E;color:white;font-weight:bold;padding:6px 10px;")
            self.btn_log_stay.clicked.connect(lambda: self._log_claim(advance=False))
            top_bar.addWidget(self.btn_log_stay)

            self.btn_log_next = QPushButton("+ Log Claim & Next")
            self.btn_log_next.setStyleSheet("background-color:#2563EB;color:white;font-weight:bold;padding:6px 10px;")
            self.btn_log_next.clicked.connect(lambda: self._log_claim(advance=True))
            top_bar.addWidget(self.btn_log_next)

            self.btn_done_next = QPushButton("Verified / Done → Next Portal")
            self.btn_done_next.setStyleSheet("background-color:#047857;color:white;font-weight:bold;padding:6px 12px;")
            self.btn_done_next.clicked.connect(self._advance_queue)
            top_bar.addWidget(self.btn_done_next)

            outer.addLayout(top_bar)

            # Hint / Active URL Strip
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
            splitter.addWidget(self.webview)
            splitter.setSizes([310, 950])

            self._refresh_queue_ui_and_load_top()

        def _refresh_queue_ui_and_load_top(self) -> None:
            self.queue_list.clear()
            for idx, item in enumerate(self.remaining, start=1):
                prefix = "▶ ACTIVE: " if idx == 1 else f"{idx}. "
                lw_item = QListWidgetItem(f"{prefix}{item.title}\n   [{item.scope_badge}]")
                self.queue_list.addItem(lw_item)

            if not self.remaining:
                self.queue_header.setText("Verification Queue (0 Remaining — Complete!)")
                self.status_lbl.setText(
                    f"All {self.verified_count} portal(s) verified! {self.claims_logged} claim(s) saved to profile '{self.target_profile}'."
                )
                self.hint_lbl.setText(
                    "Queue complete! Close this window to return to your main dashboard & Tab 6 Claim Progress bars."
                )
                self.btn_done_next.setEnabled(False)
                self.btn_log_next.setEnabled(False)
                self.btn_log_stay.setEnabled(False)
                self.webview.setHtml(
                    "<div style='font-family:sans-serif;padding:40px;color:#0F172A;'>"
                    "<h1>All Queued Portals Verified</h1>"
                    f"<p>Verified <b>{self.verified_count}</b> portal(s) and logged <b>{self.claims_logged}</b> exact-name claim(s) "
                    f"into local profile <b>{self.target_profile}</b>.</p>"
                    "<p>You can close this window now to view your updated results, affidavits, and progress bars.</p>"
                    "</div>"
                )
                return

            top = self.remaining[0]
            self.queue_header.setText(f"Verification Queue ({len(self.remaining)} Remaining)")
            self.status_lbl.setText(
                f"Active #1 of {len(self.remaining)} | Verified: {self.verified_count} | Logged Claims: {self.claims_logged}"
            )
            self.hint_lbl.setText(
                f"ACTIVE PORTAL: {top.title} — Verify human directly below, search '{query.display_name}', "
                f"then click 'Verified / Done → Next Portal' (or '+ Log Claim & Next').  |  {top.hint}"
            )
            self.queue_list.setCurrentRow(0)
            self.webview.setUrl(QUrl(top.url))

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

            # Append directly into the user's named local profile JSON (zero SQL/Firebase)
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

            session.claims.append(rec)
            self.profile_mgr.save_profile(
                self.target_profile,
                session,
                gmail,
                last_daily_check_iso=last_chk,
                daily_check_enabled=daily_en,
            )
            self.claims_logged += 1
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
                    f"Active #1 of {len(self.remaining)} | Verified: {self.verified_count} | Logged Claims: {self.claims_logged}"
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
    parser.add_argument("--no-missingmoney-shortcut", action="store_true", help="List every state separately")
    args = parser.parse_args()

    query = validate_name_input(args.first, args.last)
    if args.sources.strip().upper() == "ALL":
        selected = list(ALL_SOURCES)
    else:
        ids = [s.strip() for s in args.sources.split(",") if s.strip()]
        selected = [SOURCE_BY_ID[i] for i in ids if i in SOURCE_BY_ID]

    queue = build_verification_queue(selected, use_missingmoney_shortcut=not args.no_missingmoney_shortcut)
    return launch_embedded_queue_window(query, queue, profile_name=args.profile)


if __name__ == "__main__":
    sys.exit(main())
