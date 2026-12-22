"""Strategy sleeves for the skills shadow-pick test: rule-based screens on Fred's own statement data.

A sleeve is a named style (dividend growth, quality compounder, ...). Each one is a pure function of the
annual statements visible at a date, so the SAME code produces today's candidates (live mode) and the
point-in-time backtest (backtest_sleeves.py). Read-only: nothing here writes to Turso.

  python strategy_screens.py list
  python strategy_screens.py dividend-growth [--exchange US] [--limit 15]
  python strategy_screens.py quality-compounder [--exchange US] [--limit 15]

Dividend per share is proxied as dividends_paid / diluted shares (the statements carry no per-share
dividend), so a buyback-heavy company can show faster per-share growth than the cash it pays out; the
payout is checked against cash earnings for that reason. Figures are SEC / Yahoo annual statements.

Company kinds (sector_kind): 'standard' industrials/tech/consumer/health/energy; 'financial' banks, insurers,
brokers; 'utility'; 'reit'. Free cash flow, ROIC and net debt/EBIT are not meaningful for financials, and are
distorted for utilities (heavy capex) and REITs (depreciation), so the dividend sleeve tests the payout on the
basis that suits each kind (see PAYOUT_LIMIT) instead of dropping them; the quality sleeve is standard-only.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date

import numpy as np
import pandas as pd

import db
import filings
import valuation

SLEEVES = ("dividend-growth", "quality-compounder")
DISCLAIMER = ("Rule-based screen on annual statements: it ranks candidates, it is not a recommendation. "
              "Dividend per share is proxied as dividends paid / diluted shares.")


def sector_kind(sector: str | None) -> str:
    """standard | financial | utility | reit, from the Yahoo/ICB-style sector string. Pure."""
    if not sector:
        return "standard"
    sl = sector.lower()
    if "real estate" in sl or "reit" in sl or "property" in sl:
        return "reit"
    if "utilit" in sl or "electricity" in sl or "gas, water" in sl:
        return "utility"
    if (sector in valuation.DCF_EXCLUDED_SECTORS or any(k in sl for k in valuation.DCF_EXCLUDED_KEYWORDS)):
        return "financial"
    return "standard"


# payout ceiling by kind, on the basis named: dividends / (free cash flow | net income | operating cash flow)
PAYOUT_LIMIT = {"standard": ("fcf", 0.75), "financial": ("net income", 0.70), "utility": ("net income", 0.90), "reit": ("operating cash flow", 0.90)}
YIELD_MAX = {"standard": 0.08, "financial": 0.08, "utility": 0.08, "reit": 0.10}
NET_DEBT_EBIT_MAX = {"standard": 4.0, "utility": 6.5}      # not tested for financials / REITs


def _cagr(first: float | None, last: float | None, years: int) -> float | None:
    if not first or not last or first <= 0 or last <= 0 or years <= 0:
        return None
    return (last / first) ** (1.0 / years) - 1.0


def features(fin: dict, mcap: float | None, price: float | None = None, kind: str = "standard") -> dict | None:
    """Sleeve features from build_financials() output and a market cap. None if there is too little history."""
    annual = fin.get("annual") or {}
    ends = sorted(annual)
    if len(ends) < 3 or not mcap or mcap <= 0:
        return None
    recent = ends[-6:]
    yrs = [annual[e] for e in recent]
    latest = yrs[-1]
    bal = fin.get("latest_balance") or {}

    # dividends per share proxy over the last (up to) 6 fiscal years
    dps = []
    for y in yrs:
        dv, sh = y.get("dividends_paid"), y.get("shares_diluted")
        dps.append(abs(dv) / sh if dv and sh and sh > 0 else None)
    paying = [d for d in dps if d]
    f: dict = {"years": len(yrs), "dps_years": len(paying), "dps": dps[-1], "kind": kind}
    n_trans, raises, cut = 0, 0, False
    for a, b in zip(dps[:-1], dps[1:]):
        if a and b:
            n_trans += 1
            if b > a * 1.01:
                raises += 1
            if b < a * 0.90:
                cut = True
    f.update({"raises": raises, "transitions": n_trans, "cut": cut})
    first = next((i for i, d in enumerate(dps) if d), None)
    f["dps_cagr"] = _cagr(dps[first], dps[-1], len(dps) - 1 - first) if first is not None and dps[-1] and len(dps) - 1 - first >= 3 else None

    div_paid = abs(latest.get("dividends_paid") or 0.0)
    ocf, capex = latest.get("operating_cash_flow"), latest.get("capex")
    fcf = (ocf - abs(capex or 0.0)) if ocf is not None else None
    ebit, rev = latest.get("ebit"), latest.get("revenue")
    cash = (bal.get("cash") or 0.0) + (bal.get("short_term_investments") or 0.0)
    debt = bal.get("total_debt") or 0.0
    equity = bal.get("stockholders_equity")
    invested = (equity + debt - cash) if equity is not None else None
    ni = latest.get("net_income")
    payout_fcf = (div_paid / fcf) if fcf and fcf > 0 and div_paid else None
    payout_ni = (div_paid / ni) if ni and ni > 0 and div_paid else None
    payout_ocf = (div_paid / ocf) if ocf and ocf > 0 and div_paid else None
    f.update({
        "div_yield": div_paid / mcap if div_paid else 0.0,
        "payout_fcf": payout_fcf, "payout_ni": payout_ni, "payout_ocf": payout_ocf,
        "payout": {"standard": payout_fcf, "financial": payout_ni, "utility": payout_ni, "reit": payout_ocf}[kind],
        "fcf": fcf, "fcf_yield": (fcf / mcap) if fcf is not None else None,
        "fcf_margin": (fcf / rev) if fcf is not None and rev and rev > 0 else None,
        "roic": (ebit / invested) if ebit is not None and invested and invested > 0 else None,
        "ebit": ebit,
        "net_debt_ebit": ((debt - cash) / ebit) if ebit and ebit > 0 else None,
        "ebit_pos_years": sum(1 for y in yrs[-3:] if (y.get("ebit") or 0) > 0),
    })
    revs = [y.get("revenue") for y in yrs]
    f["rev_cagr3"] = _cagr(revs[-4], revs[-1], 3) if len(revs) >= 4 else None
    return f


def dividend_growth(f: dict) -> tuple[bool, float | None]:
    """Dividend growth: a dividend that has been raised year after year, is covered on the right basis for
    the kind of company (FCF for operating companies, net income for banks / insurers / utilities, operating
    cash flow for REITs), comes with a yield worth having, and sits on a sane balance sheet."""
    kind = f.get("kind", "standard")
    nd_max = NET_DEBT_EBIT_MAX.get(kind)
    ok = (f["dps_years"] >= 5 and f["transitions"] >= 4 and f["raises"] >= f["transitions"] - 1 and not f["cut"]
          and f["dps_cagr"] is not None and 0.04 <= f["dps_cagr"] <= 0.30   # >30%/yr is a data artefact, not a dividend record
          and 0.01 <= f["div_yield"] <= YIELD_MAX[kind]
          and f["payout"] is not None and f["payout"] <= PAYOUT_LIMIT[kind][1]
          and (nd_max is None or f["net_debt_ebit"] is None or f["net_debt_ebit"] <= nd_max))
    return ok, None


def quality_compounder(f: dict) -> tuple[bool, float | None]:
    """Quality compounder: high return on capital, real free cash flow, steady growth, modest debt."""
    ok = (f.get("kind", "standard") == "standard"
          and f["roic"] is not None and f["roic"] >= 0.15
          and f["fcf_margin"] is not None and f["fcf_margin"] >= 0.10
          and f["rev_cagr3"] is not None and f["rev_cagr3"] >= 0.05
          and f["ebit_pos_years"] >= 3
          and f["fcf_yield"] is not None and f["fcf_yield"] > 0.02
          and (f["net_debt_ebit"] is None or f["net_debt_ebit"] <= 3.0))
    return ok, None


RULES = {"dividend-growth": dividend_growth, "quality-compounder": quality_compounder}
RANK_BY = {   # (column, higher_is_better) used for the within-sleeve ranking
    "dividend-growth": (("dps_cagr", True), ("div_yield", True), ("payout", False)),
    "quality-compounder": (("roic", True), ("fcf_margin", True), ("rev_cagr3", True), ("fcf_yield", True)),
}


def rank_sleeve(df: pd.DataFrame, sleeve: str) -> pd.DataFrame:
    """df has one row per ticker with feature columns. Returns the rows that pass, best first, with a score in [0, 1]."""
    rule = RULES[sleeve]
    keep = df[[rule(r)[0] for r in df.to_dict("records")]].copy()
    if keep.empty:
        return keep
    parts = []
    for col, hi in RANK_BY[sleeve]:
        s = keep[col].clip(upper=keep[col].quantile(0.95)) if hi else keep[col]
        if col == "payout":     # different bases per kind: rank each kind against its own peers
            parts.append(s.groupby(keep["kind"]).rank(pct=True, ascending=hi))
        else:
            parts.append(s.rank(pct=True, ascending=hi))
    keep["score"] = sum(parts) / len(parts)
    return keep.sort_values("score", ascending=False)


# ── live mode ────────────────────────────────────────────────────────────────

def live_frame(client, exchange: str = "US") -> pd.DataFrame:
    """Features for every ticker with dividend or enough statement history today (latest filed values)."""
    tick = db.query(client, "SELECT DISTINCT ticker FROM financial_statement_facts WHERE exchange = :e;", {"e": exchange})
    sector = {r["ticker"]: r["sector"] for r in db.query(client, """
        SELECT ticker, sector FROM fundamentals WHERE exchange = :e
          AND as_of_date = (SELECT MAX(f2.as_of_date) FROM fundamentals f2 WHERE f2.ticker = fundamentals.ticker AND f2.exchange = :e);""", {"e": exchange})}
    tickers = [r["ticker"] for r in tick]
    rows = []
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        ph = ",".join(f":t{j}" for j in range(len(chunk)))
        data = db.query(client, f"SELECT ticker, concept, period_end, period_start, value FROM financial_statement_facts "
                                f"WHERE exchange = :e AND ticker IN ({ph});", {"e": exchange, **{f"t{j}": t for j, t in enumerate(chunk)}})
        by: dict[str, list] = {}
        for r in data:
            by.setdefault(r["ticker"], []).append(r)
        px = db.query(client, f"SELECT p.ticker, p.close, p.date FROM prices p JOIN (SELECT ticker, MAX(date) d FROM prices "
                              f"WHERE exchange = :e AND ticker IN ({ph}) GROUP BY ticker) m ON m.ticker = p.ticker AND m.d = p.date "
                              f"WHERE p.exchange = :e;", {"e": exchange, **{f"t{j}": t for j, t in enumerate(chunk)}})
        price = {r["ticker"]: (r["close"], r["date"]) for r in px}
        for t, rs in by.items():
            fin = filings.build_financials(rs)
            ends = sorted(fin["annual"])
            if not ends or t not in price:
                continue
            sh = fin["annual"][ends[-1]].get("shares_diluted")
            if not sh:
                continue
            f = features(fin, price[t][0] * sh, price[t][0], sector_kind(sector.get(t)))
            if f:
                f.update({"ticker": t, "exchange": exchange, "sector": sector.get(t), "price": price[t][0], "price_date": price[t][1], "last_fy": ends[-1]})
                rows.append(f)
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sleeve", choices=list(SLEEVES) + ["list"])
    ap.add_argument("--exchange", choices=["US", "UK", "EU"], default="US")
    ap.add_argument("--limit", type=int, default=15)
    a = ap.parse_args()
    if a.sleeve == "list":
        for s in SLEEVES:
            print(f"{s}: {RULES[s].__doc__}")
        sys.stdout.flush()
        os._exit(0)
    c = db.get_client()
    df = live_frame(c, a.exchange)
    res = rank_sleeve(df, a.sleeve)
    print(f"# {a.sleeve} candidates ({a.exchange}), {len(res)} pass of {len(df)} screened ({date.today()})")
    print(DISCLAIMER)
    if len(res):
        show = res.head(a.limit)[["ticker", "exchange", "kind", "price", "price_date", "score", "div_yield", "dps_cagr", "payout",
                                  "roic", "fcf_margin", "rev_cagr3", "net_debt_ebit", "last_fy"]].copy()
        for col in ("div_yield", "dps_cagr", "payout", "roic", "fcf_margin", "rev_cagr3"):
            show[col] = show[col].map(lambda v: "" if pd.isna(v) else f"{v * 100:.1f}%")
        show["net_debt_ebit"] = show["net_debt_ebit"].map(lambda v: "" if pd.isna(v) else f"{v:.1f}x")
        show["score"] = show["score"].round(2)
        print(show.to_string(index=False))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
