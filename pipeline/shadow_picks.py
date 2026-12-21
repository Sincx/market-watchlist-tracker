"""Shadow pick log and scorer: compare the skills-based daily picks with the existing paper trader.

Three arms are scored identically, by forward return from the pick's reference price:
  paper-trader  - entries of portfolio paper-trading-p1 (read from `trades`; never written here)
  skills        - picks logged by the fred-skills-picks scheduled task through `log`
  SPY           - same dates, same horizons (the yardstick)

`log` writes ONLY to the new shadow_picks table. It never touches trades, signals or cash_ledger.
Every pick is recorded, gate PASS or FAIL, so the report can show whether the gate itself helps.

  python shadow_picks.py init
  python shadow_picks.py log --ticker AAPL --exchange US --stop 180 --thesis "..." --falsifier "..." \
        [--target 250] [--conviction med] [--catalyst-date 2027-01-28] [--arm skills]
  python shadow_picks.py score [--arm skills]      # per-pick forward returns table
  python shadow_picks.py report                    # arm / strategy vs SPY, gate pass vs fail
  python shadow_picks.py export [--out PATH]       # JSON for the dashboard (picks + scores + summaries)

Strategies ('sleeves'): value-screen (the original screener pick), dividend-growth, quality-compounder (see
strategy_screens.py). Each strategy is scored on its own against SPY and against the paper trader.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

import db

HORIZONS = (7, 28, 84)            # calendar days after the pick date
DDL = """
CREATE TABLE IF NOT EXISTS shadow_picks (
    pick_id TEXT PRIMARY KEY,
    pick_date TEXT NOT NULL,
    arm TEXT NOT NULL,
    ticker TEXT NOT NULL,
    exchange TEXT NOT NULL,
    direction TEXT DEFAULT 'long',
    ref_price REAL,
    stop REAL,
    target REAL,
    conviction TEXT,
    thesis TEXT,
    falsifier TEXT,
    catalyst_date TEXT,
    gate_pass INTEGER,
    gate_notes TEXT,
    valuation_json TEXT,
    created_at TEXT,
    strategy TEXT DEFAULT 'value-screen'
);
"""
CREATE_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS idx_shadow_picks_unique2 ON shadow_picks (pick_date, arm, strategy, ticker, exchange);"
STRATEGIES = ("value-screen", "dividend-growth", "quality-compounder")


def init(client) -> None:
    db.query(client, DDL)
    cols = {r["name"] for r in db.query(client, "PRAGMA table_info(shadow_picks);")}
    if "strategy" not in cols:                       # 2026-12-22 migration: strategy sleeves
        db.query(client, "ALTER TABLE shadow_picks ADD COLUMN strategy TEXT DEFAULT 'value-screen';")
        db.query(client, "UPDATE shadow_picks SET strategy = 'value-screen' WHERE strategy IS NULL;")
    db.query(client, "DROP INDEX IF EXISTS idx_shadow_picks_unique;")
    db.query(client, CREATE_INDEX)


def gate(client, ticker: str, exchange: str, ref: float, stop: float | None, thesis: str, falsifier: str,
         today: date) -> tuple[bool, list[str], dict]:
    """The pre-trade checklist. Returns (pass, notes, valuation snapshot). Hypotheses, not proven rules:
    the 2026-12-21 backtest found valuation only weakly predictive, so the valuation test is a loose
    'not hugely overvalued' check; the point is to log it and see whether PASS beats FAIL in the report."""
    notes, ok = [], True
    if not thesis or len(thesis.strip()) < 40:
        ok = False; notes.append("FAIL thesis missing/too short")
    if not falsifier or not any(ch.isdigit() for ch in falsifier):
        ok = False; notes.append("FAIL falsifier must contain a measurable number or date")
    if stop is None or ref is None or not (0.03 <= (ref - stop) / ref <= 0.25):
        ok = False; notes.append("FAIL stop missing or outside 3-25% below the reference price")
    val = (db.query(client, "SELECT * FROM v_screener_valuations WHERE ticker = :t AND exchange = :e;", {"t": ticker, "e": exchange}) or [{}])[0]
    snap = {k: val.get(k) for k in ("dcf_discount_pct", "dcf_confidence", "dcf_sbc_discount_pct", "dcf_sbc_confidence", "book_value_per_share")}
    for disc, conf in (("dcf_sbc_discount_pct", "dcf_sbc_confidence"), ("dcf_discount_pct", "dcf_confidence")):
        if val.get(disc) is not None and val.get(conf) in ("medium", "high") and val[disc] < -60:
            ok = False; notes.append(f"FAIL price is {abs(val[disc]):.0f}% above {disc.split('_discount')[0]} fair value ({val[conf]} confidence)")
            break
    cal = (db.query(client, "SELECT next_expected_date, next_expected_form, days_until FROM v_filings_calendar_upcoming WHERE ticker = :t AND exchange = :e;",
                    {"t": ticker, "e": exchange}) or [{}])[0]
    if cal.get("days_until") is not None and 0 <= cal["days_until"] <= 7:
        ok = False; notes.append(f"FAIL {cal['next_expected_form']} expected in {cal['days_until']} days (event risk inside the first week)")
    if not notes:
        notes.append("all checks passed")
    return ok, notes, snap


def log_pick(client, a: argparse.Namespace) -> dict:
    init(client)
    t, ex = a.ticker.upper(), a.exchange
    last = (db.query(client, "SELECT date, close FROM prices WHERE ticker = :t AND exchange = :e ORDER BY date DESC LIMIT 1;", {"t": t, "e": ex}) or [None])[0]
    if not last:
        raise SystemExit(f"no prices for {t} ({ex}); not logged")
    ref = a.ref_price or last["close"]
    today = date.today()
    ok, notes, snap = gate(client, t, ex, ref, a.stop, a.thesis, a.falsifier, today)
    row = {"pick_id": str(uuid.uuid4()), "pick_date": a.pick_date or today.isoformat(), "arm": a.arm, "ticker": t, "exchange": ex,
           "direction": "long", "ref_price": ref, "stop": a.stop, "target": a.target, "conviction": a.conviction,
           "thesis": a.thesis, "falsifier": a.falsifier, "catalyst_date": a.catalyst_date, "gate_pass": 1 if ok else 0,
           "gate_notes": "; ".join(notes), "valuation_json": json.dumps(snap), "created_at": datetime.now(timezone.utc).isoformat(),
           "strategy": a.strategy}
    dup = db.query(client, "SELECT pick_id FROM shadow_picks WHERE pick_date = :d AND arm = :a AND strategy = :s AND ticker = :t AND exchange = :e;",
                   {"d": row["pick_date"], "a": a.arm, "s": a.strategy, "t": t, "e": ex})
    if dup:
        print(f"already logged today: {t} ({a.arm}) - no change")
        return {"status": "duplicate"}
    db.upsert(client, "shadow_picks", [row])
    print(f"logged {t} ({ex}) arm={a.arm} strategy={a.strategy} ref {ref} (price date {last['date']}) gate={'PASS' if ok else 'FAIL'}: {row['gate_notes']}")
    return {"status": "logged", "gate_pass": ok}


# ── scoring ──────────────────────────────────────────────────────────────────

def _close_on_or_before(series: pd.Series, d: str) -> float | None:
    s = series[series.index <= d]
    return float(s.iloc[-1]) if len(s) else None


def _closes(client, ticker: str, exchange: str) -> pd.Series:
    rows = db.query(client, "SELECT date, close FROM prices WHERE ticker = :t AND exchange = :e ORDER BY date;", {"t": ticker, "e": exchange})
    return pd.Series({r["date"]: r["close"] for r in rows}, dtype=float)


def collect(client, arm: str | None = None) -> pd.DataFrame:
    init(client)
    sp = pd.DataFrame(db.query(client, "SELECT * FROM shadow_picks;"))
    sp = sp.rename(columns={"pick_date": "date", "ref_price": "ref"}) if len(sp) else pd.DataFrame()
    pt = pd.DataFrame(db.query(client, """
        SELECT substr(entry_date, 1, 10) date, ticker, exchange, entry_price ref, stop_loss stop, 1 gate_pass, 'paper-trader' arm, 'paper-trader' strategy
        FROM trades WHERE portfolio_id = 'paper-trading-p1' AND instrument_type = 'equity' AND entry_date IS NOT NULL AND entry_price > 0
          AND (direction IS NULL OR direction != 'short');"""))
    frames = [f for f in (sp, pt) if len(f)]
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    return df if arm is None else df[df["arm"] == arm]


def score(client, df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    cache: dict[tuple[str, str], pd.Series] = {}
    spy = _closes(client, "SPY", "US")
    last_day = max(spy.index) if len(spy) else date.today().isoformat()
    rows = []
    for r in df.itertuples():
        key = (r.ticker, r.exchange)
        if key not in cache:
            cache[key] = _closes(client, *key)
        px = cache[key]
        rec = {"arm": r.arm, "strategy": getattr(r, "strategy", None) or "value-screen", "date": r.date, "ticker": r.ticker,
               "exchange": r.exchange, "ref": r.ref, "stop": getattr(r, "stop", None), "gate_pass": getattr(r, "gate_pass", None)}
        spy0 = _close_on_or_before(spy, r.date)
        for h in HORIZONS:
            tgt = (date.fromisoformat(r.date) + timedelta(days=h)).isoformat()
            if tgt > last_day or not len(px):
                rec[f"r{h}"] = rec[f"x{h}"] = None
                continue
            p1, s1 = _close_on_or_before(px, tgt), _close_on_or_before(spy, tgt)
            ret = p1 / r.ref - 1.0 if p1 and r.ref else None
            bench = s1 / spy0 - 1.0 if s1 and spy0 else None
            rec[f"r{h}"], rec[f"x{h}"] = ret, (ret - bench) if ret is not None and bench is not None else None
        # stop-aware worst case: did the low-frequency close series ever close below the stop before the horizon?
        rows.append(rec)
    return pd.DataFrame(rows)


def _summary(s: pd.DataFrame) -> pd.DataFrame:
    out = []
    for h in HORIZONS:
        r, x = s[f"r{h}"].dropna(), s[f"x{h}"].dropna()
        if r.empty:
            continue
        se = x.std(ddof=1) / np.sqrt(len(x)) if len(x) > 2 else np.nan
        out.append({"horizon": f"{h}d", "n": len(r), "avg_ret": f"{r.mean() * 100:+.1f}%", "median": f"{r.median() * 100:+.1f}%",
                    "win": f"{(r > 0).mean():.0%}", "avg_vs_SPY": f"{x.mean() * 100:+.1f}%",
                    "t": "" if pd.isna(se) or se == 0 else f"{x.mean() / se:+.1f}"})
    return pd.DataFrame(out)


def report(client) -> str:
    sc = score(client, collect(client))
    if sc.empty:
        return "No picks logged or scored yet."
    out = [f"# Shadow-pick report ({date.today()})",
           "Forward returns from each pick's reference price; vs SPY over the same dates. Small samples: read the t column, not the average.\n"]
    for (arm, strat), g in sc.groupby(["arm", "strategy"]):
        label = arm if arm == "paper-trader" else f"{arm} / {strat}"
        out.append(f"## {label}  ({len(g)} picks, {g['date'].min()} to {g['date'].max()})")
        sm = _summary(g)
        out.append(sm.to_string(index=False) if len(sm) else "(no pick is old enough to score yet)")
    sk = sc[sc["arm"].isin(["skills", "skills-bench"])]
    if len(sk) and sk["gate_pass"].notna().any():
        for flag, name in ((1, "GATE PASS"), (0, "GATE FAIL")):
            g = sk[sk["gate_pass"] == flag]
            if len(g):
                sm = _summary(g)
                out.append(f"\n## skills picks - {name} ({len(g)})\n" + (sm.to_string(index=False) if len(sm) else "(not old enough to score yet)"))
    return "\n".join(out)


def export(client, out_path: str) -> str:
    """JSON for the dashboard: every pick with its scored returns, plus the per-group summaries. Read-only."""
    sc = score(client, collect(client))
    meta = pd.DataFrame(db.query(client, "SELECT pick_id, pick_date, arm, strategy, ticker, exchange, target, conviction, thesis, falsifier, "
                                         "catalyst_date, gate_notes FROM shadow_picks;"))
    picks = []
    if len(sc):
        sc = sc.where(pd.notna(sc), None)
        for r in sc.to_dict("records"):
            m = {}
            if len(meta):
                hit = meta[(meta["pick_date"] == r["date"]) & (meta["arm"] == r["arm"]) & (meta["ticker"] == r["ticker"]) & (meta["strategy"] == r["strategy"])]
                m = hit.iloc[0].to_dict() if len(hit) else {}
            picks.append({**{k: (None if (isinstance(v, float) and np.isnan(v)) else v) for k, v in r.items()},
                          "thesis": m.get("thesis"), "falsifier": m.get("falsifier"), "target": m.get("target"),
                          "conviction": m.get("conviction"), "catalyst_date": m.get("catalyst_date"), "gate_notes": m.get("gate_notes")})
    groups = []
    for (arm, strat), g in (sc.groupby(["arm", "strategy"]) if len(sc) else []):
        row = {"arm": arm, "strategy": strat, "picks": int(len(g)), "first": g["date"].min(), "last": g["date"].max(), "horizons": {}}
        for h in HORIZONS:
            r, x = g[f"r{h}"].dropna(), g[f"x{h}"].dropna()
            if len(r):
                se = x.std(ddof=1) / np.sqrt(len(x)) if len(x) > 2 else np.nan
                row["horizons"][f"{h}d"] = {"n": int(len(r)), "avg_ret": float(r.mean()), "win": float((r > 0).mean()),
                                            "avg_vs_spy": float(x.mean()), "t": None if pd.isna(se) or se == 0 else float(x.mean() / se)}
        groups.append(row)
    doc = {"generated_at": datetime.now(timezone.utc).isoformat(), "note": "Forward returns from each pick's reference price, vs SPY over the same "
           "dates. Nothing is conclusive until a group has 30+ scored picks.", "groups": groups, "picks": picks}
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:        # plain UTF-8, no BOM
        json.dump(doc, fh, indent=1, default=str)
    return f"wrote {out_path}: {len(picks)} picks, {len(groups)} groups"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    lg = sub.add_parser("log")
    lg.add_argument("--ticker", required=True)
    lg.add_argument("--exchange", choices=["US", "UK", "EU"], default="US")
    lg.add_argument("--arm", default="skills")
    lg.add_argument("--strategy", choices=list(STRATEGIES), default="value-screen")
    lg.add_argument("--stop", type=float)
    lg.add_argument("--target", type=float)
    lg.add_argument("--ref-price", type=float, default=None)
    lg.add_argument("--conviction", default=None)
    lg.add_argument("--thesis", default="")
    lg.add_argument("--falsifier", default="")
    lg.add_argument("--catalyst-date", default=None)
    lg.add_argument("--pick-date", default=None)
    sc_ = sub.add_parser("score")
    sc_.add_argument("--arm", default=None)
    sub.add_parser("report")
    ex_ = sub.add_parser("export")
    ex_.add_argument("--out", default=r"C:\Users\Mike\fred-dashboard\data\comparison\scorecard.json")
    a = ap.parse_args()
    c = db.get_client()
    if a.cmd == "init":
        init(c); print("shadow_picks ready")
    elif a.cmd == "log":
        log_pick(c, a)
    elif a.cmd == "score":
        print(score(c, collect(c, a.arm)).to_string(index=False))
    elif a.cmd == "export":
        print(export(c, a.out))
    else:
        print(report(c))
    sys.stdout.flush()
    os._exit(0)
