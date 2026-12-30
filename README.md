# Unclaimed Property Discovery & Claim Automation Platform

A **zero-open-port, RAM-only (zero SQL / zero Firebase)** desktop application and high-concurrency async search engine covering **all 50 U.S. states (+ DC & PR)** and **all 45 non-state federal, local, institutional, global, financial, and physical unclaimed property query paths**.

## Core Architectural Guarantees
- **100% Transparent — Zero Simulations, Zero Mockups, Zero Fake Data:** Queries real live government open-data JSON/CSV APIs (municipal/county Socrata unclaimed checks & property portals, UK GOV.UK Bona Vacantia Unclaimed Estates CSV, Nova Scotia Unclaimed Estate/Trust Funds JSON API, U.S. Copyright Office Public Records API, SEC Fair Funds index, plus any custom API key endpoints you configure). For CAPTCHA/Login.gov/SSN-gated portals and private custodians with no central API, the platform transparently reports status, provides direct official links, and lets you import verified official records (or official CSV/JSON exports).
- **Strict Exact Name Matching:** Requires strictly a **First Name** and **Last Name** (2-name input). Matches records with exact First + Last Name, supporting **character/line wraps** and an optional **middle name or middle initial** (up to 3 total name tokens). Zero dollar-amount filtering — every matching record (even `$0.01`) is shown.
- **Exact Left-Aligned Result Card Layout:**
  1. **Listing Title** (left-aligned)
  2. **Dollar Amount** (large, bold, exact 2-decimal integer-cent `Decimal` precision directly underneath the title, left-aligned; transparently estimates undisclosed/bracketed amounts with documented basis kept separate from verified totals)
  3. **Exact Source Evidence Hyperlink** (clickable URL directly underneath the dollar amount, left-aligned)
- **Sorting Options:** Dollar Amount (`Descending` largest → least, `Ascending` least → largest) and Claim Difficulty (`Descending` hardest → easiest, `Ascending` easiest → hardest — graded strictly from Driver's License-only up to multi-document / notarized / probate requirements).
- **RAM-Only One-Time Setup Wizard & Document Vault:** Stores personal affidavit info, predetermined previous addresses (auto-matched per individual claim and auto-updated dynamically), and uploaded supporting documents (Driver's License, Social Security Card, Proof of Address, etc.) strictly in volatile RAM with explicit zero-overwrite wiping (`Complete & Wipe All RAM`).
- **Zero-Port Gmail Sync, Human-in-the-Loop Approvals, & Response Alarms:** Connects via outbound HTTPS OAuth 2.0 (PKCE manual code exchange or Bearer token — zero local ports), stages auto-filled PDF affidavits + document attachments as Gmail Drafts, polls Gmail for agency replies, generates tailored prepared reply drafts **locked behind mandatory Human-in-the-Loop approval**, and arms local + Google Calendar response alarms.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Launch Native Desktop GUI (zero open ports)
python run.py

# Or run a live headless multi-worker CLI search
python run.py --cli --first John --last Smith --states ALL --sort amount_desc --workers 48
```

## Running Tests

```bash
pytest -v
```
