"""
Guest-Only Playwright Unclaimed Property Runner with Human-in-the-Loop CAPTCHA Queue.

Core guarantees:
- STRICT GUEST MODE ("Get in and Get Out"): Every run launches a fresh, ephemeral
  `browser.new_context()` with zero saved logins, zero cookies, zero accounts created,
  and destroys the context immediately when the queue empties.
- BROAD SEARCH ENFORCEMENT: Strictly pre-fills ONLY First Name, Last Name, and
  "Search All States" (when available). NEVER fills City, County, or ZIP so results
  are never artificially narrowed.
- DYNAMIC PORTAL ROUTING: Maps the user's selected states to the minimum required
  official portals:
    * MissingMoney.com covers ~42+ participating NAUPA states in a single pass.
    * Holdout / direct state portals (TX, CA, NY, IL, GA, DE, HI) are queued ONLY
      if those states are selected (or if "All States" is selected).
    * Selected official non-state web portals (e.g., FDIC, U.S. Bankruptcy Courts,
      VA Life Insurance) are included when checked.
- DUAL EXECUTION PATH (ZERO CAPTCHA BYPASS):
    * No CAPTCHA detected -> Plug-and-play guest submission, DOM result extraction,
      strict exact First + Last Name matching, state filtering, and immediate tab close.
    * CAPTCHA detected -> Immediately pauses that tab, adds it ONLY to the Human
      CAPTCHA Queue, brings that visible Chromium tab to the front, and waits for
      the human user to complete verification in real time. Once verified and results
      appear, extracts matches, closes the tab, and advances to the next queued tab
      until the queue is empty.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .matching import ValidatedNameQuery
from .models import ClaimRecord, SourceAccessMode, SourceDefinition
from .portal_queue import (
    EXTRACT_VISIBLE_TABLE_JS,
    QueuePortalItem,
    build_form_prefill_js,
    parse_captured_visible_rows,
)
from .registry import STATE_BY_CODE


# Holdout / direct state portals that do not fully syndicate to MissingMoney.com
HOLDOUT_STATE_PORTALS: dict[str, dict[str, str]] = {
    "TX": {"name": "Texas Comptroller — ClaimItTexas", "url": "https://www.claimittexas.gov/"},
    "CA": {"name": "California State Controller — ClaimIt.ca.gov", "url": "https://claimit.ca.gov/"},
    "NY": {"name": "New York State Comptroller — Office of Unclaimed Funds", "url": "https://ouf.osc.ny.gov/ouf/"},
    "IL": {"name": "Illinois State Treasurer — I-Cash", "url": "https://icash.illinoistreasurer.gov/"},
    "GA": {"name": "Georgia Dept. of Revenue — Unclaimed Property", "url": "https://gaclaims.unclaimedproperty.com/"},
    "DE": {"name": "Delaware Office of Unclaimed Property", "url": "https://unclaimedproperty.delaware.gov/"},
    "HI": {"name": "Hawaii Dept. of Budget & Finance — Unclaimed Property", "url": "https://unclaimedproperty.ehawaii.gov/"},
}

CAPTCHA_SELECTORS: str = (
    'iframe[src*="recaptcha" i], '
    'iframe[src*="hcaptcha" i], '
    'iframe[src*="turnstile" i], '
    'iframe[src*="challenges.cloudflare.com" i], '
    'iframe[title*="challenge" i], '
    'div.cf-turnstile, '
    'div.g-recaptcha, '
    '[data-sitekey], '
    'text="Verify you are human"'
)

RESULT_TABLE_SELECTORS: str = (
    "table tbody tr, "
    "[role='row'] [role='cell'], "
    "mat-row, "
    ".search-result-item, "
    ".property-row"
)


@dataclass(frozen=True)
class GuestPortalTarget:
    """A single portal routed dynamically from the user's selected states & paths."""

    target_id: str        # "MISSINGMONEY-HUB", "STATE-CA", "PATH-06", etc.
    name: str
    url: str
    covered_states: tuple[str, ...]
    scope_badge: str


@dataclass
class GuestQueueStatus:
    """Live status update pushed to the desktop UI during Playwright execution."""

    phase: str  # "PLUG_AND_PLAY" | "CAPTCHA_QUEUE" | "COMPLETE" | "ERROR"
    message: str
    active_portal: str = ""
    queued_captcha_names: list[str] = field(default_factory=list)
    completed_plug_and_play: int = 0
    total_targets: int = 0
    matches_so_far: int = 0


StatusCallback = Callable[[GuestQueueStatus], None]


