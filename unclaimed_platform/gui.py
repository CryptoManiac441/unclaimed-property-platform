"""
Native Cross-Platform Zero-Port Desktop GUI (Tkinter / ttk).

Zero open ports | Zero SQL / Firebase / disk database (RAM-only ephemeral session) |
Strict First + Last Name exact matching | Exact left-aligned Title -> Dollar Amount ->
Evidence Hyperlink layout | Multi-worker live search | Setup Wizard & Document Vault |
Gmail Sync with Mandatory Human-in-the-Loop Approval & Response Alarms.
"""

from __future__ import annotations

import asyncio
import atexit
from datetime import datetime, timezone
import importlib.util
import subprocess
import sys
import threading
import tkinter as tk
from decimal import Decimal
from tkinter import filedialog, messagebox, scrolledtext, ttk
import webbrowser
from typing import Optional

from .difficulty import DOCUMENT_CATALOG
from .forms import generate_claim_affidavit_pdf_bytes
from .gmail_sync import (
    GmailClaimSyncService,
    build_pkce_auth_url,
    exchange_pkce_code_for_token,
    is_daily_check_due,
)
from .importer import (
    import_records_from_csv_text,
    import_records_from_json_text,
    import_verified_record,
)
from .matching import ValidatedNameQuery, validate_name_input
from .models import (
    ClaimProgressStage,
    ClaimRecord,
    PathExecutionReport,
    QueryPathStatus,
    STAGE_PROGRESS_PERCENT,
    SortOrder,
    SourceDefinition,
    sort_claim_records,
)
from .money import format_usd
from .playwright_runner import GuestPlaywrightRunner, GuestQueueStatus, build_guest_target_queue
from .profiles import LocalProfileManager
from .registry import ALL_SOURCES, NON_STATE_45_PATHS, PATH_CATEGORIES, SOURCE_BY_ID, US_STATE_SOURCES
from .search_engine import (
    CustomApiEndpointConfig,
    MultiWorkerSearchEngine,
    SearchConfig,
    SearchRunSummary,
    build_direct_portal_cards,
)
from .vault import EphemeralSessionStore, PreviousAddress


# High-contrast modern dark-slate / crisp-card palette
BG_APP = "#0F172A"
BG_PANEL = "#1E293B"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"
FG_LIGHT = "#F8FAFC"
FG_MUTED = "#94A3B8"
FG_DARK = "#0F172A"
FG_SUB = "#475569"
ACCENT_BLUE = "#2563EB"
ACCENT_EMERALD = "#047857"
ACCENT_AMBER = "#B45309"
ACCENT_RED = "#DC2626"
LINK_BLUE = "#1D4ED8"


