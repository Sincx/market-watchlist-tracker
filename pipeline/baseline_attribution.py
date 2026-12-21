"""Read-only baseline: how have the existing trading processes actually done?

Closed equity trades from every portfolio that makes its own decisions, with returns that include
partial exits (realized_pnl_partial), compared with SPY over the same holding period, then cut by
portfolio / strategy / signal source / holding time / exit reason.

Assumptions (stated in the output): realized_pnl_partial is cash P&L from earlier T1/T2 sells that is
NOT reflected in entry/exit price; the position basis is entry_price * shares as recorded. Short
trades are scored as -(exit/entry - 1). Currency does not matter (ratios) except for GBX/GBP labels,
which cancel in the ratio. SPY is the US benchmark for every trade, including UK/EU names.

  python baseline_attribution.py [--out report.md]
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date

import numpy as np
import pandas as pd

import db

PORTFOLIOS = ("paper-trading-p1", "trading-portfolio", "recommended-trades", "burry-shadow")


def load(client) -> tuple[pd.DataFrame, pd.Series]:
    t = pd.DataFrame(db.query(client, f"""
        SELECT t.trade_id, t.portfolio_id, COALESCE(t.strategy_id, '') strategy, t.ticker, t.exchange, t.direction,
               t.instrument_type, t.entry_date, t.entry_price, t.exit_date, t.exit_price, t.shares, t.stop_loss,
               t.target1, t.target2, COALESCE(t.realized_pnl_partial, 0) partial, s.source signal_source
        FROM trades t LEFT JOIN signals s ON s.signal_id = t.source_signal_id
        WHERE t.status = 'closed' AND t.portfolio_id IN ({",".join("'" + p + "'" for p in PORTFOLIOS)})
          AND t.instrument_type = 'equity' AND t.entry_price > 0 AND t.exit_price > 0 AND t.exit_date IS NOT NULL;
    """))
    spy = pd.DataFrame(db.query(client, "SELECT date, close FROM prices WHERE ticker = 'SPY' AND exchange = 'US' ORDER BY date;"))
    return t, spy.set_index("date")["close"]


def spy_ret(spy: pd.Series, d0: str, d1: str) -> float | None:
    if not isinstance(d0, str) or not isinstance(d1, str):   # entry_date is missing on some imported trades
        return None
    a = spy[spy.index <= d0[:10]]
    b = spy[spy.index <= d1[:10]]
    if a.empty or b.empty or d0[:10] < spy.index[0]:
        return None
    return float(b.iloc[-1] / a.iloc[-1] - 1.0)


def load_open(client) -> pd.DataFrame:
    """Open equity positions marked at the latest close, so winners that are still running are counted."""
    return pd.DataFrame(db.query(client, f"""
        SELECT t.portfolio_id, COALESCE(t.strategy_id, '') strategy, t.ticker, t.direction, t.entry_date, t.entry_price,
               (SELECT p.close FROM prices p WHERE p.ticker = t.ticker AND p.exchange = t.exchange ORDER BY p.date DESC LIMIT 1) last_close,
               (SELECT p.date FROM prices p WHERE p.ticker = t.ticker AND p.exchange = t.exchange ORDER BY p.date DESC LIMIT 1) last_date
        FROM trades t WHERE t.status = 'open' AND t.instrument_type = 'equity' AND t.entry_price > 0
          AND t.portfolio_id IN ({",".join("'" + p + "'" for p in PORTFOLIOS)});"""))


def open_section(o: pd.DataFrame, spy: pd.Series):
    if o.empty:
        return "(no open positions)", o
    o = o.dropna(subset=["last_close"]).copy()
    sign = np.where(o["direction"] == "short", -1.0, 1.0)
    o["ret_total"] = sign * (o["last_close"] / o["entry_price"] - 1.0)
    o["bench"] = [spy_ret(spy, a, b) for a, b in zip(o["entry_date"], o["last_date"])]
    o["excess"] = o["ret_total"] - sign * o["bench"]
    o["hold_days"] = (pd.to_datetime(o["last_date"], errors="coerce") - pd.to_datetime(o["entry_date"].str[:10], errors="coerce")).dt.days
    return table(o, ["portfolio_id", "strategy"], "OPEN, marked at last close"), o


def exit_reason(r) -> str:
    stop, t1, t2 = r["stop_loss"], r["target1"], r["target2"]
    px, long_ = r["exit_price"], r["direction"] != "short"
    if stop and ((long_ and px <= stop * 1.02) or (not long_ and px >= stop * 0.98)):
        return "stop"
    if t2 and ((long_ and px >= t2 * 0.98) or (not long_ and px <= t2 * 1.02)):
        return "t2"
    if t1 and ((long_ and px >= t1 * 0.98) or (not long_ and px <= t1 * 1.02)):
        return "t1"
    if not stop and not t1:
        return "no-levels-recorded"
    return "discretionary/signal"


def enrich(t: pd.DataFrame, spy: pd.Series) -> pd.DataFrame:
    t = t.copy()
    sign = np.where(t["direction"] == "short", -1.0, 1.0)
    px_ret = sign * (t["exit_price"] / t["entry_price"] - 1.0)
    basis = t["entry_price"] * t["shares"].where(t["shares"] > 0)
    part = (t["partial"] / basis).fillna(0.0)
    t["ret_price"], t["ret_total"] = px_ret, px_ret + part
    t["hold_days"] = (pd.to_datetime(t["exit_date"].str[:10], errors="coerce") - pd.to_datetime(t["entry_date"].str[:10], errors="coerce")).dt.days
    t["bench"] = [spy_ret(spy, a, b) for a, b in zip(t["entry_date"], t["exit_date"])]
    t["excess"] = t["ret_total"] - sign * t["bench"]
    t["exit_reason"] = t.apply(exit_reason, axis=1)
    t["hold_bucket"] = pd.cut(t["hold_days"], [-1, 3, 10, 30, 90, 10000], labels=["0-3d", "4-10d", "11-30d", "31-90d", ">90d"])
    t["signal_source"] = t["signal_source"].fillna("(none)")
    t["entry_month"] = t["entry_date"].str[:7].fillna("(no entry date)")
    t["hold_bucket"] = t["hold_bucket"].cat.add_categories("(unknown)").fillna("(unknown)")
    return t


def summarise(g: pd.DataFrame) -> dict:
    n = len(g)
    ex = g["excess"].dropna()
    se = ex.std(ddof=1) / np.sqrt(len(ex)) if len(ex) > 2 else np.nan
    return {"n": n, "avg_ret": g["ret_total"].mean(), "median_ret": g["ret_total"].median(),
            "win_rate": (g["ret_total"] > 0).mean(), "avg_hold_d": g["hold_days"].mean(),
            "avg_excess_vs_spy": ex.mean() if len(ex) else np.nan,
            "excess_t": ex.mean() / se if se and se > 0 else np.nan}


def table(t: pd.DataFrame, by, label: str) -> str:
    rows = []
    for k, g in t.groupby(by, observed=True):
        s = summarise(g)
        rows.append({label: k if not isinstance(k, tuple) else " / ".join(map(str, k)), **s})
    d = pd.DataFrame(rows)
    if d.empty:
        return "(none)"
    for c in ("avg_ret", "median_ret", "win_rate", "avg_excess_vs_spy"):
        d[c] = d[c].map(lambda v: "" if pd.isna(v) else f"{v * 100:+.1f}%")
    d["avg_hold_d"] = d["avg_hold_d"].map(lambda v: f"{v:.0f}")
    d["excess_t"] = d["excess_t"].map(lambda v: "" if pd.isna(v) else f"{v:+.1f}")
    return d.to_string(index=False)


def build_report(t: pd.DataFrame, open_text: str = "", o: pd.DataFrame | None = None) -> str:
    out = [f"# Baseline attribution - closed equity trades ({date.today()})\n",
           f"{len(t)} closed trades; returns include partial exits; excess is vs SPY over each holding period "
           f"({t['bench'].notna().sum()} trades have a benchmark; {t['entry_date'].isna().sum()} have no entry date; others pre-date the SPY history).\n",
           "## By portfolio\n" + table(t, "portfolio_id", "portfolio"),
           "\n## By portfolio / strategy\n" + table(t, ["portfolio_id", "strategy"], "portfolio / strategy"),
           "\n## By signal source\n" + table(t, "signal_source", "source"),
           "\n## By holding time\n" + table(t, "hold_bucket", "hold"),
           "\n## By exit reason\n" + table(t, "exit_reason", "exit"),
           "\n## By entry month\n" + table(t, "entry_month", "month")]
    if open_text:
        out.append("\n## Open positions (unrealised, same measures) - closed-only stats are biased toward quick exits\n" + open_text)
    if o is not None and len(o):
        cols = ["portfolio_id", "strategy", "ret_total", "excess", "hold_days"]
        both = pd.concat([t[cols], o[cols]])
        both["ret_total"] = both["ret_total"].astype(float)
        out.append("\n## COMBINED closed + open (the fairest single view)\n" + table(both, "portfolio_id", "portfolio")
                   + "\n(median is more reliable than mean: a few open paper-trader names are up 100%+)")
    ps = t[t["portfolio_id"] == "paper-trading-p1"]
    if len(ps):
        out.append("\n## Paper trader: what the rules did\n" + table(ps, "exit_reason", "exit")
                   + f"\nreturn with vs without partial exits: {ps['ret_total'].mean() * 100:+.1f}% vs {ps['ret_price'].mean() * 100:+.1f}%")
        win, lose = ps[ps["ret_total"] > 0], ps[ps["ret_total"] <= 0]
        if len(win) and len(lose):
            out.append(f"avg winner {win['ret_total'].mean() * 100:+.1f}% (hold {win['hold_days'].mean():.0f}d) | "
                       f"avg loser {lose['ret_total'].mean() * 100:+.1f}% (hold {lose['hold_days'].mean():.0f}d)")
    return "\n".join(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    c = db.get_client()
    print("loading trades + SPY...", flush=True)
    trades, spy = load(c)
    print(f"loaded {len(trades)} trades, {len(spy)} SPY bars", flush=True)
    open_text, open_df = open_section(load_open(c), spy)
    report = build_report(enrich(trades, spy), open_text, open_df)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(report)
    print(report)
    sys.stdout.flush()
    os._exit(0)
