#!/usr/bin/env python3
"""
Entrypoint for the Unclaimed Property Discovery & Claim Automation Platform.

Supports:
- Native Desktop GUI (default): `python run.py`
- Headless CLI live search (for terminal verification): `python run.py --cli --first John --last Smith`

Zero open ports | Zero SQL / Firebase / disk database (RAM-only).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from unclaimed_platform.matching import validate_name_input
from unclaimed_platform.models import SortOrder, sort_claim_records
from unclaimed_platform.registry import ALL_SOURCES, NON_STATE_45_PATHS, US_STATE_SOURCES
from unclaimed_platform.search_engine import MultiWorkerSearchEngine, SearchConfig


def run_cli(first: str, last: str, states_arg: str, include_45: bool, sort_arg: str, workers: int) -> int:
    query = validate_name_input(first, last)
    selected = []
    if states_arg.upper() == "ALL":
        selected.extend(US_STATE_SOURCES)
    elif states_arg.upper() != "NONE":
        codes = {c.strip().upper() for c in states_arg.split(",") if c.strip()}
        selected.extend(s for s in US_STATE_SOURCES if s.state_code in codes)
    if include_45:
        selected.extend(NON_STATE_45_PATHS)

    engine = MultiWorkerSearchEngine(SearchConfig(max_workers=workers))
    summary = asyncio.run(engine.execute_search(query, selected))
    ordered = sort_claim_records(summary.records, SortOrder(sort_arg))

    print(f"\n=== Live Multi-Worker Search Complete ({summary.total_elapsed_ms} ms | {summary.workers_used} workers) ===")
    print(f"Exact Query: {query.display_name} | Sources Queried: {len(summary.reports)} | Exact Matches: {len(ordered)}\n")
    for idx, rec in enumerate(ordered, start=1):
        print(f"[{idx}] {rec.listing_title}")
        print(f"    {rec.valuation.format_display_line()}")
        print(f"    {rec.evidence_url}")
        print(f"    Owner: {rec.owner_name_normalized} | Difficulty: {rec.difficulty.label} (Score {rec.difficulty.score})\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Unclaimed Property Discovery & Claim Platform (Zero Open Ports)")
    parser.add_argument("--cli", action="store_true", help="Run a headless live search in the terminal")
    parser.add_argument("--first", default="", help="Exact First Name")
    parser.add_argument("--last", default="", help="Exact Last Name")
    parser.add_argument("--states", default="ALL", help="ALL, NONE, or comma-separated state codes (e.g. CA,TX,MN)")
    parser.add_argument("--no-45", action="store_true", help="Skip the 45 non-state query paths")
    parser.add_argument("--sort", default="amount_desc", choices=[s.value for s in SortOrder], help="Sort order")
    parser.add_argument("--workers", type=int, default=48, help="Concurrent async workers (1-64)")
    args = parser.parse_args()

    if args.cli:
        return run_cli(args.first, args.last, args.states, not args.no_45, args.sort, args.workers)

    from unclaimed_platform.gui import launch_desktop_app

    launch_desktop_app()
    return 0


if __name__ == "__main__":
    sys.exit(main())
