"""Point-in-time backtest of the strategy sleeves (dividend growth, quality compounder) on the US universe.

Same machinery and caveats as backtest_factors.py (filing-date visibility, as-reported prices, total-return
forward returns, survivorship in today's universe, one market regime). For each quarterly date it builds the
sleeve from only the statements visible then, and compares the sleeve's forward return with the average of
ALL names that quarter.  Read-only research tool.

  python backtest_sleeves.py     # needs the bt_*.pkl caches from backtest_factors.py
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pandas as pd

import backtest_factors as bf
import db
import filings
import strategy_screens as ss

TOP_N = 15


def observe_sleeve(t, rows, avail, px, d, kind="standard"):
    i = bf._pos(px["idx"], d)
    if i is None or (px["idx"][i].date() - d).days > 7:
        return None
    fin = filings.build_financials(bf.visible_rows(rows, avail, d.isoformat()))
    ends = sorted(fin["annual"])
    if len(ends) < 3 or (d - pd.Timestamp(ends[-1]).date()).days > 540:
        return None
    sh = fin["annual"][ends[-1]].get("shares_diluted")
    price = float(px["close"][i] * px["later"][i])
    if not sh or sh <= 0 or price <= 0:
        return None
    f = ss.features(fin, price * sh, price, kind)
    if not f:
        return None
    f.update({"ticker": t, "date": d, "no_split": px["no_split"]})
    for h in bf.HORIZONS:
        k = bf._pos(px["idx"], bf.add_months(d, h))
        ok = k is not None and k > i and (px["idx"][k].date() - bf.add_months(d, h)).days <= 7 and px["idx"][-1].date() >= bf.add_months(d, h)
        f[f"fwd{h}"] = (px["adj"][k] / px["adj"][i] - 1.0) if ok else None
    return f


def evaluate_sleeve(df: pd.DataFrame, sleeve: str, kinds=None, pool: str = "all", label: str | None = None, min_names: int = 5) -> list[dict]:
    """Sleeve return minus the average of a comparison pool, per quarter.
    kinds: restrict the sleeve to these company kinds (membership is still ranked across all kinds).
    pool: 'all' every name observed that quarter | 'payers' only names paying a dividend for 3+ years | 'standard' operating companies."""
    out = []
    for h in bf.HORIZONS:
        col = f"fwd{h}"
        diffs_all, diffs_top, counts, sleeve_avg = [], [], [], []
        for _, g in df.groupby("date"):
            g = g[g[col].notna()]
            if len(g) < bf.MIN_XSECTION:
                continue
            res = ss.rank_sleeve(g, sleeve)
            if kinds:
                res = res[res["kind"].isin(kinds)]
            if len(res) < min_names:
                continue
            base = {"all": g, "payers": g[(g["dps_years"] >= 3) & (g["div_yield"] > 0)], "standard": g[g["kind"] == "standard"]}[pool]
            if len(base) < bf.MIN_XSECTION:
                continue
            allr = bf.winsor(base[col])
            wr = bf.winsor(g[col])
            counts.append(len(res))
            sleeve_avg.append(wr.loc[res.index].mean())
            diffs_all.append(sleeve_avg[-1] - allr.mean())
            diffs_top.append(wr.loc[res.head(TOP_N).index].mean() - allr.mean())
        if len(diffs_all) < 4:
            continue
        n_eff = len(diffs_all) / max(1, h / 3)
        def tstat(x):
            sd = np.std(x, ddof=1)
            return np.mean(x) / (sd / np.sqrt(n_eff)) if sd > 0 else np.nan
        out.append({"sleeve": label or sleeve, "h": f"{h}m", "dates": len(diffs_all), "avg_names": int(np.mean(counts)),
                    "sleeve_ret": f"{np.mean(sleeve_avg) * 100:+.1f}%",
                    "vs_pool": f"{np.mean(diffs_all) * 100:+.1f}%", "t": f"{tstat(diffs_all):+.1f}", "pos_dates": f"{np.mean(np.array(diffs_all) > 0):.0%}",
                    f"top{TOP_N}_vs_pool": f"{np.mean(diffs_top) * 100:+.1f}%", "t_top": f"{tstat(diffs_top):+.1f}"})
    return out


VARIANTS = [   # (label, sleeve, kinds, pool)
    ("div-growth ALL kinds vs all names", "dividend-growth", None, "all"),
    ("div-growth ALL kinds vs dividend payers", "dividend-growth", None, "payers"),
    ("div-growth standard only (old definition) vs all", "dividend-growth", ["standard"], "all"),
    ("  of which financial", "dividend-growth", ["financial"], "all"),
    ("  of which utility", "dividend-growth", ["utility"], "all"),
    ("  of which reit", "dividend-growth", ["reit"], "all"),
    ("quality-compounder vs standard names", "quality-compounder", None, "standard"),
]


def run_variants(df: pd.DataFrame, horizons=None) -> pd.DataFrame:
    rows = []
    for label, sl, kinds, pool in VARIANTS:
        rows += [r for r in evaluate_sleeve(df, sl, kinds, pool, label, 3 if kinds and kinds != ["standard"] else 5) if horizons is None or r["h"] in horizons]
    return pd.DataFrame(rows)


def main() -> None:
    client = db.get_client()
    uni, sector = bf._cached("bt_meta.pkl", False, lambda: bf.load_meta(client))
    facts = bf._cached("bt_facts.pkl", False, lambda: bf.load_facts(client, [u["ticker"] for u in uni]))
    avail = bf._cached("bt_avail.pkl", False, lambda: bf.load_avail(client))
    prices = bf._cached("bt_prices.pkl", False, lambda: {})
    prep = {t: bf.prep_price(df) for t, df in prices.items()}
    dates = bf.rebalance_dates()
    obs = []
    tickers = [u["ticker"] for u in uni]
    for n, t in enumerate(tickers):
        if t not in prep or t not in facts:
            continue
        kind = ss.sector_kind(sector.get(t))
        for d in dates:
            o = observe_sleeve(t, facts[t], avail.get(t, {}), prep[t], d, kind)
            if o:
                obs.append(o)
        if (n + 1) % 100 == 0:
            print(f"  {n + 1}/{len(tickers)} tickers, {len(obs)} obs", flush=True)
    df = pd.DataFrame(obs)
    df.to_csv(bf.SCRATCH / "sleeve_observations.csv", index=False)
    kinds = df.drop_duplicates("ticker")["kind"].value_counts().to_dict()
    lines = ["# Sleeve backtest v2 (US, quarterly 2019-2025), full universe: financials, utilities and REITs are included with their own payout tests.",
             "'vs_pool' = sleeve return minus the average of the pool named in the row label; t adjusts for overlapping horizons.",
             f"company kinds in the universe: {kinds}\n"]
    lines.append("## All names\n" + run_variants(df).to_string(index=False))
    lines.append("\n## Never-split tickers only\n" + run_variants(df[df["no_split"]]).to_string(index=False))
    early, late = df[pd.to_datetime(df["date"]) < "2022-01-01"], df[pd.to_datetime(df["date"]) >= "2022-01-01"]
    for name, part in (("2019-2021", early), ("2022-2025", late)):
        lines.append(f"\n## Sub-period {name}\n" + run_variants(part, ("6m", "12m")).to_string(index=False))
    text = "\n".join(lines)
    (bf.SCRATCH / "sleeve_report_v2.txt").write_text(text, encoding="utf-8")
    print(text)
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
