"""Row-level companion to check_pipeline_health.py — Master spec Phase 13
§4/§5. That script answers "did the job run" (task_registry); this answers
"which specific tickers failed" (data_quality), and takes the one bounded,
deterministic action the spec allows: retry each failing row exactly once
via retry_ticker.py, never an LLM-improvised fetch.

For the briefing task to call before writing position signals or
Investment Opportunities — report every non-'ok' row, attempt one retry
each, report what recovered and what's still failing. Flags anything at
3+ consecutive failures for manual review rather than silently retrying
forever.

Exit code always 0 — this reports, it doesn't fail the run (same
convention as check_pipeline_health.py).

Run standalone: python check_data_quality.py [--no-retry]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import db

MANUAL_REVIEW_THRESHOLD = 3

# What retry_ticker.py can actually retry (its _HANDLERS and its exchange
# choices). Anything else used to be spawned anyway and die on argparse.
RETRYABLE_TYPES = {"technicals", "fundamentals", "screen", "option_mark"}
RETRYABLE_EXCHANGES = {"US", "UK", "EU", "CRYPTO"}

# Found 2026-12-11: the loop "hung" with no output because it retried every
# non-'ok' row (~460, ~1 min each), one subprocess at a time, with no
# per-row timeout, and printed nothing until the end. Rows at the manual-
# review threshold were retried too, against the docstring. Now: rows at
# 3+ consecutive failures go straight to NEEDS MANUAL REVIEW (the daily
# pipeline still retries them on its own runs), each retry is capped, and
# the whole loop has a time budget.
PER_RETRY_TIMEOUT_S = 120
DEFAULT_BUDGET_MIN = 30


def _last_line(text: str | None, fallback: str) -> str:
    lines = (text or "").strip().splitlines()
    return lines[-1] if lines else fallback


def check(attempt_retry: bool = True, budget_min: float = DEFAULT_BUDGET_MIN,
          dry_run: bool = False) -> dict:
    client = db.get_client()
    try:
        rows = db.query(client, """
            SELECT ticker, exchange, data_type, status, error_message, consecutive_failures
            FROM data_quality WHERE status != 'ok'
            ORDER BY status DESC, consecutive_failures ASC;
        """)
        # Skip rows for tickers universe.py has since DEACTIVATED (found
        # 2026-10-19: 48 of 264 failing rows were the old EU-keyed duplicates
        # of UK securities, retried one live API call at a time every run for
        # nothing). Deliberately "explicitly inactive", NOT "must be active in
        # universe": data_quality also holds ETF (etf_returns) and option-
        # underlying rows that may have no universe row at all, and those must
        # keep being checked.
        inactive = {
            (r["ticker"], r["exchange"])
            for r in db.query(client, "SELECT ticker, exchange FROM universe WHERE active = 0;")
        }
    finally:
        client.close()
    rows = [r for r in rows if (r["ticker"], r["exchange"]) not in inactive]

    recovered, still_failing, needs_review, not_retried = [], [], [], []
    deadline = time.monotonic() + budget_min * 60
    cwd = os.path.dirname(os.path.abspath(__file__))
    to_retry = []
    for r in rows:
        label = f"{r['ticker']} ({r['exchange']}, {r['data_type']})"
        if (r["consecutive_failures"] or 0) >= MANUAL_REVIEW_THRESHOLD:
            needs_review.append(f"{label}: {r['consecutive_failures']} consecutive failures — {r['error_message']}")
        elif (not attempt_retry or r["data_type"] not in RETRYABLE_TYPES
              or r["exchange"] not in RETRYABLE_EXCHANGES):
            still_failing.append(f"{label}: {r['status']} — {r['error_message']}")
        else:
            to_retry.append((label, r))

    print(f"[check_data_quality] {len(rows)} non-ok rows: {len(to_retry)} to retry, "
          f"{len(needs_review)} at {MANUAL_REVIEW_THRESHOLD}+ failures (not retried), "
          f"{len(still_failing)} not retryable; budget {budget_min:g} min",
          file=sys.stderr, flush=True)

    # Batched first pass for technicals (added 2026-12-21): one yf.download
    # per 150 tickers via technicals.refresh_subset(), instead of ~1.5 min per
    # retry_ticker.py subprocess (mostly a fresh 7-call Polygon FX fetch).
    # On 12-17 the per-row loop got through 20 of 801 rows in its budget.
    # Rows the batch leaves at 'error' (no Yahoo bars) still get the
    # per-row retry below, whose Polygon/Alpha Vantage fallbacks may help;
    # rows it leaves 'degraded' are reported, since a per-row yfinance
    # retry would get the same stale bar.
    tech = [(label, r) for label, r in to_retry if r["data_type"] == "technicals"]
    if tech:
        import technicals  # deferred: pulls in yfinance/pandas
        t0 = time.monotonic()
        try:
            results = technicals.refresh_subset({(r["ticker"], r["exchange"]) for _, r in tech},
                                                dry_run=dry_run)
        except Exception as e:  # fall back to the per-row loop for all of them
            print(f"  batch technicals retry failed ({type(e).__name__}: {e}); falling back to per-row",
                  file=sys.stderr, flush=True)
            results = []
        by_key = {(d["ticker"], d["exchange"]): d for d in results}
        still_to_retry = [(label, r) for label, r in to_retry if r["data_type"] != "technicals"]
        for label, r in tech:
            d = by_key.get((r["ticker"], r["exchange"]))
            if d is None or d["status"] == "error":
                still_to_retry.append((label, r))
            elif d["status"] == "ok":
                recovered.append(f"{label}: RECOVERED (batch)")
            else:
                still_failing.append(f"{label}: still {d['status']} after batch — {d.get('error')}")
        print(f"  batch technicals: {len(tech)} rows in {time.monotonic() - t0:.0f}s; "
              f"{len(still_to_retry) - (len(to_retry) - len(tech))} left for per-row retry",
              file=sys.stderr, flush=True)
        to_retry = still_to_retry

    for i, (label, r) in enumerate(to_retry, 1):
        if dry_run:
            not_retried.append(f"{label}: {r['status']} — {r['error_message']} (dry run)")
            continue
        if time.monotonic() > deadline:
            not_retried.append(f"{label}: {r['status']} — {r['error_message']}")
            continue
        try:
            proc = subprocess.run(
                [sys.executable, "retry_ticker.py", r["ticker"], r["exchange"], r["data_type"]],
                capture_output=True, text=True, cwd=cwd, timeout=PER_RETRY_TIMEOUT_S,
            )
            ok, line = proc.returncode == 0, _last_line(proc.stdout, "still failing")
        except subprocess.TimeoutExpired:
            ok, line = False, f"retry timed out after {PER_RETRY_TIMEOUT_S}s"
        (recovered if ok else still_failing).append(f"{label}: {line}")
        print(f"  [{i}/{len(to_retry)}] {'ok ' if ok else 'ERR'} {label}", file=sys.stderr, flush=True)

    return {"recovered": recovered, "still_failing": still_failing,
            "needs_review": needs_review, "not_retried": not_retried}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-retry", action="store_true", help="report only, don't attempt retry_ticker.py")
    parser.add_argument("--budget-min", type=float, default=DEFAULT_BUDGET_MIN,
                        help=f"stop starting new retries after this many minutes (default {DEFAULT_BUDGET_MIN})")
    parser.add_argument("--dry-run", action="store_true",
                        help="run the batched technicals fetch without writing; skip per-row retries")
    args = parser.parse_args()

    result = check(attempt_retry=not args.no_retry, budget_min=args.budget_min, dry_run=args.dry_run)
    if not any(result.values()):
        print("OK — no data_quality rows in a non-'ok' state.")
    else:
        if result["recovered"]:
            print(f"AUTO-RECOVERED ({len(result['recovered'])}):")
            for line in result["recovered"]:
                print(f"  {line}")
        if result["still_failing"]:
            print(f"STILL FAILING ({len(result['still_failing'])}):")
            for line in result["still_failing"]:
                print(f"  {line}")
        if result["not_retried"]:
            print(f"NOT RETRIED — TIME BUDGET HIT OR DRY RUN ({len(result['not_retried'])}):")
            for line in result["not_retried"]:
                print(f"  {line}")
        if result["needs_review"]:
            print(f"NEEDS MANUAL REVIEW ({len(result['needs_review'])} at {MANUAL_REVIEW_THRESHOLD}+ consecutive failures, not retried):")
            for line in result["needs_review"]:
                print(f"  {line}")
