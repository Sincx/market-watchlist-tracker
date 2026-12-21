"""Fred context pack: everything the system knows about one or more tickers, in one read-only call.

This is the adapter that lets the generic equity-research skills (thesis tracker, earnings preview,
catalyst calendar, idea generation, morning note...) work from Mike's own data instead of Bloomberg /
FactSet: Turso prices, ratios, valuations, filing calendar, investor positions, signals, open trades
with their stated thesis, plus the wiki pages that mention the ticker.

Never writes to Turso or the wiki.

  python fred_context.py AAPL MSFT            # markdown pack per ticker
  python fred_context.py SHEL --exchange UK
  python fred_context.py AAPL --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

import db

WIKI = Path(os.environ.get("FRED_WIKI", r"C:\Users\Mike\Documents\Fred\Fred"))
WIKI_FINANCE = WIKI / "wiki" / "finance"

# Backtest result 2026-12-21 (US, 2019-2025, quarterly, point-in-time; see backtest_factors.py). Shown with every
# valuation so a skill never presents a DCF discount as more than it is.
BACKTEST_NOTE = ("Backtest (US 2019-25): valuation discounts ranked forward returns only weakly (rank correlation "
                 "+0.02 to +0.08 at 3-12m; SBC-adjusted DCF discount best, ~t 2). The top-ranked fifth did not beat "
                 "the average stock. Use as a sanity check and context, not as a buy trigger.")
KNOWN_PRICE_ISSUES = {"BCG": "price is in pounds but labelled GBX", "CPG": "bad ~31p price in prices table",
                      "IHG": "odd price/currency in prices table"}


def _one(rows):
    return rows[0] if rows else None


def gather(client, ticker: str, exchange: str | None = None, brief: bool = False) -> dict:
    t = ticker.upper()
    p = {"t": t}
    uni = db.query(client, "SELECT * FROM universe WHERE ticker = :t ORDER BY (exchange = :x) DESC, active DESC LIMIT 1;",
                   {"t": t, "x": exchange or ""})
    u = _one(uni)
    ex = exchange or (u["exchange"] if u else "US")
    pe = {"t": t, "e": ex}
    out: dict = {"ticker": t, "exchange": ex, "as_of": date.today().isoformat(), "universe": u}

    out["price"] = _one(db.query(client, """
        SELECT date, close, currency, ma20, ma50, ma200, rsi14, macd_signal, vol_ratio, technical_rating, atr14
        FROM prices WHERE ticker = :t AND exchange = :e ORDER BY date DESC LIMIT 1;""", pe))
    out["return_1y"] = None
    px = db.query(client, "SELECT date, close FROM prices WHERE ticker = :t AND exchange = :e ORDER BY date DESC LIMIT 260;", pe)
    if len(px) > 120:
        out["return_since"] = {"from": px[-1]["date"], "pct": round((px[0]["close"] / px[-1]["close"] - 1) * 100, 1)}
    out["fundamentals"] = _one(db.query(client, """
        SELECT as_of_date, sector, mkt_cap, pe, fwd_pe, rev_growth, eps_growth, div_yield, earnings_yield, roic, roe, ev_ebit,
               revenue, ebit, net_income, operating_cash_flow, capex, sbc_expense, total_debt, cash_and_equivalents
        FROM fundamentals WHERE ticker = :t AND exchange = :e ORDER BY as_of_date DESC LIMIT 1;""", pe))
    out["valuation"] = _one(db.query(client, "SELECT * FROM v_screener_valuations WHERE ticker = :t AND exchange = :e;", pe))
    out["valuation_detail"] = db.query(client, """
        SELECT method, fair_value, discount_rate, terminal_growth_rate, confidence, current_price, discount_pct, run_date
        FROM v_valuations_latest WHERE ticker = :t AND exchange = :e;""", pe)
    out["magic_formula"] = _one(db.query(client, "SELECT * FROM v_investment_opportunities WHERE ticker = :t AND exchange = :e;", pe))
    out["filing_calendar"] = _one(db.query(client, "SELECT * FROM v_filings_calendar_upcoming WHERE ticker = :t AND exchange = :e;", pe))
    out["facts_checked"] = _one(db.query(client, "SELECT last_checked_at, last_facts_at, facts_pending FROM filings_calendar WHERE ticker = :t AND exchange = :e;", pe))
    out["investors"] = db.query(client, """
        SELECT display_name, direction, disclosed_date, status FROM v_ticker_investor_positions
        WHERE ticker = :t AND exchange = :e ORDER BY disclosed_date DESC;""", pe)
    out["signals"] = db.query(client, """
        SELECT source, flagged_date, status, substr(detail, 1, 300) detail FROM signals
        WHERE ticker = :t AND exchange = :e ORDER BY flagged_date DESC LIMIT 8;""", pe)
    out["open_trades"] = db.query(client, """
        SELECT portfolio_id, strategy_id, direction, entry_date, entry_price, shares, stop_loss, target1, target2, substr(thesis, 1, 600) thesis
        FROM trades WHERE ticker = :t AND exchange = :e AND status = 'open' ORDER BY entry_date;""", pe)
    out["closed_trades"] = [] if brief else db.query(client, """
        SELECT portfolio_id, strategy_id, direction, entry_date, entry_price, exit_date, exit_price
        FROM trades WHERE ticker = :t AND exchange = :e AND status = 'closed' ORDER BY exit_date DESC LIMIT 5;""", pe)
    out["wiki_pages"] = [] if brief else wiki_mentions(t)
    out["caveats"] = caveats(out)
    return out


def wiki_mentions(ticker: str, cap: int = 12) -> list[dict]:
    if not WIKI_FINANCE.exists():
        return []
    pat = re.compile(rf"(?<![A-Za-z0-9.]){re.escape(ticker)}(?![A-Za-z0-9])")
    hits = []
    for f in WIKI_FINANCE.rglob("*.md"):
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        m = pat.search(text)
        if not m:
            continue
        line = text[max(0, text.rfind("\n", 0, m.start()) + 1):text.find("\n", m.end())].strip()[:200]
        in_name = ticker.lower() in f.name.lower()
        hits.append({"path": str(f.relative_to(WIKI)), "count": len(pat.findall(text)), "in_filename": in_name, "line": line})
    hits.sort(key=lambda h: (not h["in_filename"], -h["count"]))
    return hits[:cap]


def caveats(c: dict) -> list[str]:
    out = [BACKTEST_NOTE]
    if c["ticker"] in KNOWN_PRICE_ISSUES:
        out.append(f"KNOWN PRICE PROBLEM: {KNOWN_PRICE_ISSUES[c['ticker']]} - valuation ratios for this name are unreliable.")
    v = c.get("valuation") or {}
    if not v or all(v.get(k) is None for k in ("dcf_fair_value", "dcf_sbc_fair_value", "book_value_per_share")):
        out.append("No valuation on file (insufficient statements, or a sector valued on book only).")
    for k in ("dcf_confidence", "dcf_sbc_confidence"):
        if v.get(k) == "low":
            out.append(f"{k} is LOW (data thin or the DCF is far from the market price) - treat the figure as indicative only.")
    if c["exchange"] in ("UK", "EU"):
        out.append("UK/EU statements come from Yahoo (as reported, converted at today's FX); the SBC-adjusted DCF is a lower bound there (no RSU/option lines).")
    fc = c.get("facts_checked") or {}
    if fc.get("last_checked_at") and (date.today() - date.fromisoformat(fc["last_checked_at"][:10])).days > 45:
        out.append(f"Filings last checked {fc['last_checked_at'][:10]} - statements may predate the latest report.")
    if fc.get("facts_pending"):
        out.append("A new filing is known but its figures have not arrived yet.")
    if any(i["display_name"] and i["direction"] == "short" for i in c.get("investors") or []):
        out.append("A tracked investor holds a SHORT position here - do not read investor presence as bullish.")
    out.append("13F holdings lag by up to 45 days after quarter end; the investor refresh has known gaps (see memory).")
    return out


def _fmt(v, nd=2):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    return str(v)


def to_markdown(c: dict) -> str:
    L = [f"# Fred context: {c['ticker']} ({c['exchange']})  - as of {c['as_of']}"]
    u = c.get("universe") or {}
    L.append(f"Universe: yahoo {u.get('yahoo_ticker') or c['ticker']} | sector {(c.get('fundamentals') or {}).get('sector') or u.get('sector') or 'n/a'} | "
             f"membership {u.get('index_membership') or 'n/a'}")
    p = c.get("price")
    if p:
        L.append(f"\n## Price and technicals ({p['date']})\nclose {_fmt(p['close'])} {p.get('currency') or ''} | MA20 {_fmt(p['ma20'])} MA50 {_fmt(p['ma50'])} "
                 f"MA200 {_fmt(p['ma200'])} | RSI14 {_fmt(p['rsi14'], 1)} | vol ratio {_fmt(p['vol_ratio'])} | rating {p['technical_rating']} | ATR14 {_fmt(p['atr14'])}")
        if c.get("return_since"):
            L.append(f"Return since {c['return_since']['from']}: {c['return_since']['pct']:+.1f}%")
    f = c.get("fundamentals")
    if f:
        L.append(f"\n## Fundamentals (as of {f['as_of_date']})\nmkt cap {_fmt(f['mkt_cap'], 0)} | P/E {_fmt(f['pe'], 1)} | fwd P/E {_fmt(f['fwd_pe'], 1)} | "
                 f"rev growth {_fmt(f['rev_growth'])}% | EPS growth {_fmt(f['eps_growth'])}% | EY {_fmt(f['earnings_yield'], 1)}% | ROIC {_fmt(f['roic'], 1)}% | "
                 f"EV/EBIT {_fmt(f['ev_ebit'], 1)}\nrevenue {_fmt(f['revenue'], 0)} | EBIT {_fmt(f['ebit'], 0)} | NI {_fmt(f['net_income'], 0)} | "
                 f"OCF {_fmt(f['operating_cash_flow'], 0)} | capex {_fmt(f['capex'], 0)} | SBC {_fmt(f['sbc_expense'], 0)} | debt {_fmt(f['total_debt'], 0)} | cash {_fmt(f['cash_and_equivalents'], 0)}")
    v = c.get("valuation")
    if v:
        L.append(f"\n## Valuation (fair value per share; discount = (fair value - price) / fair value, so NEGATIVE means the price is ABOVE fair value)\nDCF {_fmt(v['dcf_fair_value'])} ({_fmt(v['dcf_discount_pct'], 1)}% vs price, {v['dcf_confidence'] or 'n/a'}) | "
                 f"SBC-adjusted DCF {_fmt(v['dcf_sbc_fair_value'])} ({_fmt(v['dcf_sbc_discount_pct'], 1)}%, {v['dcf_sbc_confidence'] or 'n/a'}) | "
                 f"book/share {_fmt(v['book_value_per_share'])} | tangible book/share {_fmt(v['tangible_book_value_per_share'])} | Burry dE {_fmt(v['sbc_delta_e'])}")
    m = c.get("magic_formula")
    if m:
        L.append(f"\n## Magic Formula ({m['run_date']})\nrank {m['mf_rank']} | passes thresholds {m['passes_thresholds']} | EY rank {m['ey_rank']} | ROIC rank {m['roic_rank']} | "
                 f"corroborating signals {m['signal_count']}: {m['corroborating_signals']}")
    fc = c.get("filing_calendar")
    if fc:
        L.append(f"\n## Catalysts\nNext expected {fc['next_expected_form']} for period ending {fc['next_period_end']} around {fc['next_expected_date']} "
                 f"({fc['days_until']:+d} days). Last report {fc['last_report_date']} ({fc['last_form']}).")
    if c.get("investors"):
        L.append("\n## Tracked investors\n" + "\n".join(f"- {i['display_name']}: {i['direction']} {i['status']} (disclosed {i['disclosed_date']})" for i in c["investors"]))
    if c.get("signals"):
        L.append("\n## Signals\n" + "\n".join(f"- {s['flagged_date']} {s['source']} [{s['status']}] {s['detail']}" for s in c["signals"]))
    if c.get("open_trades"):
        L.append("\n## Open positions and stated thesis")
        for t in c["open_trades"]:
            L.append(f"- {t['portfolio_id']}/{t['strategy_id'] or '-'} {t['direction']} since {t['entry_date']} @ {_fmt(t['entry_price'])} x {_fmt(t['shares'])} | "
                     f"stop {_fmt(t['stop_loss'])} T1 {_fmt(t['target1'])} T2 {_fmt(t['target2'])}\n  thesis: {t['thesis'] or '(none recorded)'}")
    if c.get("closed_trades"):
        L.append("\n## Recent closed trades\n" + "\n".join(
            f"- {t['portfolio_id']}/{t['strategy_id'] or '-'} {t['direction']} {t['entry_date']} @ {_fmt(t['entry_price'])} -> {t['exit_date']} @ {_fmt(t['exit_price'])}" for t in c["closed_trades"]))
    if c.get("wiki_pages"):
        L.append("\n## Wiki pages mentioning it\n" + "\n".join(f"- {w['path']} ({w['count']}x): {w['line']}" for w in c["wiki_pages"]))
    L.append("\n## Caveats\n" + "\n".join(f"- {x}" for x in c["caveats"]))
    return "\n".join(L)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("tickers", nargs="+")
    ap.add_argument("--exchange", choices=["US", "UK", "EU"], default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--brief", action="store_true", help="skip the wiki search and closed trades (for daily batch use over many tickers)")
    a = ap.parse_args()
    cl = db.get_client()
    packs = [gather(cl, t, a.exchange, a.brief) for t in a.tickers]
    print(json.dumps(packs, indent=1, default=str) if a.json else "\n\n---\n\n".join(to_markdown(c) for c in packs))
    sys.stdout.flush()
    os._exit(0)