class UnclaimedPropertyDesktopApp(tk.Tk):
    """Main desktop window — zero listening ports, zero persistent storage."""

    def __init__(self) -> None:
        super().__init__()
        self.title("Unclaimed Property Discovery & Claim Platform — Zero-Port | RAM-Only | 100% Transparent")
        self.geometry("1240x820")
        self.minsize(1024, 680)
        self.configure(bg=BG_APP)

        # Local profile & session state (Zero SQL / Zero Firebase)
        self.profile_manager = LocalProfileManager()
        self.active_profile_name: str = ""
        self.last_daily_check_iso: str = ""
        self.daily_check_enabled = tk.BooleanVar(value=True)
        self.session = EphemeralSessionStore()
        self.gmail = GmailClaimSyncService()
        self.search_config = SearchConfig(max_workers=48)
        self.current_query: Optional[ValidatedNameQuery] = None
        self.last_reports: list[PathExecutionReport] = []
        self.last_selected_sources: list[SourceDefinition] = []
        self.direct_portal_cards: list[ClaimRecord] = []
        self.show_portal_cards_var = tk.BooleanVar(value=True)
        self.current_sort = tk.StringVar(value=SortOrder.AMOUNT_DESC.value)
        self._pkce_verifier = ""
        self._search_running = False
        self._active_pw_runner: Optional[GuestPlaywrightRunner] = None

        # Ensure sensitive RAM is wiped cleanly on exit
        atexit.register(self._wipe_on_exit)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._configure_styles()
        self._build_layout()
        # Start automatic daily Gmail response-check ticker (runs every 60s to check if 24h elapsed)
        self.after(10_000, self._daily_check_tick)

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TNotebook", background=BG_APP, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(11, 7), font=("Helvetica", 9, "bold"))
        style.configure("TFrame", background=BG_SUBTLE)
        style.configure("Dark.TFrame", background=BG_APP)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("Accent.TButton", font=("Helvetica", 10, "bold"), padding=(12, 6))
        style.configure("Treeview", rowheight=26, font=("Helvetica", 9))
        style.configure("Treeview.Heading", font=("Helvetica", 9, "bold"))

    def _build_layout(self) -> None:
        # Top Header Bar
        header = tk.Frame(self, bg=BG_APP, padx=14, pady=8)
        header.pack(fill=tk.X)

        tk.Label(
            header,
            text="UNCLAIMED PROPERTY DISCOVERY & CLAIM PLATFORM",
            font=("Helvetica", 13, "bold"),
            fg=FG_LIGHT,
            bg=BG_APP,
        ).pack(side=tk.LEFT)

        tk.Label(
            header,
            text="  |  Zero Open Ports • Zero SQL/Firebase • Daily Sync",
            font=("Helvetica", 9),
            fg="#38BDF8",
            bg=BG_APP,
        ).pack(side=tk.LEFT, padx=(4, 0))

        self.wipe_btn = tk.Button(
            header,
            text="Wipe Session",
            command=self._handle_secure_wipe,
            bg=ACCENT_RED,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.wipe_btn.pack(side=tk.RIGHT)

        # Named Local Profile Bar (saves under the user's name)
        prof_bar = tk.Frame(self, bg="#1E293B", padx=14, pady=5)
        prof_bar.pack(fill=tk.X)

        tk.Label(prof_bar, text="Saved User Profile:", fg=FG_LIGHT, bg="#1E293B", font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        self.profile_combo = ttk.Combobox(prof_bar, width=24, values=self.profile_manager.list_profiles())
        self.profile_combo.pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            prof_bar,
            text="Load Profile",
            command=self._load_selected_profile,
            bg=ACCENT_BLUE,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=9,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            prof_bar,
            text="Save Under Name",
            command=self._save_named_profile,
            bg=ACCENT_EMERALD,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=9,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            prof_bar,
            text="Delete Saved Profile",
            command=self._delete_selected_profile,
            bg="#64748B",
            fg="white",
            font=("Helvetica", 9),
            relief=tk.FLAT,
            padx=8,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))

        self.profile_status_lbl = tk.Label(
            prof_bar,
            text="No profile loaded (Enter name & click 'Save Under Name' to persist locally)",
            fg="#CBD5E1",
            bg="#1E293B",
            font=("Helvetica", 9),
        )
        self.profile_status_lbl.pack(side=tk.RIGHT)

        # Main Notebook Tabs
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 10))

        self.tab_search = ttk.Frame(self.notebook)
        self.tab_audit = ttk.Frame(self.notebook)
        self.tab_wizard = ttk.Frame(self.notebook)
        self.tab_vault = ttk.Frame(self.notebook)
        self.tab_gmail = ttk.Frame(self.notebook)
        self.tab_progress = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_search, text="1. Search & Results")
        self.notebook.add(self.tab_audit, text="2. 50 States & 45 Paths Audit")
        self.notebook.add(self.tab_wizard, text="3. Setup Wizard & Addresses")
        self.notebook.add(self.tab_vault, text="4. Document Vault")
        self.notebook.add(self.tab_gmail, text="5. Gmail Sync & Approvals")
        self.notebook.add(self.tab_progress, text="6. Claim Progress & Daily Sync")

        self._build_search_tab()
        self._build_audit_tab()
        self._build_wizard_tab()
        self._build_vault_tab()
        self._build_gmail_tab()
        self._build_progress_tab()

    # =========================================================================
    # TAB 1: SEARCH & RESULTS
    # =========================================================================
    def _build_search_tab(self) -> None:
        top_controls = tk.Frame(self.tab_search, bg=BG_PANEL, padx=14, pady=12)
        top_controls.pack(fill=tk.X)

        # Strict First + Last Name inputs
        tk.Label(top_controls, text="First Name:", fg=FG_LIGHT, bg=BG_PANEL, font=("Helvetica", 10, "bold")).grid(row=0, column=0, sticky="w")
        self.first_name_var = tk.StringVar()
        e_first = tk.Entry(top_controls, textvariable=self.first_name_var, width=16, font=("Helvetica", 11))
        e_first.grid(row=0, column=1, padx=(4, 10), pady=2)
        e_first.bind("<Return>", lambda _e: self._start_search())

        tk.Label(top_controls, text="Last Name:", fg=FG_LIGHT, bg=BG_PANEL, font=("Helvetica", 10, "bold")).grid(row=0, column=2, sticky="w")
        self.last_name_var = tk.StringVar()
        e_last = tk.Entry(top_controls, textvariable=self.last_name_var, width=16, font=("Helvetica", 11))
        e_last.grid(row=0, column=3, padx=(4, 10), pady=2)
        e_last.bind("<Return>", lambda _e: self._start_search())

        tk.Label(top_controls, text="Workers:", fg=FG_LIGHT, bg=BG_PANEL, font=("Helvetica", 9, "bold")).grid(row=0, column=4, sticky="w")
        self.workers_var = tk.IntVar(value=48)
        tk.Spinbox(top_controls, from_=4, to=64, textvariable=self.workers_var, width=4, font=("Helvetica", 10)).grid(row=0, column=5, padx=(4, 10))

        self.search_btn = tk.Button(
            top_controls,
            text="Run Live Search",
            command=self._start_search,
            bg=ACCENT_BLUE,
            fg="white",
            font=("Helvetica", 10, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=5,
            cursor="hand2",
        )
        self.search_btn.grid(row=0, column=6, padx=(0, 6))

        tk.Button(
            top_controls,
            text="In-App Verify Queue",
            command=self._launch_in_app_verification_queue,
            bg="#7C3AED",
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=5,
            cursor="hand2",
        ).grid(row=0, column=7, padx=(0, 6))

        tk.Button(
            top_controls,
            text="Import Record",
            command=self._open_import_dialog,
            bg="#0F766E",
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=5,
            cursor="hand2",
        ).grid(row=0, column=8, padx=(0, 6))

        tk.Button(
            top_controls,
            text="API Keys",
            command=self._open_api_keys_dialog,
            bg="#334155",
            fg="white",
            font=("Helvetica", 9),
            relief=tk.FLAT,
            padx=8,
            pady=5,
            cursor="hand2",
        ).grid(row=0, column=9)

        self.run_playwright_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top_controls,
            text="Guest Playwright Runner (Plug-and-Play no-CAPTCHA sites + Human CAPTCHA Queue | Zero Accounts | Blank City)",
            variable=self.run_playwright_var,
            bg=BG_PANEL,
            fg="#38BDF8",
            selectcolor=BG_APP,
            activebackground=BG_PANEL,
            activeforeground=FG_LIGHT,
            font=("Helvetica", 9, "bold"),
        ).grid(row=1, column=0, columnspan=10, sticky="w", pady=(6, 0))

        # Progress bar + status line
        prog_row = tk.Frame(self.tab_search, bg="#E2E8F0", padx=12, pady=6)
        prog_row.pack(fill=tk.X)
        self.progress_bar = ttk.Progressbar(prog_row, mode="determinate", length=240)
        self.progress_bar.pack(side=tk.LEFT, padx=(0, 10))
        self.status_label = tk.Label(
            prog_row,
            text="Guest Mode (No accounts created): Enter First + Last Name, select States, and click Run Live Search.",
            bg="#E2E8F0",
            fg=FG_DARK,
            font=("Helvetica", 9),
        )
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Live Human CAPTCHA Queue Bar (shows ONLY portals demanding human CAPTCHA verification)
        self.captcha_bar = tk.Frame(self.tab_search, bg="#FEF3C7", padx=12, pady=5, bd=1, relief=tk.SOLID)
        self.captcha_bar_lbl = tk.Label(
            self.captcha_bar,
            text="CAPTCHA Queue: Empty (Only portals demanding human verification appear here)",
            bg="#FEF3C7",
            fg="#92400E",
            font=("Helvetica", 9, "bold"),
            anchor="w",
        )
        self.captcha_bar_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.skip_captcha_btn = tk.Button(
            self.captcha_bar,
            text="Skip Active CAPTCHA",
            command=self._skip_active_captcha,
            bg=ACCENT_AMBER,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.skip_captcha_btn.pack(side=tk.RIGHT, padx=(6, 0))

        self.stop_pw_btn = tk.Button(
            self.captcha_bar,
            text="Stop Runner",
            command=self._stop_playwright_runner,
            bg=ACCENT_RED,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.stop_pw_btn.pack(side=tk.RIGHT)
        self.captcha_bar.pack(fill=tk.X, padx=8, pady=(4, 0))

        # Split pane: Left = State & 45-Path Selector | Right = Sortable Results Cards
        paned = ttk.PanedWindow(self.tab_search, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        # --- Left Selector Panel ---
        selector_frame = tk.Frame(paned, bg=BG_CARD, bd=1, relief=tk.SOLID)
        paned.add(selector_frame, weight=1)

        sel_nb = ttk.Notebook(selector_frame)
        sel_nb.pack(fill=tk.BOTH, expand=True)

        # Sub-tab A: All 50 States + DC + PR
        states_tab = tk.Frame(sel_nb, bg=BG_CARD)
        sel_nb.add(states_tab, text=f"States ({len(US_STATE_SOURCES)})")

        st_btn_bar = tk.Frame(states_tab, bg=BG_SUBTLE, pady=6, padx=6)
        st_btn_bar.pack(fill=tk.X)
        tk.Button(st_btn_bar, text="Select All States", command=self._select_all_states, bg=ACCENT_BLUE, fg="white", relief=tk.FLAT, padx=8, pady=3, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(st_btn_bar, text="Clear States", command=self._clear_all_states, bg="#64748B", fg="white", relief=tk.FLAT, padx=8, pady=3, font=("Helvetica", 9)).pack(side=tk.LEFT)

        st_canvas = tk.Canvas(states_tab, bg=BG_CARD, highlightthickness=0)
        st_scroll = ttk.Scrollbar(states_tab, orient="vertical", command=st_canvas.yview)
        st_inner = tk.Frame(st_canvas, bg=BG_CARD)
        st_inner.bind("<Configure>", lambda e: st_canvas.configure(scrollregion=st_canvas.bbox("all")))
        st_canvas.create_window((0, 0), window=st_inner, anchor="nw")
        st_canvas.configure(yscrollcommand=st_scroll.set)
        st_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        st_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.state_vars: dict[str, tk.BooleanVar] = {}
        for idx, st in enumerate(US_STATE_SOURCES):
            var = tk.BooleanVar(value=True)
            self.state_vars[st.source_id] = var
            cb = tk.Checkbutton(
                st_inner,
                text=f"{st.state_code} — {st.name.replace(' Unclaimed Property', '')}",
                variable=var,
                bg=BG_CARD,
                anchor="w",
                font=("Helvetica", 9),
            )
            cb.grid(row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=1)

        # Sub-tab B: All 45 Non-State Query Paths
        paths_tab = tk.Frame(sel_nb, bg=BG_CARD)
        sel_nb.add(paths_tab, text="All 45 Query Paths")

        pt_btn_bar = tk.Frame(paths_tab, bg=BG_SUBTLE, pady=6, padx=6)
        pt_btn_bar.pack(fill=tk.X)
        tk.Button(pt_btn_bar, text="Select All 45 Paths", command=self._select_all_paths, bg=ACCENT_BLUE, fg="white", relief=tk.FLAT, padx=8, pady=3, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(pt_btn_bar, text="Clear Paths", command=self._clear_all_paths, bg="#64748B", fg="white", relief=tk.FLAT, padx=8, pady=3, font=("Helvetica", 9)).pack(side=tk.LEFT)

        pt_canvas = tk.Canvas(paths_tab, bg=BG_CARD, highlightthickness=0)
        pt_scroll = ttk.Scrollbar(paths_tab, orient="vertical", command=pt_canvas.yview)
        pt_inner = tk.Frame(pt_canvas, bg=BG_CARD)
        pt_inner.bind("<Configure>", lambda e: pt_canvas.configure(scrollregion=pt_canvas.bbox("all")))
        pt_canvas.create_window((0, 0), window=pt_inner, anchor="nw")
        pt_canvas.configure(yscrollcommand=pt_scroll.set)
        pt_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        pt_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.path_vars: dict[str, tk.BooleanVar] = {}
        current_scope = None
        for p in NON_STATE_45_PATHS:
            if p.scope != current_scope:
                current_scope = p.scope
                tk.Label(
                    pt_inner,
                    text=PATH_CATEGORIES.get(current_scope, current_scope),
                    bg="#E2E8F0",
                    fg=FG_DARK,
                    font=("Helvetica", 9, "bold"),
                    anchor="w",
                    padx=6,
                    pady=3,
                ).pack(fill=tk.X, pady=(6, 2))
            var = tk.BooleanVar(value=True)
            self.path_vars[p.source_id] = var
            tk.Checkbutton(
                pt_inner,
                text=p.name,
                variable=var,
                bg=BG_CARD,
                anchor="w",
                wraplength=310,
                justify="left",
                font=("Helvetica", 8),
            ).pack(fill=tk.X, padx=6, pady=1)

        # --- Right Results Panel ---
        results_container = tk.Frame(paned, bg=BG_SUBTLE)
        paned.add(results_container, weight=3)

        # Sorting & Totals Bar
        sort_bar = tk.Frame(results_container, bg=BG_CARD, padx=10, pady=8, bd=1, relief=tk.SOLID)
        sort_bar.pack(fill=tk.X, pady=(0, 6))

        tk.Label(sort_bar, text="Sort:", bg=BG_CARD, fg=FG_DARK, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 4))
        sort_choices = [
            ("Dollar Amount: Largest → Least", SortOrder.AMOUNT_DESC.value),
            ("Dollar Amount: Least → Largest", SortOrder.AMOUNT_ASC.value),
            ("Claim Difficulty: Hardest → Easiest", SortOrder.DIFFICULTY_DESC.value),
            ("Claim Difficulty: Easiest → Hardest", SortOrder.DIFFICULTY_ASC.value),
        ]
        self.sort_combo = ttk.Combobox(
            sort_bar,
            state="readonly",
            width=30,
            values=[label for label, _ in sort_choices],
        )
        self._sort_label_to_val = {label: val for label, val in sort_choices}
        self.sort_combo.current(0)
        self.sort_combo.bind("<<ComboboxSelected>>", lambda _e: self._render_results())
        self.sort_combo.pack(side=tk.LEFT, padx=(0, 10))

        tk.Checkbutton(
            sort_bar,
            text="Show Direct Official Portals",
            variable=self.show_portal_cards_var,
            command=self._render_results,
            bg=BG_CARD,
            fg=FG_SUB,
            font=("Helvetica", 9),
        ).pack(side=tk.LEFT, padx=(0, 10))

        self.totals_label = tk.Label(
            sort_bar,
            text="0 Live Matches  |  Verified: $0.00",
            bg=BG_CARD,
            fg=ACCENT_EMERALD,
            font=("Helvetica", 9, "bold"),
        )
        self.totals_label.pack(side=tk.RIGHT)

        # Scrollable Result Cards Canvas (with cross-platform + Linux Kali wheel scroll)
        self.results_canvas = tk.Canvas(results_container, bg=BG_SUBTLE, highlightthickness=0)
        res_scroll = ttk.Scrollbar(results_container, orient="vertical", command=self.results_canvas.yview)
        self.results_inner = tk.Frame(self.results_canvas, bg=BG_SUBTLE)
        self.results_inner.bind("<Configure>", lambda e: self.results_canvas.configure(scrollregion=self.results_canvas.bbox("all")))
        self._results_window = self.results_canvas.create_window((0, 0), window=self.results_inner, anchor="nw")
        self.results_canvas.bind(
            "<Configure>",
            lambda e: self.results_canvas.itemconfig(self._results_window, width=e.width),
        )
        self.results_canvas.configure(yscrollcommand=res_scroll.set)
        self.results_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        res_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def _on_wheel(event: tk.Event) -> None:
            if getattr(event, "num", None) == 4:
                self.results_canvas.yview_scroll(-3, "units")
            elif getattr(event, "num", None) == 5:
                self.results_canvas.yview_scroll(3, "units")
            elif getattr(event, "delta", 0):
                self.results_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self.results_canvas.bind("<Enter>", lambda _e: (
            self.results_canvas.bind_all("<Button-4>", _on_wheel),
            self.results_canvas.bind_all("<Button-5>", _on_wheel),
            self.results_canvas.bind_all("<MouseWheel>", _on_wheel),
        ))
        self.results_canvas.bind("<Leave>", lambda _e: (
            self.results_canvas.unbind_all("<Button-4>"),
            self.results_canvas.unbind_all("<Button-5>"),
            self.results_canvas.unbind_all("<MouseWheel>"),
        ))

        self._render_results()

    def _select_all_states(self) -> None:
        for v in self.state_vars.values():
            v.set(True)

    def _clear_all_states(self) -> None:
        for v in self.state_vars.values():
            v.set(False)

    def _select_all_paths(self) -> None:
        for v in self.path_vars.values():
            v.set(True)

    def _clear_all_paths(self) -> None:
        for v in self.path_vars.values():
            v.set(False)

    def _get_selected_sources(self) -> list[SourceDefinition]:
        selected: list[SourceDefinition] = []
        for s in US_STATE_SOURCES:
            if self.state_vars[s.source_id].get():
                selected.append(s)
        for p in NON_STATE_45_PATHS:
            if self.path_vars[p.source_id].get():
                selected.append(p)
        return selected

    def _start_search(self) -> None:
        if self._search_running:
            return
        try:
            query = validate_name_input(self.first_name_var.get(), self.last_name_var.get())
        except ValueError as exc:
            messagebox.showerror("Strict Name Validation", str(exc))
            return

        selected = self._get_selected_sources()
        if not selected:
            messagebox.showwarning("No Sources Selected", "Select at least one US state or query path to search.")
            return

        self.current_query = query
        self.last_selected_sources = list(selected)
        self.search_config.max_workers = max(1, min(64, int(self.workers_var.get())))
        self._search_running = True
        self.search_btn.config(state=tk.DISABLED, text="Searching Live...")
        self.progress_bar["maximum"] = len(selected)
        self.progress_bar["value"] = 0
        self.status_label.config(
            text=f"Launching {self.search_config.max_workers} live workers (no API key required) across {len(selected)} sources for '{query.display_name}'..."
        )

        def _worker_thread() -> None:
            engine = MultiWorkerSearchEngine(self.search_config)

            def _on_prog(done: int, total: int, rep: PathExecutionReport) -> None:
                self.after(
                    0,
                    lambda d=done, t=total, r=rep: (
                        self.progress_bar.configure(value=d),
                        self.status_label.configure(
                            text=f"[{d}/{t}] {r.source_name}: {r.status.value} ({r.matches_found} exact match(es))"
                        ),
                    ),
                )

            summary = asyncio.run(engine.execute_search(query, selected, on_progress=_on_prog))
            self.after(0, lambda s=summary: self._on_search_complete(s))

        threading.Thread(target=_worker_thread, daemon=True).start()

    def _on_search_complete(self, summary: SearchRunSummary) -> None:
        self._search_running = False
        self.search_btn.config(state=tk.NORMAL, text="Run Live Search")

        # Keep previously imported verified records that still match the new query
        preserved_imports = [r for r in self.session.claims if not r.source_verified_live]
        self.session.claims = summary.records + preserved_imports
        self.last_reports = summary.reports
        self.direct_portal_cards = build_direct_portal_cards(
            summary.query, self.last_selected_sources, summary.reports
        )

        self.status_label.config(
            text=(
                f"Done in {summary.total_elapsed_ms} ms ({summary.workers_used} workers) — "
                f"{len(self.session.claims)} verified live/imported match(es) + "
                f"{len(self.direct_portal_cards)} direct official portal links ready."
            )
        )
        self._render_results()
        self._render_audit_table()
        self._render_progress_tab()
        self._auto_save_active_profile()

        if self.run_playwright_var.get():
            self._start_guest_playwright_runner(summary.query, self.last_selected_sources)

    def _start_guest_playwright_runner(
        self,
        query: ValidatedNameQuery,
        selected_sources: list[SourceDefinition],
    ) -> None:
        """
        Launch GuestPlaywrightRunner in a fresh ephemeral browser context (zero
        accounts created). Portals without CAPTCHA run plug-and-play and close;
        ONLY portals demanding human CAPTCHA enter the live CAPTCHA queue.
        """
        if importlib.util.find_spec("playwright") is None:
            self.captcha_bar_lbl.config(
                text="Playwright not installed in .venv — run: .venv/bin/pip install playwright && .venv/bin/playwright install chromium"
            )
            return

        targets = build_guest_target_queue(selected_sources, include_federal_portals=True)
        if not targets:
            self.captcha_bar_lbl.config(text="CAPTCHA Queue: No web portals selected.")
            return

        selected_state_codes = [s.state_code for s in selected_sources if s.scope == "STATE" and s.state_code]
        allowed_states: Optional[set[str]] = (
            None
            if (len(selected_state_codes) == len(US_STATE_SOURCES) or not selected_state_codes)
            else set(selected_state_codes)
        )

        runner = GuestPlaywrightRunner()
        self._active_pw_runner = runner
        self.captcha_bar.config(bg="#FEF3C7")
        self.captcha_bar_lbl.config(
            bg="#FEF3C7",
            fg="#92400E",
            text=f"Guest Playwright Runner started ({len(targets)} routed portal(s) — Zero Accounts | City Blank | Plug-and-Play + CAPTCHA Queue)...",
        )

        def _pw_thread() -> None:
            def _on_status(st: GuestQueueStatus) -> None:
                self.after(0, lambda s=st: self._update_captcha_bar(s))

            try:
                pw_records = asyncio.run(
                    runner.run(
                        query=query,
                        targets=targets,
                        allowed_state_codes=allowed_states,
                        on_status=_on_status,
                    )
                )
                self.after(0, lambda recs=pw_records: self._on_playwright_complete(recs))
            except Exception as exc:
                self.after(
                    0,
                    lambda msg=f"Guest Playwright Runner error: {exc}": self.captcha_bar_lbl.config(
                        bg="#FEE2E2", fg=ACCENT_RED, text=msg
                    ),
                )

        threading.Thread(target=_pw_thread, daemon=True).start()

    def _update_captcha_bar(self, status: GuestQueueStatus) -> None:
        if status.phase == "CAPTCHA_QUEUE" and status.queued_captcha_names:
            self.captcha_bar.config(bg="#FEE2E2")
            self.captcha_bar_lbl.config(
                bg="#FEE2E2",
                fg="#991B1B",
                text=(
                    f"HUMAN CAPTCHA QUEUE ({len(status.queued_captcha_names)} waiting): "
                    f"{status.message}  |  Queued: {', '.join(status.queued_captcha_names[:4])}"
                ),
            )
            self.bell()
        elif status.phase == "COMPLETE":
            self.captcha_bar.config(bg="#ECFDF5")
            self.captcha_bar_lbl.config(bg="#ECFDF5", fg=ACCENT_EMERALD, text=status.message)
        else:
            self.captcha_bar.config(bg="#FEF3C7")
            self.captcha_bar_lbl.config(bg="#FEF3C7", fg="#92400E", text=status.message)

    def _on_playwright_complete(self, pw_records: list[ClaimRecord]) -> None:
        self._active_pw_runner = None
        existing_keys = {(c.source_id, c.property_id, c.owner_name_normalized) for c in self.session.claims}
        added = 0
        for rec in pw_records:
            k = (rec.source_id, rec.property_id, rec.owner_name_normalized)
            if k not in existing_keys:
                self.session.claims.append(rec)
                existing_keys.add(k)
                added += 1
        self._render_results()
        self._render_progress_tab()
        self._auto_save_active_profile()
        self.status_label.config(
            text=f"Live APIs + Guest Playwright complete — {len(self.session.claims)} verified exact-name match(es) ({added} captured via Playwright guest tabs)."
        )

    def _skip_active_captcha(self) -> None:
        if self._active_pw_runner:
            self._active_pw_runner.skip_current_captcha()

    def _stop_playwright_runner(self) -> None:
        if self._active_pw_runner:
            self._active_pw_runner.cancel()
            self.captcha_bar_lbl.config(text="Guest Playwright Runner stopped by user; ephemeral guest context closed.")

    def _launch_in_app_verification_queue(self, silent_if_missing_qt: bool = False) -> None:
        """
        Launch the embedded PyQt6-WebEngine In-App Verification Queue window
        (zero external Chrome/Firefox popups; user verifies each portal in real
        time and completed portals disappear so the next floats to the top).
        """
        try:
            query = validate_name_input(self.first_name_var.get(), self.last_name_var.get())
        except ValueError as exc:
            if not silent_if_missing_qt:
                messagebox.showerror("Enter Valid First & Last Name First", str(exc))
            return

        if importlib.util.find_spec("PyQt6.QtWebEngineWidgets") is None:
            if not silent_if_missing_qt:
                messagebox.showinfo(
                    "Install Embedded In-App WebView (One Time)",
                    "The embedded In-App Verification Queue requires PyQt6 and PyQt6-WebEngine "
                    "(so portals render inside the app with zero external browser popups).\n\n"
                    "Run this one-time command in your terminal, then click 'In-App Verify Queue' again:\n\n"
                    "  .venv/bin/pip install PyQt6 PyQt6-WebEngine",
                )
            return

        selected = self._get_selected_sources()
        if not selected:
            messagebox.showwarning("No Sources Selected", "Select at least one US state or query path first.")
            return

        # Ensure user's named local profile exists so claims logged in the queue sync back automatically
        target_profile = self.active_profile_name or query.display_name
        self.active_profile_name = target_profile
        self.profile_manager.save_profile(
            profile_name=target_profile,
            session=self.session,
            gmail=self.gmail,
            last_daily_check_iso=self.last_daily_check_iso,
            daily_check_enabled=self.daily_check_enabled.get(),
        )
        self.profile_combo["values"] = self.profile_manager.list_profiles()
        self.profile_combo.set(target_profile)

        src_arg = ",".join(s.source_id for s in selected)
        selected_state_codes = [s.state_code for s in selected if s.scope == "STATE" and s.state_code]
        if len(selected_state_codes) == len(US_STATE_SOURCES) or not selected_state_codes:
            states_arg = "ALL"
        else:
            states_arg = ",".join(selected_state_codes)

        cmd = [
            sys.executable,
            "-m",
            "unclaimed_platform.portal_queue",
            "--first",
            query.first_name,
            "--last",
            query.last_name,
            "--profile",
            target_profile,
            "--sources",
            src_arg,
            "--selected-states",
            states_arg,
        ]
        proc = subprocess.Popen(cmd)

        def _watch_queue_process() -> None:
            proc.wait()
            self.after(0, lambda p=target_profile: self._reload_profile_after_queue(p))

        threading.Thread(target=_watch_queue_process, daemon=True).start()

    def _reload_profile_after_queue(self, profile_name: str) -> None:
        try:
            self.profile_combo.set(profile_name)
            self._load_selected_profile()
        except Exception:
            pass

    def _render_results(self) -> None:
        for child in self.results_inner.winfo_children():
            child.destroy()

        sort_label = self.sort_combo.get()
        sort_order = SortOrder(self._sort_label_to_val.get(sort_label, SortOrder.AMOUNT_DESC.value))
        sorted_claims = sort_claim_records(self.session.claims, sort_order)
        sorted_portals = (
            sort_claim_records(self.direct_portal_cards, sort_order)
            if self.show_portal_cards_var.get()
            else []
        )

        verified_sum = sum(
            (c.valuation.exact_amount for c in sorted_claims if c.valuation.exact_amount is not None),
            Decimal("0.00"),
        )
        est_sum = sum(
            (c.valuation.estimated_amount for c in sorted_claims if c.valuation.is_estimated and c.valuation.estimated_amount is not None),
            Decimal("0.00"),
        )
        self.totals_label.config(
            text=(
                f"{len(sorted_claims)} Verified Match(es) | "
                f"Exact: {format_usd(verified_sum)} | Est: {format_usd(est_sum)} | "
                f"{len(self.direct_portal_cards)} Portals"
            )
        )

        if not sorted_claims and not sorted_portals:
            empty = tk.Frame(self.results_inner, bg=BG_CARD, padx=20, pady=24, bd=1, relief=tk.SOLID)
            empty.pack(fill=tk.X, padx=4, pady=6)
            tk.Label(
                empty,
                text="Ready to search — enter strictly First Name and Last Name above, then click Run Live Search.",
                bg=BG_CARD,
                fg=FG_DARK,
                font=("Helvetica", 11, "bold"),
                anchor="w",
            ).pack(fill=tk.X)
            tk.Label(
                empty,
                text=(
                    "• Runs live zero-API-key queries across USASpending.gov Federal Payment Recipients, municipal/county Socrata unclaimed registries, HUD FHA Refunds, UK Bona Vacantia, Nova Scotia Unclaimed Estates, U.S. Copyright Public Records, and SEC Fair Funds.\n"
                    "• Displays direct clickable official portal cards for every selected state & all 45 query paths that require browser/CAPTCHA/SSN verification.\n"
                    "• Zero simulations, zero fake matches, zero dollar filtering."
                ),
                bg=BG_CARD,
                fg=FG_SUB,
                font=("Helvetica", 9),
                justify="left",
                anchor="w",
            ).pack(fill=tk.X, pady=(6, 0))
            return

        # Section 1: Verified Live API & Imported Official Matches
        sec1 = tk.Frame(self.results_inner, bg="#ECFDF5", padx=12, pady=6, bd=1, relief=tk.SOLID)
        sec1.pack(fill=tk.X, padx=4, pady=(4, 4))
        tk.Label(
            sec1,
            text=f"VERIFIED LIVE & IMPORTED EXACT-NAME MATCHES ({len(sorted_claims)})",
            bg="#ECFDF5",
            fg=ACCENT_EMERALD,
            font=("Helvetica", 10, "bold"),
            anchor="w",
        ).pack(fill=tk.X)

        if sorted_claims:
            for claim in sorted_claims:
                self._render_claim_card(claim, is_portal_card=False)
        else:
            tk.Label(
                self.results_inner,
                text="No exact-name matches returned from open unauthenticated public APIs for this name yet. Use the Direct Official Portals below to verify CAPTCHA/SSN-gated state & federal registries and import any confirmed claims.",
                bg=BG_CARD,
                fg=FG_SUB,
                font=("Helvetica", 9),
                anchor="w",
                justify="left",
                wraplength=760,
                padx=12,
                pady=10,
            ).pack(fill=tk.X, padx=4, pady=(0, 8))

        # Section 2: Direct Official State & 45-Path Portals to Verify (100% Transparent)
        if sorted_portals:
            sec2 = tk.Frame(self.results_inner, bg="#EFF6FF", padx=12, pady=6, bd=1, relief=tk.SOLID)
            sec2.pack(fill=tk.X, padx=4, pady=(10, 4))
            tk.Label(
                sec2,
                text=(
                    f"DIRECT OFFICIAL PORTALS & CUSTODIAN PATHS TO VERIFY ({len(sorted_portals)}) — "
                    "Not Yet Verified (CAPTCHA / Auth / No Central Public API)"
                ),
                bg="#EFF6FF",
                fg="#1E3A8A",
                font=("Helvetica", 10, "bold"),
                anchor="w",
                wraplength=760,
            ).pack(fill=tk.X)
            for portal_card in sorted_portals:
                self._render_claim_card(portal_card, is_portal_card=True)

        self.results_canvas.yview_moveto(0.0)

    def _render_claim_card(self, claim: ClaimRecord, is_portal_card: bool = False) -> None:
        """
        Render a single result card strictly enforcing the required left-aligned layout:
        1. Listing Title (left-aligned)
        2. Dollar Amount — visually noticeable directly underneath title, left-aligned
        3. Exact Source Evidence Hyperlink — directly underneath dollar amount, left-aligned
        """
        card = tk.Frame(self.results_inner, bg=BG_CARD, padx=16, pady=12, bd=1, relief=tk.SOLID)
        card.pack(fill=tk.X, padx=4, pady=6)

        # ROW 1: LISTING TITLE (Left-aligned)
        tk.Label(
            card,
            text=claim.listing_title,
            bg=BG_CARD,
            fg=FG_DARK,
            font=("Helvetica", 12, "bold"),
            anchor="w",
            justify="left",
            wraplength=760,
        ).pack(fill=tk.X, anchor="w")

        # ROW 2: DOLLAR AMOUNT — VISUALLY NOTICEABLE DIRECTLY UNDERNEATH TITLE, ALIGNED ON LEFT
        amt_color = ACCENT_EMERALD if not claim.valuation.is_estimated else ACCENT_AMBER
        tk.Label(
            card,
            text=claim.valuation.format_display_line(),
            bg=BG_CARD,
            fg=amt_color,
            font=("Helvetica", 16, "bold"),
            anchor="w",
            justify="left",
        ).pack(fill=tk.X, anchor="w", pady=(2, 2))

        # ROW 3: EXACT SOURCE HYPERLINK — DIRECTLY UNDERNEATH DOLLAR AMOUNT, ALIGNED ON LEFT
        link_lbl = tk.Label(
            card,
            text=claim.evidence_url,
            bg=BG_CARD,
            fg=LINK_BLUE,
            font=("Helvetica", 9, "underline"),
            anchor="w",
            justify="left",
            cursor="hand2",
            wraplength=760,
        )
        link_lbl.pack(fill=tk.X, anchor="w", pady=(0, 6))
        link_lbl.bind("<Button-1>", lambda _e, url=claim.evidence_url: webbrowser.open(url))

        # Estimation basis transparency note if undisclosed amount was estimated
        if claim.valuation.is_estimated and claim.valuation.estimation_basis:
            tk.Label(
                card,
                text=f"Transparency Note: {claim.valuation.estimation_basis}",
                bg="#FFFBEB",
                fg="#92400E",
                font=("Helvetica", 8),
                anchor="w",
                padx=6,
                pady=2,
            ).pack(fill=tk.X, anchor="w", pady=(0, 6))

        # Metadata & Auto-Matched Previous Address
        matched_prev, match_reason = self.session.profile.match_previous_address_for_claim(claim)
        attached_docs, missing_docs = self.session.vault.check_claim_readiness(claim)
        wrap_tag = " [Character-Wrap Unwrapped]" if claim.character_wrap_detected else ""
        mid_tag = f" (Middle: {claim.matched_middle})" if claim.matched_middle else ""

        meta_text = (
            f"Jurisdiction: {claim.jurisdiction}   |   Property ID: {claim.property_id}   |   Holder: {claim.holder_name}\n"
            f"Matched Owner: {claim.owner_name_normalized}{mid_tag}{wrap_tag}\n"
            f"Claim Difficulty: {claim.difficulty.label} (Score: {claim.difficulty.score}) — {claim.difficulty.explanation}\n"
            f"Auto-Matched Previous Address: {matched_prev.formatted_one_line() if matched_prev else 'Configure in Setup Wizard'} ({match_reason})\n"
            f"Vault Readiness: {len(attached_docs)}/{len(claim.difficulty.required_doc_keys)} required document(s) uploaded"
            + (f" — Missing: {', '.join(missing_docs)}" if missing_docs else " — READY TO CLAIM")
        )
        tk.Label(
            card,
            text=meta_text,
            bg=BG_SUBTLE,
            fg=FG_SUB,
            font=("Helvetica", 9),
            anchor="w",
            justify="left",
            padx=8,
            pady=6,
        ).pack(fill=tk.X, anchor="w", pady=(2, 8))

        # Action Buttons
        btn_row = tk.Frame(card, bg=BG_CARD)
        btn_row.pack(fill=tk.X, anchor="w")

        tk.Button(
            btn_row,
            text="Generate Auto-Filled Affidavit PDF",
            command=lambda c=claim: self._export_affidavit_pdf(c),
            bg="#1E3A8A",
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            btn_row,
            text="Stage Gmail Claim Draft (Human Approval)",
            command=lambda c=claim: self._stage_gmail_claim_draft(c),
            bg=ACCENT_EMERALD,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            btn_row,
            text="Open Exact Source Page",
            command=lambda url=claim.evidence_url: webbrowser.open(url),
            bg="#475569",
            fg="white",
            font=("Helvetica", 9),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT)

    # =========================================================================
    # TAB 2: 50 STATES & 45 PATHS TRANSPARENCY AUDIT MATRIX
    # =========================================================================
    def _build_audit_tab(self) -> None:
        bar = tk.Frame(self.tab_audit, bg=BG_PANEL, padx=12, pady=8)
        bar.pack(fill=tk.X)
        tk.Label(
            bar,
            text="100% Transparent Execution Audit — Every Selected State & All 45 Non-State Query Paths",
            fg=FG_LIGHT,
            bg=BG_PANEL,
            font=("Helvetica", 10, "bold"),
        ).pack(side=tk.LEFT)
        tk.Button(
            bar,
            text="Open Selected Official URL",
            command=self._open_selected_audit_url,
            bg=ACCENT_BLUE,
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Helvetica", 9, "bold"),
        ).pack(side=tk.RIGHT)

        cols = ("source_id", "source_name", "status", "matches", "scanned", "ms", "detail")
        self.audit_tree = ttk.Treeview(self.tab_audit, columns=cols, show="headings")
        headers = [
            ("source_id", "ID", 85),
            ("source_name", "Source / Query Path", 260),
            ("status", "Transparent Status", 170),
            ("matches", "Matches", 65),
            ("scanned", "Scanned", 70),
            ("ms", "Time (ms)", 70),
            ("detail", "Live Execution Detail & Official Portal Info", 520),
        ]
        for col_id, heading, width in headers:
            self.audit_tree.heading(col_id, text=heading)
            self.audit_tree.column(col_id, width=width, anchor="w")

        audit_scroll = ttk.Scrollbar(self.tab_audit, orient="vertical", command=self.audit_tree.yview)
        self.audit_tree.configure(yscrollcommand=audit_scroll.set)
        self.audit_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0), pady=8)
        audit_scroll.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 8), pady=8)
        self.audit_tree.bind("<Double-1>", lambda _e: self._open_selected_audit_url())

    def _render_audit_table(self) -> None:
        for row in self.audit_tree.get_children():
            self.audit_tree.delete(row)
        for rep in self.last_reports:
            self.audit_tree.insert(
                "",
                tk.END,
                iid=rep.source_id,
                values=(
                    rep.source_id,
                    rep.source_name,
                    rep.status.value,
                    rep.matches_found,
                    rep.raw_records_scanned,
                    rep.elapsed_ms,
                    rep.detail,
                ),
            )

    def _open_selected_audit_url(self) -> None:
        sel = self.audit_tree.selection()
        if not sel:
            return
        src = SOURCE_BY_ID.get(sel[0])
        if src:
            webbrowser.open(src.search_url_template or src.official_url)

    # =========================================================================
    # TAB 3: ONE-TIME SETUP WIZARD & PREDETERMINED PREVIOUS ADDRESSES (RAM-ONLY)
    # =========================================================================
    def _build_wizard_tab(self) -> None:
        wrap = tk.Frame(self.tab_wizard, bg=BG_SUBTLE, padx=16, pady=12)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text="One-Time Affidavit Setup Wizard (Held Strictly in RAM — Auto-Fills & Auto-Updates Every Claim)",
            bg=BG_SUBTLE,
            fg=FG_DARK,
            font=("Helvetica", 12, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        form = tk.LabelFrame(wrap, text="Claimant Personal Information Required for Affidavits", bg=BG_CARD, padx=12, pady=10)
        form.pack(fill=tk.X, pady=(0, 12))

        self.wiz_vars: dict[str, tk.StringVar] = {}
        fields = [
            ("first_name", "Legal First Name"),
            ("middle_name", "Middle Name / Initial (Optional)"),
            ("last_name", "Legal Last Name"),
            ("date_of_birth", "Date of Birth (YYYY-MM-DD)"),
            ("ssn_raw", "SSN (Masked, RAM-Only)"),
            ("drivers_license_number", "Driver's License #"),
            ("drivers_license_state", "DL Issuing State (2-letter)"),
            ("phone", "Phone Number"),
            ("email", "Email Address"),
            ("current_street", "Current Mailing Street"),
            ("current_city", "Current City"),
            ("current_state", "Current State"),
            ("current_zip", "Current ZIP"),
        ]
        for idx, (key, label) in enumerate(fields):
            r, c = idx // 3, (idx % 3) * 2
            tk.Label(form, text=label + ":", bg=BG_CARD, fg=FG_DARK, font=("Helvetica", 9)).grid(row=r, column=c, sticky="e", padx=6, pady=4)
            v = tk.StringVar()
            self.wiz_vars[key] = v
            show_char = "*" if key == "ssn_raw" else ""
            tk.Entry(form, textvariable=v, width=22, show=show_char).grid(row=r, column=c + 1, sticky="w", padx=(0, 10), pady=4)

        tk.Button(
            form,
            text="Apply & Auto-Update All Claims in RAM",
            command=self._save_wizard_to_ram,
            bg=ACCENT_BLUE,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=5,
        ).grid(row=5, column=0, columnspan=6, pady=(8, 2))

        # Predetermined Previous Addresses Panel
        addr_box = tk.LabelFrame(wrap, text="Predetermined Previous Addresses (Auto-Matched Per Individual Claim)", bg=BG_CARD, padx=12, pady=10)
        addr_box.pack(fill=tk.BOTH, expand=True)

        add_row = tk.Frame(addr_box, bg=BG_CARD)
        add_row.pack(fill=tk.X, pady=(0, 8))

        self.prev_street = tk.StringVar()
        self.prev_city = tk.StringVar()
        self.prev_state = tk.StringVar()
        self.prev_zip = tk.StringVar()
        self.prev_years = tk.StringVar()

        for lbl, var, w in [
            ("Street", self.prev_street, 24),
            ("City", self.prev_city, 14),
            ("State", self.prev_state, 6),
            ("ZIP", self.prev_zip, 9),
            ("Years (e.g. 2016-2020)", self.prev_years, 14),
        ]:
            tk.Label(add_row, text=lbl + ":", bg=BG_CARD, font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(4, 2))
            tk.Entry(add_row, textvariable=var, width=w).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            add_row,
            text="+ Add Previous Address",
            command=self._add_previous_address,
            bg=ACCENT_EMERALD,
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Helvetica", 9, "bold"),
        ).pack(side=tk.LEFT, padx=4)

        self.prev_addr_listbox = tk.Listbox(addr_box, height=7, font=("Helvetica", 9))
        self.prev_addr_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        tk.Button(
            addr_box,
            text="Remove Selected Previous Address",
            command=self._remove_previous_address,
            bg="#64748B",
            fg="white",
            relief=tk.FLAT,
            padx=8,
            pady=3,
            font=("Helvetica", 9),
        ).pack(anchor="w")

    def _save_wizard_to_ram(self) -> None:
        p = self.session.profile
        for key, var in self.wiz_vars.items():
            setattr(p, key, var.get().strip())
        # Auto-sync search name bar if empty
        if not self.first_name_var.get().strip() and p.first_name:
            self.first_name_var.set(p.first_name)
        if not self.last_name_var.get().strip() and p.last_name:
            self.last_name_var.set(p.last_name)
        self._render_results()
        messagebox.showinfo(
            "Wizard Applied (RAM-Only)",
            "Claimant personal details updated strictly in RAM.\nAll claim affidavits and matched previous addresses have auto-updated.",
        )

    def _add_previous_address(self) -> None:
        if not self.prev_street.get().strip() or not self.prev_state.get().strip():
            messagebox.showwarning("Incomplete Address", "Enter at least Street and State for the previous address.")
            return
        addr = PreviousAddress(
            street=self.prev_street.get().strip(),
            city=self.prev_city.get().strip(),
            state=self.prev_state.get().strip().upper(),
            zip_code=self.prev_zip.get().strip(),
            years_lived=self.prev_years.get().strip(),
        )
        self.session.profile.previous_addresses.append(addr)
        self.prev_addr_listbox.insert(tk.END, addr.formatted_one_line())
        for v in (self.prev_street, self.prev_city, self.prev_state, self.prev_zip, self.prev_years):
            v.set("")
        self._render_results()

    def _remove_previous_address(self) -> None:
        sel = self.prev_addr_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        self.prev_addr_listbox.delete(idx)
        del self.session.profile.previous_addresses[idx]
        self._render_results()

    # =========================================================================
    # TAB 4: IN-MEMORY DOCUMENT UPLOAD VAULT
    # =========================================================================
    def _build_vault_tab(self) -> None:
        wrap = tk.Frame(self.tab_vault, bg=BG_SUBTLE, padx=16, pady=12)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text="Requested Documents Upload Vault (RAM-Only — Driver's License, Social Security Card, Proof of Address, etc.)",
            bg=BG_SUBTLE,
            fg=FG_DARK,
            font=("Helvetica", 12, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        up_bar = tk.Frame(wrap, bg=BG_CARD, padx=12, pady=10, bd=1, relief=tk.SOLID)
        up_bar.pack(fill=tk.X, pady=(0, 10))

        tk.Label(up_bar, text="Document Type:", bg=BG_CARD, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        doc_choices = [f"{k} — {v[0]}" for k, v in DOCUMENT_CATALOG.items()] + ["custom_document — Other Supporting Document"]
        self.vault_doc_combo = ttk.Combobox(up_bar, state="readonly", width=52, values=doc_choices)
        self.vault_doc_combo.current(0)
        self.vault_doc_combo.pack(side=tk.LEFT, padx=(0, 10))

        tk.Button(
            up_bar,
            text="Upload Document into RAM...",
            command=self._upload_vault_document,
            bg=ACCENT_BLUE,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            up_bar,
            text="Remove & Zero Selected",
            command=self._remove_vault_document,
            bg=ACCENT_RED,
            fg="white",
            font=("Helvetica", 9),
            relief=tk.FLAT,
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT)

        self.vault_tree = ttk.Treeview(wrap, columns=("key", "label", "filename", "size", "mime"), show="headings")
        for cid, lbl, w in [
            ("key", "Doc Key", 160),
            ("label", "Document Category", 310),
            ("filename", "Filename (In RAM)", 240),
            ("size", "Size (Bytes)", 110),
            ("mime", "MIME Type", 160),
        ]:
            self.vault_tree.heading(cid, text=lbl)
            self.vault_tree.column(cid, width=w, anchor="w")
        self.vault_tree.pack(fill=tk.BOTH, expand=True)

    def _upload_vault_document(self) -> None:
        path = filedialog.askopenfilename(title="Select Supporting Document (Loaded Strictly into RAM)")
        if not path:
            return
        choice = self.vault_doc_combo.get()
        doc_key = choice.split(" — ")[0].strip()
        try:
            self.session.vault.upload_from_file(doc_key, path)
        except Exception as exc:
            messagebox.showerror("Upload Failed", str(exc))
            return
        self._refresh_vault_table()
        self._render_results()

    def _remove_vault_document(self) -> None:
        sel = self.vault_tree.selection()
        if not sel:
            return
        self.session.vault.remove(sel[0])
        self._refresh_vault_table()
        self._render_results()

    def _refresh_vault_table(self) -> None:
        for row in self.vault_tree.get_children():
            self.vault_tree.delete(row)
        for d in self.session.vault.list_documents():
            self.vault_tree.insert(
                "",
                tk.END,
                iid=d.doc_key,
                values=(d.doc_key, d.label, d.filename, f"{d.size_bytes:,}", d.mime_type),
            )

    # =========================================================================
    # TAB 5: GMAIL SYNC, HUMAN-IN-THE-LOOP APPROVALS, & RESPONSE ALARMS
    # =========================================================================
    def _build_gmail_tab(self) -> None:
        wrap = tk.Frame(self.tab_gmail, bg=BG_SUBTLE, padx=12, pady=10)
        wrap.pack(fill=tk.BOTH, expand=True)

        # Connection bar (Zero-Port OAuth 2.0 Bearer / PKCE)
        conn_box = tk.LabelFrame(wrap, text="Zero-Port Gmail API Connection (RAM-Only OAuth 2.0 — Zero Listening Ports)", bg=BG_CARD, padx=10, pady=8)
        conn_box.pack(fill=tk.X, pady=(0, 8))

        tk.Label(conn_box, text="OAuth 2.0 Access Token:", bg=BG_CARD, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        self.gmail_token_var = tk.StringVar()
        tk.Entry(conn_box, textvariable=self.gmail_token_var, width=42, show="*").pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            conn_box,
            text="Connect Gmail",
            command=self._connect_gmail,
            bg=ACCENT_BLUE,
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Helvetica", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            conn_box,
            text="Zero-Port PKCE Helper",
            command=self._open_pkce_helper,
            bg="#334155",
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Helvetica", 9),
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            conn_box,
            text="Poll Gmail for Agency Responses",
            command=self._poll_gmail_responses,
            bg=ACCENT_EMERALD,
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Helvetica", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.gmail_status_lbl = tk.Label(conn_box, text="Not Connected (Drafts stage locally until connected)", bg=BG_CARD, fg=ACCENT_AMBER, font=("Helvetica", 9, "bold"))
        self.gmail_status_lbl.pack(side=tk.RIGHT)

        # Split bottom: Left = Human-in-the-Loop Approval Queue | Right = Preview + Alarms
        split = ttk.PanedWindow(wrap, orient=tk.HORIZONTAL)
        split.pack(fill=tk.BOTH, expand=True)

        q_frame = tk.LabelFrame(split, text="Human-in-the-Loop Approval Queue (Nothing Sends Without Your Approval)", bg=BG_CARD, padx=8, pady=8)
        split.add(q_frame, weight=2)

        self.approval_tree = ttk.Treeview(q_frame, columns=("id", "kind", "to", "status", "attachments"), show="headings")
        for cid, lbl, w in [
            ("id", "Approval ID", 105),
            ("kind", "Type", 140),
            ("to", "Recipient", 190),
            ("status", "Status", 165),
            ("attachments", "Attachments", 90),
        ]:
            self.approval_tree.heading(cid, text=lbl)
            self.approval_tree.column(cid, width=w, anchor="w")
        self.approval_tree.pack(fill=tk.BOTH, expand=True)
        self.approval_tree.bind("<<TreeviewSelect>>", lambda _e: self._preview_selected_approval())

        q_btns = tk.Frame(q_frame, bg=BG_CARD, pady=6)
        q_btns.pack(fill=tk.X)
        tk.Button(
            q_btns,
            text="APPROVE & SEND VIA GMAIL",
            command=self._approve_and_send_selected,
            bg=ACCENT_EMERALD,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Button(
            q_btns,
            text="Reject / Discard Draft",
            command=self._reject_selected_approval,
            bg=ACCENT_RED,
            fg="white",
            font=("Helvetica", 9),
            relief=tk.FLAT,
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT)

        right_col = tk.Frame(split, bg=BG_SUBTLE)
        split.add(right_col, weight=2)

        prev_box = tk.LabelFrame(right_col, text="Draft / Prepared Reply Preview (Review Before Approving)", bg=BG_CARD, padx=8, pady=6)
        prev_box.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.email_preview_text = scrolledtext.ScrolledText(prev_box, height=13, font=("Courier", 9), state=tk.DISABLED)
        self.email_preview_text.pack(fill=tk.BOTH, expand=True)

        alarm_box = tk.LabelFrame(right_col, text="Active Response Alarms & Google Calendar Reminders", bg=BG_CARD, padx=8, pady=6)
        alarm_box.pack(fill=tk.BOTH, expand=True)
        self.alarm_tree = ttk.Treeview(alarm_box, columns=("alarm_id", "prop", "trigger", "status", "reason"), show="headings", height=7)
        for cid, lbl, w in [
            ("alarm_id", "Alarm ID", 100),
            ("prop", "Property ID", 105),
            ("trigger", "Trigger UTC", 130),
            ("status", "Status", 145),
            ("reason", "Alarm Details", 260),
        ]:
            self.alarm_tree.heading(cid, text=lbl)
            self.alarm_tree.column(cid, width=w, anchor="w")
        self.alarm_tree.pack(fill=tk.BOTH, expand=True)

    # =========================================================================
    # ACTIONS & DIALOGS
    # =========================================================================
    def _export_affidavit_pdf(self, claim: ClaimRecord) -> None:
        pdf_bytes, suggested_name = generate_claim_affidavit_pdf_bytes(
            claim, self.session.profile, self.session.vault
        )
        out_path = filedialog.asksaveasfilename(
            title="Save Auto-Filled Claim Affidavit PDF",
            initialfile=suggested_name,
            defaultextension=".pdf",
            filetypes=[("PDF Document", "*.pdf")],
        )
        if not out_path:
            return
        with open(out_path, "wb") as fh:
            fh.write(pdf_bytes)
        messagebox.showinfo("Affidavit Generated", f"Auto-filled Claim Form & Sworn Affidavit saved to:\n{out_path}")

    def _stage_gmail_claim_draft(self, claim: ClaimRecord) -> None:
        to_email = claim.agency_email
        if not to_email:
            dlg = tk.Toplevel(self)
            dlg.title("Recipient Agency Email")
            dlg.geometry("460x140")
            tk.Label(dlg, text=f"Enter official claims email for {claim.source_name}:", pady=8).pack()
            var = tk.StringVar()
            tk.Entry(dlg, textvariable=var, width=48).pack(pady=4)
            confirmed = {"ok": False}

            def _ok() -> None:
                confirmed["ok"] = True
                dlg.destroy()

            tk.Button(dlg, text="Stage Draft (Human Approval Required)", command=_ok, bg=ACCENT_EMERALD, fg="white", relief=tk.FLAT, padx=10, pady=4).pack(pady=8)
            self.wait_window(dlg)
            if not confirmed["ok"]:
                return
            to_email = var.get().strip()

        try:
            approval, alarm = self.gmail.prepare_claim_submission_draft(
                claim=claim,
                profile=self.session.profile,
                vault=self.session.vault,
                override_to_email=to_email,
                sync_to_gmail_drafts=self.gmail.is_connected,
                create_calendar_alarm=self.gmail.is_connected,
            )
        except Exception as exc:
            messagebox.showerror("Draft Error", str(exc))
            return

        self._refresh_gmail_tables()
        self._render_progress_tab()
        self._auto_save_active_profile()
        self.notebook.select(self.tab_gmail)
        messagebox.showinfo(
            "Staged for Human Approval",
            f"Approval ID: {approval.approval_id}\n"
            f"Alarm Armed: {alarm.alarm_id}\n"
            f"Attachments: {', '.join(approval.attachment_names)}\n\n"
            "Review the draft in Tab 5 and click 'APPROVE & SEND VIA GMAIL' when ready.",
        )

    def _connect_gmail(self) -> None:
        token = self.gmail_token_var.get().strip()
        try:
            email_addr = self.gmail.connect_with_access_token(token)
        except Exception as exc:
            messagebox.showerror("Gmail Connection Failed", str(exc))
            return
        self.session.gmail_access_token = token
        self.session.gmail_user_email = email_addr
        self.gmail_status_lbl.config(text=f"Connected: {email_addr} (Zero Ports)", fg=ACCENT_EMERALD)
        messagebox.showinfo("Gmail Connected", f"Connected to {email_addr} via zero-port HTTPS OAuth 2.0.")

    def _open_pkce_helper(self) -> None:
        dlg = tk.Toplevel(self)
        dlg.title("Zero-Port Google OAuth 2.0 PKCE Helper")
        dlg.geometry("620x320")
        tk.Label(dlg, text="Step 1: Enter your Google Cloud OAuth Desktop Client ID (and optional secret):").pack(anchor="w", padx=12, pady=(10, 2))
        cid_var = tk.StringVar()
        csec_var = tk.StringVar()
        code_var = tk.StringVar()
        f1 = tk.Frame(dlg)
        f1.pack(fill=tk.X, padx=12)
        tk.Label(f1, text="Client ID:").grid(row=0, column=0, sticky="w")
        tk.Entry(f1, textvariable=cid_var, width=56).grid(row=0, column=1, padx=6, pady=2)
        tk.Label(f1, text="Client Secret (opt):").grid(row=1, column=0, sticky="w")
        tk.Entry(f1, textvariable=csec_var, width=56, show="*").grid(row=1, column=1, padx=6, pady=2)

        def _launch_auth() -> None:
            if not cid_var.get().strip():
                messagebox.showwarning("Client ID Required", "Enter your Google Cloud OAuth Client ID first.")
                return
            url, verifier = build_pkce_auth_url(cid_var.get())
            self._pkce_verifier = verifier
            webbrowser.open(url)

        tk.Button(dlg, text="Open Google Sign-In in Browser (Zero Local Ports)", command=_launch_auth, bg=ACCENT_BLUE, fg="white", relief=tk.FLAT, padx=10, pady=5).pack(pady=8)
        tk.Label(dlg, text="Step 2: Paste the Authorization Code returned by Google:").pack(anchor="w", padx=12)
        tk.Entry(dlg, textvariable=code_var, width=64).pack(padx=12, pady=4)

        def _exchange() -> None:
            try:
                tok = exchange_pkce_code_for_token(cid_var.get(), csec_var.get(), code_var.get(), self._pkce_verifier)
                self.gmail_token_var.set(tok)
                dlg.destroy()
                self._connect_gmail()
            except Exception as exc:
                messagebox.showerror("Token Exchange Failed", str(exc))

        tk.Button(dlg, text="Exchange Code & Connect Gmail", command=_exchange, bg=ACCENT_EMERALD, fg="white", relief=tk.FLAT, padx=12, pady=5).pack(pady=8)

    def _poll_gmail_responses(self, silent_if_empty: bool = False) -> None:
        if not self.gmail.is_connected:
            if not silent_if_empty:
                messagebox.showwarning("Gmail Not Connected", "Connect Gmail with your OAuth 2.0 access token first.")
            return
        claims_map = {c.property_id: c for c in self.session.claims}
        if not claims_map:
            if not silent_if_empty:
                messagebox.showinfo("No Tracked Claims", "Search or import claims before polling Gmail for responses.")
            return
        try:
            responses, prepared = self.gmail.poll_gmail_for_responses(
                claims_map, self.session.profile, self.session.vault
            )
        except Exception as exc:
            if not silent_if_empty:
                messagebox.showerror("Gmail Poll Error", str(exc))
            return

        self.last_daily_check_iso = datetime.now(timezone.utc).isoformat()
        self._refresh_gmail_tables()
        self._render_progress_tab()
        self._auto_save_active_profile()

        if responses:
            self.bell()  # Audible OS alarm notification
            messagebox.showinfo(
                "AGENCY RESPONSE ALARM!",
                f"{len(responses)} new agency response(s) detected!\n"
                f"{len(prepared)} automated prepared reply draft(s) created (locked behind Human-in-the-Loop approval) and claim progress bars updated.",
            )
        elif not silent_if_empty:
            messagebox.showinfo("Gmail Poll Complete", "Checked Gmail — no new agency responses matching tracked Property IDs yet.")

    def _refresh_gmail_tables(self) -> None:
        for row in self.approval_tree.get_children():
            self.approval_tree.delete(row)
        for apr in self.gmail.pending_approvals.values():
            self.approval_tree.insert(
                "",
                tk.END,
                iid=apr.approval_id,
                values=(apr.approval_id, apr.email_kind, apr.to_email, apr.status, len(apr.attachment_names)),
            )

        for row in self.alarm_tree.get_children():
            self.alarm_tree.delete(row)
        for alm in self.gmail.alarms.values():
            self.alarm_tree.insert(
                "",
                tk.END,
                iid=alm.alarm_id,
                values=(
                    alm.alarm_id,
                    alm.property_id,
                    alm.trigger_at.strftime("%Y-%m-%d %H:%M"),
                    alm.status,
                    alm.reason,
                ),
            )

    def _preview_selected_approval(self) -> None:
        sel = self.approval_tree.selection()
        if not sel:
            return
        apr = self.gmail.pending_approvals.get(sel[0])
        if not apr:
            return
        text = (
            f"Approval ID: {apr.approval_id}  [{apr.status}]\n"
            f"Type:        {apr.email_kind}\n"
            f"To:          {apr.to_email}\n"
            f"Subject:     {apr.subject}\n"
            f"Attachments: {', '.join(apr.attachment_names) or 'None'}\n"
            f"Gmail Draft: {apr.gmail_draft_id or '(Local RAM draft — connect Gmail to sync)'}\n"
            + ("-" * 72)
            + "\n"
            + apr.body_text
        )
        self.email_preview_text.config(state=tk.NORMAL)
        self.email_preview_text.delete("1.0", tk.END)
        self.email_preview_text.insert("1.0", text)
        self.email_preview_text.config(state=tk.DISABLED)

    def _approve_and_send_selected(self) -> None:
        sel = self.approval_tree.selection()
        if not sel:
            return
        apr = self.gmail.pending_approvals.get(sel[0])
        if not apr:
            return
        ok = messagebox.askyesno(
            "Mandatory Human-in-the-Loop Approval",
            f"Confirm sending this email via Gmail?\n\nTo: {apr.to_email}\nSubject: {apr.subject}\nAttachments: {', '.join(apr.attachment_names)}",
        )
        if not ok:
            return
        matched_claim = next((c for c in self.session.claims if c.record_id == apr.claim_record_id), None)
        try:
            sent = self.gmail.send_approved_email(apr.approval_id, human_confirmed=True, claim=matched_claim)
        except Exception as exc:
            messagebox.showerror("Send Blocked / Failed", str(exc))
            return
        self._refresh_gmail_tables()
        self._preview_selected_approval()
        self._render_progress_tab()
        self._auto_save_active_profile()
        messagebox.showinfo("Email Sent via Gmail", f"Approved email sent!\nGmail Message ID: {sent.gmail_sent_message_id}")

    def _reject_selected_approval(self) -> None:
        sel = self.approval_tree.selection()
        if not sel:
            return
        self.gmail.reject_pending_email(sel[0])
        self._refresh_gmail_tables()
        self._preview_selected_approval()

    def _open_api_keys_dialog(self) -> None:
        dlg = tk.Toplevel(self)
        dlg.title("API Keys & Custom Query Path Endpoints (RAM-Only)")
        dlg.geometry("680x360")
        tk.Label(dlg, text="All keys are held strictly in RAM and never saved to disk.", font=("Helvetica", 9, "bold"), fg=ACCENT_EMERALD).pack(anchor="w", padx=12, pady=(10, 6))

        f = tk.Frame(dlg, padx=12)
        f.pack(fill=tk.X)
        tk.Label(f, text="Socrata Open Data App Token (Optional):").grid(row=0, column=0, sticky="w", pady=4)
        soc_var = tk.StringVar(value=self.search_config.socrata_app_token)
        tk.Entry(f, textvariable=soc_var, width=48, show="*").grid(row=0, column=1, padx=6, pady=4)

        tk.Label(f, text="Add Custom Live JSON API for Any State or 45-Path ID:", font=("Helvetica", 9, "bold")).grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 4))
        src_var = tk.StringVar(value="PATH-04")
        url_var = tk.StringVar()
        key_var = tk.StringVar()
        hdr_var = tk.StringVar(value="X-API-Key")

        tk.Label(f, text="Source ID (e.g. STATE-CA or PATH-04):").grid(row=2, column=0, sticky="w")
        tk.Entry(f, textvariable=src_var, width=22).grid(row=2, column=1, sticky="w", padx=6, pady=2)
        tk.Label(f, text="HTTPS JSON Endpoint URL:").grid(row=3, column=0, sticky="w")
        tk.Entry(f, textvariable=url_var, width=48).grid(row=3, column=1, sticky="w", padx=6, pady=2)
        tk.Label(f, text="API Key:").grid(row=4, column=0, sticky="w")
        tk.Entry(f, textvariable=key_var, width=48, show="*").grid(row=4, column=1, sticky="w", padx=6, pady=2)
        tk.Label(f, text="API Key Header Name:").grid(row=5, column=0, sticky="w")
        tk.Entry(f, textvariable=hdr_var, width=28).grid(row=5, column=1, sticky="w", padx=6, pady=2)

        def _save() -> None:
            self.search_config.socrata_app_token = soc_var.get().strip()
            if url_var.get().strip():
                sid = src_var.get().strip().upper()
                self.search_config.custom_endpoints[sid] = CustomApiEndpointConfig(
                    source_id=sid,
                    endpoint_url=url_var.get().strip(),
                    api_key=key_var.get().strip(),
                    api_key_header=hdr_var.get().strip() or "X-API-Key",
                )
            dlg.destroy()
            messagebox.showinfo("API Keys Updated", "API configuration applied strictly in RAM.")

        tk.Button(dlg, text="Save API Configuration in RAM", command=_save, bg=ACCENT_BLUE, fg="white", relief=tk.FLAT, padx=14, pady=6, font=("Helvetica", 9, "bold")).pack(pady=14)

    def _open_import_dialog(self) -> None:
        try:
            query = validate_name_input(self.first_name_var.get(), self.last_name_var.get())
        except ValueError as exc:
            messagebox.showerror("Enter Valid First & Last Name First", str(exc))
            return

        dlg = tk.Toplevel(self)
        dlg.title("Import Verified Official Portal Record (Strict Exact-Name Enforced)")
        dlg.geometry("620x460")

        top = tk.Frame(dlg, padx=12, pady=8)
        top.pack(fill=tk.X)
        tk.Button(
            top,
            text="Bulk Import Official CSV / JSON File...",
            command=lambda: self._bulk_import_file(query, dlg),
            bg="#0F766E",
            fg="white",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Helvetica", 9, "bold"),
        ).pack(side=tk.LEFT)

        form = tk.Frame(dlg, padx=12, pady=4)
        form.pack(fill=tk.BOTH, expand=True)

        vars_map: dict[str, tk.StringVar] = {}
        spec = [
            ("source_id", "Source ID (e.g. STATE-CA, PATH-06)", "STATE-CA"),
            ("owner_name", "Owner Name on Official Portal", query.display_name),
            ("listing_title", "Listing Title", ""),
            ("amount", "Exact Dollar Amount or Bracket (e.g. $142.50 or Over $100)", ""),
            ("evidence_url", "Exact Source Evidence URL (https://...)", ""),
            ("holder_name", "Holder / Reporting Institution", ""),
            ("property_id", "Official Property / Reference ID", ""),
            ("address", "Reported Street Address", ""),
            ("city", "Reported City", ""),
            ("state", "Reported State", ""),
            ("zip", "Reported ZIP", ""),
            ("docs", "Required Docs (semicolon-sep keys, e.g. drivers_license;ssn_card)", "drivers_license"),
        ]
        for r, (k, lbl, default) in enumerate(spec):
            tk.Label(form, text=lbl + ":", font=("Helvetica", 9)).grid(row=r, column=0, sticky="e", padx=6, pady=3)
            v = tk.StringVar(value=default)
            vars_map[k] = v
            tk.Entry(form, textvariable=v, width=42).grid(row=r, column=1, sticky="w", pady=3)

        def _do_import() -> None:
            docs = [d.strip() for d in vars_map["docs"].get().split(";") if d.strip()]
            rec, msg = import_verified_record(
                query=query,
                source_id=vars_map["source_id"].get().strip().upper(),
                owner_name_raw=vars_map["owner_name"].get(),
                listing_title=vars_map["listing_title"].get(),
                raw_amount=vars_map["amount"].get(),
                evidence_url=vars_map["evidence_url"].get(),
                holder_name=vars_map["holder_name"].get(),
                property_id=vars_map["property_id"].get(),
                reported_address=vars_map["address"].get(),
                reported_city=vars_map["city"].get(),
                reported_state=vars_map["state"].get(),
                reported_zip=vars_map["zip"].get(),
                required_doc_keys=docs,
            )
            if not rec:
                messagebox.showerror("Import Rejected", msg)
                return
            self.session.claims.append(rec)
            self._render_results()
            dlg.destroy()

        tk.Button(dlg, text="Verify Exact Match & Add Record", command=_do_import, bg=ACCENT_BLUE, fg="white", relief=tk.FLAT, padx=14, pady=6, font=("Helvetica", 9, "bold")).pack(pady=8)

    def _bulk_import_file(self, query: ValidatedNameQuery, parent_dlg: tk.Toplevel) -> None:
        path = filedialog.askopenfilename(
            title="Select Official Portal CSV or JSON Export",
            filetypes=[("CSV / JSON Exports", "*.csv *.json"), ("All files", "*.*")],
        )
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw_text = fh.read()
        if path.lower().endswith(".json"):
            accepted, rejected, _ = import_records_from_json_text(query, raw_text)
        else:
            accepted, rejected, _ = import_records_from_csv_text(query, raw_text)
        self.session.claims.extend(accepted)
        self._render_results()
        parent_dlg.destroy()
        messagebox.showinfo(
            "Official Export Imported",
            f"Accepted {len(accepted)} exact First + Last Name match(es).\nRejected {rejected} non-matching row(s).",
        )

    def _handle_secure_wipe(self) -> None:
        ok = messagebox.askyesno(
            "Complete & Securely Wipe All RAM",
            "Wipe all personal wizard information, previous addresses, uploaded ID/SSN documents, OAuth tokens, and cached claim results from RAM?\n\n"
            "(Any drafts and alarms already synced into your Gmail & Google Calendar remain safely inside your Google account.)",
        )
        if not ok:
            return
        stats = self.session.wipe_all()
        self.gmail.wipe_all()
        for v in self.wiz_vars.values():
            v.set("")
        self.gmail_token_var.set("")
        self.prev_addr_listbox.delete(0, tk.END)
        self.gmail_status_lbl.config(text="Wiped & Disconnected", fg=ACCENT_AMBER)
        self._refresh_vault_table()
        self._refresh_gmail_tables()
        self._render_results()
        self._render_progress_tab()
        messagebox.showinfo(
            "Session Securely Wiped",
            f"All sensitive RAM zeroed ({stats['documents_wiped']} document(s), {stats['claims_cleared']} claim(s)).",
        )

    # =========================================================================
    # TAB 6: CLAIM PROGRESS BARS & DAILY EMAIL RESPONSE CHECKER
    # =========================================================================
    def _build_progress_tab(self) -> None:
        wrap = tk.Frame(self.tab_progress, bg=BG_SUBTLE, padx=12, pady=10)
        wrap.pack(fill=tk.BOTH, expand=True)

        # Daily Email Check & Overall Progress Header
        top_box = tk.Frame(wrap, bg=BG_CARD, padx=12, pady=10, bd=1, relief=tk.SOLID)
        top_box.pack(fill=tk.X, pady=(0, 8))

        row1 = tk.Frame(top_box, bg=BG_CARD)
        row1.pack(fill=tk.X)
        tk.Label(
            row1,
            text="Claim Progress Dashboard & Automated Daily Gmail Response Check",
            bg=BG_CARD,
            fg=FG_DARK,
            font=("Helvetica", 11, "bold"),
        ).pack(side=tk.LEFT)

        tk.Button(
            row1,
            text="Check Gmail Responses Now",
            command=lambda: self._poll_gmail_responses(silent_if_empty=False),
            bg=ACCENT_EMERALD,
            fg="white",
            font=("Helvetica", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

        tk.Checkbutton(
            row1,
            text="Auto-Check Gmail Every 24 Hours",
            variable=self.daily_check_enabled,
            command=self._auto_save_active_profile,
            bg=BG_CARD,
            fg=FG_DARK,
            font=("Helvetica", 9),
        ).pack(side=tk.RIGHT, padx=(0, 12))

        row2 = tk.Frame(top_box, bg=BG_CARD, pady=6)
        row2.pack(fill=tk.X)
        tk.Label(row2, text="Overall Portfolio Recovery Progress:", bg=BG_CARD, fg=FG_SUB, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, padx=(0, 8))
        self.overall_prog_bar = ttk.Progressbar(row2, mode="determinate", maximum=100, length=320)
        self.overall_prog_bar.pack(side=tk.LEFT, padx=(0, 10))
        self.overall_prog_lbl = tk.Label(row2, text="0% — 0 Tracked Claims", bg=BG_CARD, fg=ACCENT_BLUE, font=("Helvetica", 9, "bold"))
        self.overall_prog_lbl.pack(side=tk.LEFT)

        self.daily_check_status_lbl = tk.Label(
            row2,
            text="Last Daily Gmail Check: Never (Connect Gmail in Tab 5 to enable daily sync)",
            bg=BG_CARD,
            fg=FG_SUB,
            font=("Helvetica", 9),
        )
        self.daily_check_status_lbl.pack(side=tk.RIGHT)

        # Scrollable Per-Claim Progress Bars Canvas
        self.progress_canvas = tk.Canvas(wrap, bg=BG_SUBTLE, highlightthickness=0)
        p_scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.progress_canvas.yview)
        self.progress_inner = tk.Frame(self.progress_canvas, bg=BG_SUBTLE)
        self.progress_inner.bind("<Configure>", lambda e: self.progress_canvas.configure(scrollregion=self.progress_canvas.bbox("all")))
        self._progress_window = self.progress_canvas.create_window((0, 0), window=self.progress_inner, anchor="nw")
        self.progress_canvas.bind("<Configure>", lambda e: self.progress_canvas.itemconfig(self._progress_window, width=e.width))
        self.progress_canvas.configure(yscrollcommand=p_scroll.set)
        self.progress_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        p_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self._render_progress_tab()

    def _render_progress_tab(self) -> None:
        if not hasattr(self, "progress_inner"):
            return
        for child in self.progress_inner.winfo_children():
            child.destroy()

        last_chk_txt = self.last_daily_check_iso[:19].replace("T", " ") + " UTC" if self.last_daily_check_iso else "Never"
        self.daily_check_status_lbl.config(text=f"Last Daily Gmail Check: {last_chk_txt}")

        claims = self.session.claims
        if not claims:
            self.overall_prog_bar["value"] = 0
            self.overall_prog_lbl.config(text="0% — 0 Tracked Claims")
            empty = tk.Frame(self.progress_inner, bg=BG_CARD, padx=18, pady=20, bd=1, relief=tk.SOLID)
            empty.pack(fill=tk.X, padx=4, pady=6)
            tk.Label(
                empty,
                text="No tracked claims yet. Run a Live Search or Import Verified Official Records in Tab 1 — each claim will appear here with its own 0%–100% progress bar and daily Gmail update log.",
                bg=BG_CARD,
                fg=FG_SUB,
                font=("Helvetica", 10),
                anchor="w",
                wraplength=920,
            ).pack(fill=tk.X)
            return

        avg_pct = int(sum(c.progress_percent for c in claims) / len(claims))
        self.overall_prog_bar["value"] = avg_pct
        self.overall_prog_lbl.config(text=f"{avg_pct}% Average Progress across {len(claims)} Tracked Claim(s)")

        for claim in claims:
            # Automatically bump from DISCOVERED (15%) -> DOCS_READY (30%) when all required docs are uploaded
            _, missing_docs = self.session.vault.check_claim_readiness(claim)
            if claim.progress_stage == ClaimProgressStage.DISCOVERED and not missing_docs and self.session.profile.first_name:
                claim.advance_progress(ClaimProgressStage.DOCS_READY, "All required documents uploaded & Setup Wizard filled.")

            card = tk.Frame(self.progress_inner, bg=BG_CARD, padx=14, pady=10, bd=1, relief=tk.SOLID)
            card.pack(fill=tk.X, padx=4, pady=6)

            hdr = tk.Frame(card, bg=BG_CARD)
            hdr.pack(fill=tk.X)
            tk.Label(hdr, text=claim.listing_title, bg=BG_CARD, fg=FG_DARK, font=("Helvetica", 11, "bold"), anchor="w").pack(side=tk.LEFT)
            tk.Label(hdr, text=claim.valuation.format_display_line(), bg=BG_CARD, fg=ACCENT_EMERALD, font=("Helvetica", 11, "bold")).pack(side=tk.RIGHT)

            # Per-claim progress bar
            pb_row = tk.Frame(card, bg=BG_CARD, pady=6)
            pb_row.pack(fill=tk.X)
            pb = ttk.Progressbar(pb_row, mode="determinate", maximum=100, value=claim.progress_percent, length=420)
            pb.pack(side=tk.LEFT, padx=(0, 10))
            tk.Label(pb_row, text=claim.progress_label, bg=BG_CARD, fg=ACCENT_BLUE, font=("Helvetica", 9, "bold")).pack(side=tk.LEFT)

            matched_prev, _ = self.session.profile.match_previous_address_for_claim(claim)
            info_txt = (
                f"Property ID: {claim.property_id}  |  Difficulty: {claim.difficulty.label}  |  "
                f"Last Gmail Check: {claim.last_checked_iso or 'Pending'}  |  "
                f"Pre-Filled Prior Address: {matched_prev.formatted_one_line() if matched_prev else 'None set'}"
            )
            tk.Label(card, text=info_txt, bg=BG_SUBTLE, fg=FG_SUB, font=("Helvetica", 9), anchor="w", padx=6, pady=4).pack(fill=tk.X, pady=(2, 6))

            if claim.progress_history:
                hist_lines = [f"• [{ev.timestamp_iso}] {ev.stage}: {ev.summary}" for ev in claim.progress_history[-4:]]
                tk.Label(card, text="\n".join(hist_lines), bg=BG_CARD, fg=FG_SUB, font=("Helvetica", 8), anchor="w", justify="left").pack(fill=tk.X, pady=(0, 6))

            actions = tk.Frame(card, bg=BG_CARD)
            actions.pack(fill=tk.X)
            tk.Button(
                actions,
                text="Mark Submitted on Portal (65%)",
                command=lambda c=claim: self._advance_claim_stage(c, ClaimProgressStage.SUBMITTED, "Marked submitted via official portal."),
                bg=ACCENT_BLUE,
                fg="white",
                font=("Helvetica", 9, "bold"),
                relief=tk.FLAT,
                padx=8,
                pady=3,
            ).pack(side=tk.LEFT, padx=(0, 6))
            tk.Button(
                actions,
                text="Mark Approved / Payment Issued (90%)",
                command=lambda c=claim: self._advance_claim_stage(c, ClaimProgressStage.APPROVED_PAYMENT, "Agency approved claim / payment issued."),
                bg="#0F766E",
                fg="white",
                font=("Helvetica", 9, "bold"),
                relief=tk.FLAT,
                padx=8,
                pady=3,
            ).pack(side=tk.LEFT, padx=(0, 6))
            tk.Button(
                actions,
                text="Mark Funds Received (100%)",
                command=lambda c=claim: self._advance_claim_stage(c, ClaimProgressStage.PAID_CLOSED, "Funds received and claim closed."),
                bg=ACCENT_EMERALD,
                fg="white",
                font=("Helvetica", 9, "bold"),
                relief=tk.FLAT,
                padx=8,
                pady=3,
            ).pack(side=tk.LEFT, padx=(0, 6))
            tk.Button(
                actions,
                text="Affidavit PDF",
                command=lambda c=claim: self._export_affidavit_pdf(c),
                bg="#334155",
                fg="white",
                font=("Helvetica", 9),
                relief=tk.FLAT,
                padx=8,
                pady=3,
            ).pack(side=tk.LEFT)

    def _advance_claim_stage(self, claim: ClaimRecord, stage: ClaimProgressStage, note: str) -> None:
        claim.advance_progress(stage, note)
        self._render_progress_tab()
        self._auto_save_active_profile()

    def _daily_check_tick(self) -> None:
        """Runs every 60 seconds; automatically polls Gmail once every 24 hours when connected."""
        try:
            if (
                self.daily_check_enabled.get()
                and self.gmail.is_connected
                and self.session.claims
                and is_daily_check_due(self.last_daily_check_iso, interval_hours=24)
            ):
                self._poll_gmail_responses(silent_if_empty=True)
        finally:
            self.after(60_000, self._daily_check_tick)

    # =========================================================================
    # NAMED LOCAL USER PROFILES (NO SQL / NO FIREBASE)
    # =========================================================================
    def _resolve_profile_name(self) -> str:
        typed = self.profile_combo.get().strip()
        if typed:
            return typed
        if self.session.profile.full_legal_name.strip():
            return self.session.profile.full_legal_name.strip()
        fn = self.first_name_var.get().strip()
        ln = self.last_name_var.get().strip()
        if fn and ln:
            return f"{fn} {ln}"
        return self.active_profile_name

    def _save_named_profile(self) -> None:
        # Sync current wizard inputs before saving
        for key, var in self.wiz_vars.items():
            if var.get().strip():
                setattr(self.session.profile, key, var.get().strip())
        pname = self._resolve_profile_name()
        if not pname:
            messagebox.showwarning("Profile Name Needed", "Enter your First & Last Name (or type a profile name) before saving.")
            return
        try:
            saved_path = self.profile_manager.save_profile(
                profile_name=pname,
                session=self.session,
                gmail=self.gmail,
                last_daily_check_iso=self.last_daily_check_iso,
                daily_check_enabled=self.daily_check_enabled.get(),
            )
        except Exception as exc:
            messagebox.showerror("Profile Save Failed", str(exc))
            return
        self.active_profile_name = pname
        self.profile_combo["values"] = self.profile_manager.list_profiles()
        self.profile_combo.set(pname)
        self.profile_status_lbl.config(text=f"Saved Profile: {pname} ({saved_path.parent})")
        messagebox.showinfo("Profile Saved Locally", f"Saved complete profile under '{pname}' at:\n{saved_path}")

    def _auto_save_active_profile(self) -> None:
        if not self.active_profile_name:
            return
        try:
            self.profile_manager.save_profile(
                profile_name=self.active_profile_name,
                session=self.session,
                gmail=self.gmail,
                last_daily_check_iso=self.last_daily_check_iso,
                daily_check_enabled=self.daily_check_enabled.get(),
            )
        except Exception:
            pass

    def _load_selected_profile(self) -> None:
        pname = self.profile_combo.get().strip()
        if not pname:
            messagebox.showwarning("Select a Profile", "Choose a saved profile name from the dropdown first.")
            return
        try:
            meta = self.profile_manager.load_profile(pname, self.session, self.gmail)
        except Exception as exc:
            messagebox.showerror("Profile Load Failed", str(exc))
            return

        self.active_profile_name = meta["profile_display_name"]
        self.last_daily_check_iso = meta.get("last_daily_check_iso", "")
        self.daily_check_enabled.set(bool(meta.get("daily_check_enabled", True)))

        # Populate Wizard + Search Name fields + Previous Addresses list
        for key, var in self.wiz_vars.items():
            var.set(str(getattr(self.session.profile, key, "") or ""))
        if self.session.profile.first_name:
            self.first_name_var.set(self.session.profile.first_name)
        if self.session.profile.last_name:
            self.last_name_var.set(self.session.profile.last_name)

        self.prev_addr_listbox.delete(0, tk.END)
        for addr in self.session.profile.previous_addresses:
            self.prev_addr_listbox.insert(tk.END, addr.formatted_one_line())

        self._refresh_vault_table()
        self._refresh_gmail_tables()
        self._render_results()
        self._render_progress_tab()
        self.profile_status_lbl.config(
            text=f"Loaded Profile: {self.active_profile_name} ({meta['claims_loaded']} claims, {meta['documents_loaded']} docs)"
        )

    def _delete_selected_profile(self) -> None:
        pname = self.profile_combo.get().strip() or self.active_profile_name
        if not pname:
            return
        ok = messagebox.askyesno(
            "Securely Delete Saved Profile",
            f"Overwrite and permanently delete the local profile folder for '{pname}'?",
        )
        if not ok:
            return
        self.profile_manager.delete_profile(pname)
        if self.active_profile_name == pname:
            self.active_profile_name = ""
        self.profile_combo["values"] = self.profile_manager.list_profiles()
        self.profile_combo.set("")
        self.profile_status_lbl.config(text=f"Deleted saved profile '{pname}'.")

    def _wipe_on_exit(self) -> None:
        self._auto_save_active_profile()
        self.session.wipe_all()
        self.gmail.wipe_all()

    def _on_close(self) -> None:
        self._wipe_on_exit()
        self.destroy()


def launch_desktop_app() -> None:
    app = UnclaimedPropertyDesktopApp()
    app.mainloop()
