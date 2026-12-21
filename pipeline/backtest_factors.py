"""Point-in-time backtest of the Phase 17 measures on the US universe (read-only research tool).

Question: did the things the dashboard ranks on (plain / SBC-adjusted DCF discount, Magic-Formula-style
earnings yield + ROIC, Burry's dE, the Combined rank) actually predict forward returns?

How it avoids looking ahead
  * Figures become visible on the date the SEC filing that FIRST reported that period was filed
    (sec_filings.filed_date by period_end). financial_statement_facts.filed_date is NOT used: that table
    keeps the latest-filed value per period, which for most annual figures is a later 10-K re-reporting
    the old year as a comparative (4,983 of 5,640 annual net-income facts are filed >400 days late).
  * Valuations are produced by the production code (valuation.compute_valuations) from only the facts
    visible at each rebalance date. Prices are the as-reported basis (Yahoo's split-adjusted Close times
    any later splits) so they line up with the share counts in the filings; forward returns use Yahoo's
    Adj Close (total return).

Known limits (stated in the report): the universe is today's tickers (survivorship bias), restated values
are used for figures that were later restated, comparatives restated for a later split can mismatch the
price basis (checked by repeating the tests on tickers that never split), and ~7 years is one market regime.

  python backtest_factors.py            # uses cached data in the scratch folder if present
  python backtest_factors.py --refresh  # reload facts / filings / prices
"""
from __future__ import annotations

import argparse
import os
import pickle
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import db
import filings
import valuation

SCRATCH = Path(os.environ.get("BACKTEST_DIR", r"C:\Users\Mike\AppData\Local\Temp\claude\s\260273231344\scratchpad"))
START, END = date(2019, 1, 1), date(2025, 12, 31)
HORIZONS = (3, 6, 12)                      # months
MIN_XSECTION = 30
FALLBACK_LAG_DAYS = 120                    # a period with no matching filing becomes visible this long after its end
FACTORS = ["ey", "roic", "mf_proxy", "fcf_yield", "bp", "mom_12_1", "dcf_disc", "sbc_disc", "value_disc", "delta_e", "combined"]


# ── loading (cached) ─────────────────────────────────────────────────────────

def _cached(name: str, refresh: bool, fn):
    p = SCRATCH / name
    if p.exists() and not refresh:
        return pickle.loads(p.read_bytes())
    obj = fn()
    p.write_bytes(pickle.dumps(obj))
    return obj


def load_meta(client):
    uni = db.query(client, "SELECT ticker, yahoo_ticker FROM universe WHERE exchange = 'US' AND asset_class = 'equity';")
    sector = {r["ticker"]: r["sector"] for r in db.query(client, """
        SELECT ticker, sector FROM fundamentals WHERE exchange = 'US'
          AND as_of_date = (SELECT MAX(f2.as_of_date) FROM fundamentals f2 WHERE f2.ticker = fundamentals.ticker AND f2.exchange = 'US');""")}
    with_facts = {r["ticker"] for r in db.query(client, "SELECT DISTINCT ticker FROM financial_statement_facts WHERE exchange = 'US';")}
    return [u for u in uni if u["ticker"] in with_facts], sector