def build_guest_target_queue(
    selected_sources: list[SourceDefinition],
    include_federal_portals: bool = True,
) -> list[GuestPortalTarget]:
    """
    Dynamically route the user's selected states & paths to the minimum set of
    portals required:
    - Any selected participating state -> 1 pass on MissingMoney.com (covers ~42+ states).
    - Selected holdout states (TX, CA, NY, IL, GA, DE, HI) -> direct state portal ONLY
      if selected by the user.
    - Selected official CAPTCHA/web federal portals (FDIC, U.S. Courts UCF, VA, etc.)
      when `include_federal_portals=True`.
    """
    targets: list[GuestPortalTarget] = []
    selected_states = [s for s in selected_sources if s.scope == "STATE" and s.state_code]
    chosen_codes = {s.state_code for s in selected_states if s.state_code}
    holdout_codes = set(HOLDOUT_STATE_PORTALS.keys())

    participating = sorted(chosen_codes - holdout_codes)
    if participating:
        targets.append(
            GuestPortalTarget(
                target_id="MISSINGMONEY-HUB",
                name=f"MissingMoney.com (NAUPA Multi-State — {len(participating)} States)",
                url="https://missingmoney.com/app/claim-search",
                covered_states=tuple(participating),
                scope_badge="NAUPA MULTI-STATE",
            )
        )

    for code in sorted(chosen_codes & holdout_codes):
        info = HOLDOUT_STATE_PORTALS[code]
        targets.append(
            GuestPortalTarget(
                target_id=f"STATE-{code}",
                name=info["name"],
                url=info["url"],
                covered_states=(code,),
                scope_badge=f"STATE — {code}",
            )
        )

    if include_federal_portals:
        for src in selected_sources:
            if src.scope == "STATE":
                continue
            if src.access_mode == SourceAccessMode.PRIVATE_CUSTODIAN_INQUIRY:
                continue
            # Skip endpoints already queried directly over zero-key JSON/CSV APIs
            if src.source_id in ("PATH-02", "PATH-10", "PATH-14", "PATH-22", "PATH-45"):
                continue
            # Skip SSN/Login.gov-only portals that cannot be searched by name as a guest
            if src.source_id in ("PATH-01", "PATH-03", "PATH-09", "PATH-17"):
                continue
            targets.append(
                GuestPortalTarget(
                    target_id=src.source_id,
                    name=src.name,
                    url=src.search_url_template or src.official_url,
                    covered_states=(),
                    scope_badge=src.scope,
                )
            )

    return targets


async def detect_captcha_visible(page: Any) -> bool:
    """
    Detect whether any common human-verification / CAPTCHA widget is visible on
    the page. Strictly read-only detection — NEVER clicks or solves any CAPTCHA.
    """
    try:
        loc = page.locator(CAPTCHA_SELECTORS).first
        if await loc.is_visible(timeout=1200):
            return True
    except Exception:
        pass
    try:
        body_text = (await page.evaluate("() => (document.body?.innerText || '').slice(0, 4000)")) or ""
        low = str(body_text).lower()
        if any(
            phrase in low
            for phrase in (
                "verify you are human",
                "checking your browser",
                "just a moment",
                "i'm not a robot",
                "complete the captcha",
                "security verification",
            )
        ):
            return True
    except Exception:
        pass
    return False


async def prefill_guest_portal_form(page: Any, query: ValidatedNameQuery) -> dict[str, bool]:
    """
    Fill ONLY First Name, Last Name, and 'All States' as an unauthenticated guest.
    Strictly skips City, County, and ZIP fields to maximize breadth of results.
    """
    js = build_form_prefill_js(query.first_name, query.last_name)
    try:
        raw = await page.evaluate(js)
        info = json.loads(str(raw or "{}"))
        if isinstance(info, dict):
            return {k: bool(v) for k, v in info.items()}
    except Exception:
        pass
    return {}


async def click_guest_search_button(page: Any) -> bool:
    """
    Click the standard Search submit button on a CAPTCHA-free portal (or press
    Enter inside the form). NEVER clicks any CAPTCHA checkbox or iframe.
    """
    try:
        btn = page.locator(
            'button[type="submit"]:visible, '
            'input[type="submit"]:visible, '
            'button:has-text("Search"):visible, '
            'button:has-text("SEARCH"):visible'
        ).first
        if await btn.is_visible(timeout=1000):
            await btn.click(timeout=3000)
            return True
    except Exception:
        pass
    try:
        await page.keyboard.press("Enter")
        return True
    except Exception:
        return False


async def extract_guest_page_claims(
    page: Any,
    query: ValidatedNameQuery,
    target: GuestPortalTarget,
    allowed_state_codes: Optional[set[str]] = None,
) -> list[ClaimRecord]:
    """
    Read visible rendered result rows from the page, enforce strict exact
    First + Last Name matching (with optional middle name/initial + character
    wrap), filter by selected states, and preserve exact Decimal amounts.
    """
    try:
        raw_json = await page.evaluate(EXTRACT_VISIBLE_TABLE_JS)
        payload = json.loads(str(raw_json or "{}"))
    except Exception:
        return []

    rows = payload.get("rows", []) if isinstance(payload, dict) else []
    page_url = str(payload.get("page_url") or getattr(page, "url", target.url) or target.url)
    portal_item = QueuePortalItem(
        source_id=target.target_id,
        title=target.name,
        url=target.url,
        scope_badge=target.scope_badge,
        hint="",
    )
    accepted, _, _ = parse_captured_visible_rows(
        query=query,
        portal_item=portal_item,
        page_url=page_url,
        raw_rows=rows,
        allowed_state_codes=allowed_state_codes,
    )
    return accepted


class GuestPlaywrightRunner:
    """
    Orchestrates ephemeral guest Playwright execution:
    - Phase 1: Plug-and-play form pre-fill & submission for every routed portal.
      Portals with NO CAPTCHA extract results and close automatically.
      Portals WITH CAPTCHA pause and enter `captcha_queue`.
    - Phase 2: Drains `captcha_queue` one visible tab at a time, bringing each
      queued tab to the front so the user ONLY verifies CAPTCHA (First Name,
      Last Name, All States already filled; City/County blank). When verified
      and results render, extracts claims, closes the tab, and moves to the next
      queued tab until the queue is empty.
    """

    def __init__(
        self,
        per_captcha_timeout_sec: int = 120,
        page_timeout_ms: int = 25000,
        inter_captcha_sleep_sec: int = 10,
    ) -> None:
        self.per_captcha_timeout_sec = per_captcha_timeout_sec
        self.page_timeout_ms = page_timeout_ms
        self.inter_captcha_sleep_sec = max(0, int(inter_captcha_sleep_sec))
        self._skip_current_event = threading.Event()
        self._cancel_event = threading.Event()

    def skip_current_captcha(self) -> None:
        """Allow the user to skip the currently focused CAPTCHA tab immediately."""
        self._skip_current_event.set()

    def cancel(self) -> None:
        """Cancel the remaining Playwright guest run cleanly."""
        self._cancel_event.set()
        self._skip_current_event.set()

    async def run(
        self,
        query: ValidatedNameQuery,
        targets: list[GuestPortalTarget],
        allowed_state_codes: Optional[set[str]] = None,
        on_status: Optional[StatusCallback] = None,
    ) -> list[ClaimRecord]:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed in this virtual environment.\n"
                "Install it once with:\n\n"
                "  .venv/bin/pip install playwright && .venv/bin/playwright install chromium\n"
            ) from exc

        self._skip_current_event.clear()
        self._cancel_event.clear()
        all_records: list[ClaimRecord] = []
        captcha_queue: list[tuple[GuestPortalTarget, Any]] = []
        plug_and_play_done = 0

        def _emit(phase: str, message: str, active: str = "") -> None:
            if on_status:
                on_status(
                    GuestQueueStatus(
                        phase=phase,
                        message=message,
                        active_portal=active,
                        queued_captcha_names=[t.name for t, _ in captcha_queue],
                        completed_plug_and_play=plug_and_play_done,
                        total_targets=len(targets),
                        matches_so_far=len(all_records),
                    )
                )

        async with async_playwright() as pw:
            # Headed Chromium so any CAPTCHA-gated tab is immediately clickable by the user
            browser = await pw.chromium.launch(headless=False)
            # Ephemeral guest context: zero cookies, zero accounts, zero persisted sessions
            guest_context = await browser.new_context()

            try:
                # -----------------------------------------------------------------
                # PHASE 1: Plug-and-play pre-fill across all dynamically routed sites
                # -----------------------------------------------------------------
                for target in targets:
                    if self._cancel_event.is_set():
                        break
                    _emit("PLUG_AND_PLAY", f"Guest runner loading & pre-filling {target.name}...", target.name)
                    page = await guest_context.new_page()
                    try:
                        await page.goto(target.url, wait_until="domcontentloaded", timeout=self.page_timeout_ms)
                        await page.wait_for_timeout(1400)
                    except Exception as exc:
                        _emit("PLUG_AND_PLAY", f"{target.name}: could not load ({type(exc).__name__})", target.name)
                        await page.close()
                        continue

                    # Pre-fill ONLY First Name, Last Name, All States (NEVER City/County)
                    await prefill_guest_portal_form(page, query)

                    # If CAPTCHA blocks submission before clicking Search -> queue for human!
                    if await detect_captcha_visible(page):
                        captcha_queue.append((target, page))
                        _emit(
                            "CAPTCHA_QUEUE",
                            f"Queued for human CAPTCHA ({len(captcha_queue)} waiting): {target.name}",
                            target.name,
                        )
                        continue

                    # No CAPTCHA before submit -> plug-and-play submit as guest
                    await click_guest_search_button(page)
                    await page.wait_for_timeout(3000)

                    # If CAPTCHA appeared after clicking Search -> queue for human!
                    if await detect_captcha_visible(page):
                        captcha_queue.append((target, page))
                        _emit(
                            "CAPTCHA_QUEUE",
                            f"Queued for human CAPTCHA ({len(captcha_queue)} waiting): {target.name}",
                            target.name,
                        )
                        continue

                    # Plug-and-play success (no CAPTCHA): extract visible results & close tab immediately
                    hits = await extract_guest_page_claims(page, query, target, allowed_state_codes)
                    all_records.extend(hits)
                    plug_and_play_done += 1
                    _emit(
                        "PLUG_AND_PLAY",
                        f"Completed plug-and-play (no CAPTCHA): {target.name} — {len(hits)} exact match(es)",
                        target.name,
                    )
                    await page.close()

                # -----------------------------------------------------------------
                # PHASE 2: Drain Human CAPTCHA Queue one tab at a time until empty
                # -----------------------------------------------------------------
                while captcha_queue and not self._cancel_event.is_set():
                    self._skip_current_event.clear()
                    target, page = captcha_queue[0]

                    try:
                        await page.bring_to_front()
                        # Re-ensure First Name, Last Name, All States remain filled (never City/County)
                        await prefill_guest_portal_form(page, query)
                    except Exception:
                        pass

                    _emit(
                        "CAPTCHA_QUEUE",
                        f"ACTION REQUIRED ({len(captcha_queue)} left): Verify CAPTCHA in the visible tab for {target.name} (Name & All States pre-filled; City blank).",
                        target.name,
                    )

                    # Poll passively until the HUMAN verifies CAPTCHA and results appear (or user clicks Skip)
                    solved = False
                    for _ in range(self.per_captcha_timeout_sec):
                        if self._cancel_event.is_set() or self._skip_current_event.is_set():
                            break
                        await page.wait_for_timeout(1000)
                        try:
                            still_captcha = await detect_captcha_visible(page)
                            if not still_captcha:
                                # Give the portal 2.5s for results table to finish rendering
                                await page.wait_for_timeout(2500)
                                solved = True
                                break
                            # Also check if results table already rendered alongside a lingering footer badge
                            has_rows = await page.locator(RESULT_TABLE_SELECTORS).count()
                            if has_rows >= 2:
                                await page.wait_for_timeout(1500)
                                solved = True
                                break
                        except Exception:
                            break

                    if solved:
                        hits = await extract_guest_page_claims(page, query, target, allowed_state_codes)
                        all_records.extend(hits)
                        _emit(
                            "CAPTCHA_QUEUE",
                            f"Verified {target.name} — captured {len(hits)} exact match(es). Advancing queue...",
                            target.name,
                        )

                    try:
                        await page.close()
                    except Exception:
                        pass
                    captcha_queue.pop(0)

                    # 10-second pacing sleep between consecutive CAPTCHA tabs
                    if captcha_queue and self.inter_captcha_sleep_sec > 0 and not self._cancel_event.is_set():
                        next_name = captcha_queue[0][0].name
                        for remaining_sec in range(self.inter_captcha_sleep_sec, 0, -1):
                            if self._cancel_event.is_set():
                                break
                            _emit(
                                "CAPTCHA_QUEUE",
                                f"Pausing {remaining_sec}s before next CAPTCHA tab ({next_name}) — {len(captcha_queue)} left in queue...",
                                next_name,
                            )
                            await asyncio.sleep(1)

                _emit(
                    "COMPLETE",
                    f"Guest Playwright run complete — {len(all_records)} exact match(es) captured; all guest tabs & cookies destroyed.",
                    "",
                )
            finally:
                # Close any remaining tabs and wipe ephemeral guest browser context completely
                for _, pg in captcha_queue:
                    try:
                        await pg.close()
                    except Exception:
                        pass
                await guest_context.close()
                await browser.close()

        return all_records