def load_facts(client, tickers: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        ph = ",".join(f":t{j}" for j in range(len(chunk)))
        rows = db.query(client, f"SELECT ticker, concept, period_end, period_start, value FROM financial_statement_facts "
                                f"WHERE exchange = 'US' AND ticker IN ({ph});", {f"t{j}": t for j, t in enumerate(chunk)})
        for r in rows:
            out.setdefault(r["ticker"], []).append(r)
        print(f"  facts {min(i + 40, len(tickers))}/{len(tickers)}", flush=True)
    return out


def load_avail(client) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for r in db.query(client, "SELECT ticker, period_end, filed_date FROM sec_filings WHERE exchange = 'US' AND period_end IS NOT NULL;"):
        cur = out.setdefault(r["ticker"], {})
        if r["period_end"] not in cur or r["filed_date"] < cur[r["period_end"]]:
            cur[r["period_end"]] = r["filed_date"]
    return out


def load_prices(yahoo: dict[str, str]) -> dict[str, pd.DataFrame]:
    import fetchers  # noqa: F401  (CA-bundle settings for yfinance)
    import yfinance as yf
    out: dict[str, pd.DataFrame] = {}
    items = list(yahoo.items())
    for i in range(0, len(items), 60):
        chunk = items[i:i + 60]
        for attempt in range(3):
            try:
                df = yf.download([y for _, y in chunk], start="2015-06-01", end="2026-12-20", auto_adjust=False, actions=True,
                                 group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:
                print(f"  download retry {attempt + 1}: {type(e).__name__}", flush=True)
                time.sleep(5)
        else:
            continue
        for t, y in chunk:
            try:
                d = df[y] if len(chunk) > 1 else df
                d = d[["Close", "Adj Close", "Stock Splits"]].dropna(subset=["Close"])
            except Exception:
                continue
            if len(d) > 250:
                out[t] = d
        print(f"  prices {min(i + 60, len(items))}/{len(items)} ({len(out)} usable)", flush=True)
    return out


# ── per ticker / date observation ────────────────────────────────────────────

def visible_rows(rows: list[dict], avail: dict[str, str], asof: str) -> list[dict]:
    keep = []
    for r in rows:
        pe = r["period_end"]
        if r["concept"] in filings.PSEUDO_CONCEPTS:
            ok = pe <= asof
        else:
            when = avail.get(pe) or (date.fromisoformat(pe) + timedelta(days=FALLBACK_LAG_DAYS)).isoformat()
            ok = when <= asof
        if ok:
            keep.append(r)
    return keep


def prep_price(df: pd.DataFrame) -> dict:
    sp = df["Stock Splits"].fillna(0.0).replace(0.0, 1.0)
    later = (sp[::-1].cumprod()[::-1] / sp)     # product of splits strictly after each day
    return {"idx": df.index, "close": df["Close"].to_numpy(), "adj": df["Adj Close"].to_numpy(),
            "later": later.to_numpy(), "no_split": bool((sp == 1.0).all())}


def _pos(idx: pd.DatetimeIndex, d: date) -> int | None:
    i = idx.searchsorted(pd.Timestamp(d))
    return int(i) if i < len(idx) else None


def add_months(d: date, m: int) -> date:
    return filings.add_months(d, m)


def observe(ticker: str, rows: list[dict], avail: dict[str, str], px: dict, sector: str | None, d: date) -> dict | None:
    i = _pos(px["idx"], d)
    if i is None or (px["idx"][i].date() - d).days > 7:
        return None
    asof = d.isoformat()
    fin = filings.build_financials(visible_rows(rows, avail, asof))
    annual = fin["annual"]
    if len(annual) < 3:
        return None
    ends = sorted(annual)
    latest, bal = annual[ends[-1]], fin["latest_balance"]
    if (d - date.fromisoformat(ends[-1])).days > 540:        # stale: company stopped reporting
        return None
    price = float(px["close"][i] * px["later"][i])
    shares = latest.get("shares_diluted")
    if not shares or shares <= 0 or price <= 0:
        return None
    mcap = price * shares
    res = valuation.compute_valuations(fin, mcap, sector, d, price)

    cash = (bal.get("cash") or 0.0) + (bal.get("short_term_investments") or 0.0)
    debt = bal.get("total_debt") or 0.0
    equity = bal.get("stockholders_equity")
    ebit = latest.get("ebit")
    ev = mcap + debt - cash
    invested = (equity + debt - cash) if equity is not None else None
    ocf, capex = latest.get("operating_cash_flow"), latest.get("capex")
    obs = {
        "ticker": ticker, "date": d, "sector": sector, "excluded": valuation.dcf_excluded(sector), "no_split": px["no_split"],
        "ey": (ebit / ev) if ebit is not None and ev > 0 else None,
        "roic": (ebit / invested) if ebit is not None and invested and invested > 0 else None,
        "fcf_yield": ((ocf - abs(capex or 0.0)) / mcap) if ocf is not None else None,
        "bp": (equity / mcap) if equity is not None else None,
        "dcf_disc": None, "sbc_disc": None, "delta_e": None, "dcf_conf": None, "sbc_conf": None,
    }
    if res["dcf"]:
        obs["dcf_disc"], obs["dcf_conf"] = res["dcf"]["fair_value"] / price - 1.0, res["dcf"]["confidence"]
    if res["dcf_sbc"]:
        obs["sbc_disc"], obs["sbc_conf"] = res["dcf_sbc"]["fair_value"] / price - 1.0, res["dcf_sbc"]["confidence"]
    if res["sbc"]:
        obs["delta_e"] = res["sbc"].get("delta_e")
    # momentum 12-1 on total return
    j12, j1 = _pos(px["idx"], add_months(d, -12)), _pos(px["idx"], add_months(d, -1))
    obs["mom_12_1"] = (px["adj"][j1] / px["adj"][j12] - 1.0) if j12 is not None and j1 is not None and 0 < j12 < j1 <= i else None
    for h in HORIZONS:
        k = _pos(px["idx"], add_months(d, h))
        ok = k is not None and k > i and (px["idx"][k].date() - add_months(d, h)).days <= 7 and px["idx"][-1].date() >= add_months(d, h)
        obs[f"fwd{h}"] = (px["adj"][k] / px["adj"][i] - 1.0) if ok else None
    return obs


def rebalance_dates() -> list[date]:
    out, d = [], START
    while d <= END:
        out.append(d)
        d = add_months(d, 3)
    return out


# ── cross-sectional scoring ──────────────────────────────────────────────────

def score_dates(obs: pd.DataFrame) -> pd.DataFrame:
    """Adds mf_proxy, value_disc and combined per rebalance date (production definitions, applied cross-sectionally)."""
    parts = []
    for _, g in obs.groupby("date"):
        g = g.copy()
        ok = g[(g["ey"] > 0) & (g["roic"] > 0) & ~g["excluded"]]
        rk = pd.Series(np.nan, index=g.index)
        if len(ok) >= MIN_XSECTION:
            rk.loc[ok.index] = (ok["ey"].rank(ascending=False) + ok["roic"].rank(ascending=False)).rank(pct=True, ascending=False)
        g["mf_proxy"] = rk        # 1.0 = best Magic-Formula-style rank
        ok_conf = lambda c: c.isin(["high", "medium"])
        sbc_ok, dcf_ok = ok_conf(g["sbc_conf"].fillna("")), ok_conf(g["dcf_conf"].fillna(""))
        g["value_disc"] = np.where(sbc_ok, g["sbc_disc"], np.where(dcf_ok & g["sbc_disc"].isna(), g["dcf_disc"], np.nan))
        g.loc[~dcf_ok, "dcf_disc"] = np.nan
        g.loc[~sbc_ok, "sbc_disc"] = np.nan
        vpct = g["value_disc"].rank(pct=True).fillna(0.5)      # no usable valuation -> neutral, as on the dashboard
        g["combined"] = (g["mf_proxy"].fillna(0.5) + vpct) / 2.0
        g.loc[g["mf_proxy"].isna() & g["value_disc"].isna(), "combined"] = np.nan
        parts.append(g)
    return pd.concat(parts)


def winsor(s: pd.Series) -> pd.Series:
    lo, hi = s.quantile(0.01), s.quantile(0.99)
    return s.clip(lo, hi)


def evaluate(obs: pd.DataFrame, factors=FACTORS, horizons=HORIZONS) -> pd.DataFrame:
    rows = []
    for f in factors:
        for h in horizons:
            col = f"fwd{h}"
            ics, spreads, tops, ns = [], [], [], []
            for _, g in obs.groupby("date"):
                allr = winsor(g[col].dropna()) if g[col].notna().sum() >= MIN_XSECTION else None
                if allr is None:
                    continue
                gg = g[[f, col]].dropna()
                if len(gg) < MIN_XSECTION:
                    continue
                y = winsor(gg[col])
                ics.append(gg[f].corr(y, method="spearman"))
                q = pd.qcut(gg[f].rank(method="first"), 5, labels=False)
                spreads.append(y[q == 4].mean() - y[q == 0].mean())
                tops.append(y[q == 4].mean() - allr.mean())
                ns.append(len(gg))
            if len(ics) < 4:
                continue
            n_eff = len(ics) / max(1, h / 3)
            sd = np.std(ics, ddof=1)
            rows.append({"factor": f, "h": h, "dates": len(ics), "avg_n": int(np.mean(ns)), "ic": np.mean(ics),
                         "ic_t": np.mean(ics) / (sd / np.sqrt(n_eff)) if sd > 0 else np.nan, "ic_pos": np.mean(np.array(ics) > 0),
                         "q5_minus_q1": np.mean(spreads), "q5_vs_univ": np.mean(tops)})
    return pd.DataFrame(rows)


def fmt(df: pd.DataFrame) -> str:
    d = df.copy()
    for c in ("ic",):
        d[c] = d[c].map(lambda v: f"{v:+.3f}")
    d["ic_t"] = d["ic_t"].map(lambda v: f"{v:+.1f}")
    d["ic_pos"] = d["ic_pos"].map(lambda v: f"{v:.0%}")
    for c in ("q5_minus_q1", "q5_vs_univ"):
        d[c] = d[c].map(lambda v: f"{v * 100:+.1f}%")
    return d.to_string(index=False)


def main(refresh: bool) -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    client = db.get_client()
    uni, sector = _cached("bt_meta.pkl", refresh, lambda: load_meta(client))
    tickers = [u["ticker"] for u in uni]
    print(f"US tickers with facts: {len(tickers)}", flush=True)
    facts = _cached("bt_facts.pkl", refresh, lambda: load_facts(client, tickers))
    avail = _cached("bt_avail.pkl", refresh, lambda: load_avail(client))
    prices = _cached("bt_prices.pkl", refresh, lambda: load_prices({u["ticker"]: (u["yahoo_ticker"] or u["ticker"].replace(".", "-")) for u in uni}))
    print(f"prices usable: {len(prices)}", flush=True)

    dates = rebalance_dates()
    prep = {t: prep_price(df) for t, df in prices.items()}
    obs = []
    for n, t in enumerate(tickers):
        if t not in prep or t not in facts:
            continue
        for d in dates:
            o = observe(t, facts[t], avail.get(t, {}), prep[t], sector.get(t), d)
            if o:
                obs.append(o)
        if (n + 1) % 100 == 0:
            print(f"  observed {n + 1}/{len(tickers)} tickers, {len(obs)} obs", flush=True)
    df = pd.DataFrame(obs)
    df = df[~df["excluded"]].copy()
    df = score_dates(df)
    df.to_csv(SCRATCH / "backtest_observations.csv", index=False)
    print(f"observations: {len(df)} over {df['date'].nunique()} dates; avg names/date {len(df) / df['date'].nunique():.0f}", flush=True)

    out = ["# Factor backtest (US, quarterly rebalance 2019-2025)\n"]
    cover = {f: int(df[f].notna().sum()) for f in FACTORS}
    out.append(f"observations={len(df)}  dates={df['date'].nunique()}  coverage={cover}\n")
    out.append("## All names\n" + fmt(evaluate(df)))
    out.append("\n## Robustness: only tickers that never split (share/price basis cannot mismatch)\n" + fmt(evaluate(df[df["no_split"]])))
    early = df[pd.to_datetime(df["date"]) < "2022-01-01"]
    late = df[pd.to_datetime(df["date"]) >= "2022-01-01"]
    key = ["mf_proxy", "value_disc", "sbc_disc", "combined", "mom_12_1"]
    out.append("\n## Sub-period 2019-2021 (key factors)\n" + fmt(evaluate(early, key, (6, 12))))
    out.append("\n## Sub-period 2022-2025 (key factors)\n" + fmt(evaluate(late, key, (6, 12))))
    text = "\n".join(out)
    (SCRATCH / "backtest_report.txt").write_text(text, encoding="utf-8")
    print(text)
    sys.stdout.flush()
    client.close()
    os._exit(0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    main(ap.parse_args().refresh)
