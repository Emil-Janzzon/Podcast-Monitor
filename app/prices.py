"""Share prices for the track record (Yahoo Finance, free, no key).

  python -m app.prices            find symbols for new companies + update prices
  python -m app.prices --recheck  look up symbols again for companies where none was found

Each company gets a Yahoo symbol (FLAT B on Nasdaq Stockholm -> FLAT-B.ST). A
symbol is only accepted if Yahoo's company name matches ours, so a wrong guess
can't produce a fake track record. Fix one by hand with
  python -m app.prices --set COMPANY_ID SYMBOL
"""
import argparse
import time
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import func

from .companies import base_ticker, norm_name, _fold
from .db import SessionLocal, init_db, Company, EpisodeCompanyMention, Episode, Price

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
HEADERS = {"User-Agent": "Mozilla/5.0"}
BENCHMARKS = {"nordic": "^OMX", "other": "^GSPC"}   # OMXS30 and S&P 500
NORDIC_SUFFIXES = (".ST", ".OL", ".CO", ".HE")
NONE = "-"   # stored when no symbol could be found
RECHECK_DAYS = 14

EXCHANGE_SUFFIX = [
    (("stockholm", "first north", "spotlight", "ngm", "sverige", "sweden"), ".ST"),
    (("oslo", "norge", "norway", "euronext growth oslo"), ".OL"),
    (("copenhagen", "köpenhamn", "danmark", "denmark"), ".CO"),
    (("helsinki", "helsingfors", "finland"), ".HE"),
    (("toronto", "tsx"), ".TO"),
    (("london", "lse", "aim"), ".L"),
    (("xetra", "frankfurt", "germany", "tyskland"), ".DE"),
    (("paris",), ".PA"),
    (("amsterdam",), ".AS"),
    (("nyse", "nasdaq", "amex", "otc", "usa", "us"), ""),
]
CRYPTO = {"BTC", "ETH", "SOL", "XRP", "ADA", "DOGE"}


def benchmark_for(symbol):
    return BENCHMARKS["nordic"] if symbol and symbol.endswith(NORDIC_SUFFIXES) else BENCHMARKS["other"]


def _suffix_for(exchange):
    if not exchange:
        return None
    e = exchange.lower()
    if "nasdaq" in e and any(n in e for n in ("stockholm", "first north", "copenhagen", "helsinki")):
        return ".ST" if "copenhagen" not in e and "helsinki" not in e else (".CO" if "copenhagen" in e else ".HE")
    for words, suffix in EXCHANGE_SUFFIX:
        if any(w in e for w in words):
            return suffix
    return None


def candidates(ticker, exchange):
    """Possible Yahoo symbols, most likely first."""
    if not ticker:
        return []
    t = ticker.upper().strip().lstrip("$")
    if t in CRYPTO or (exchange and "krypto" in exchange.lower()) or (exchange and "crypto" in exchange.lower()):
        return [f"{t}-USD"]
    if "." in t and len(t.rsplit(".", 1)[1]) <= 2:     # already has a market suffix, e.g. ASC.LN, MTY.TO
        sym, suf = t.rsplit(".", 1)
        return [f"{sym}.{ {'LN': 'L'}.get(suf, suf) }"]
    dashed = "-".join(t.replace(".", " ").split())
    base = base_ticker(t).replace(" ", "-")
    suffix = _suffix_for(exchange)
    out = []
    if suffix in (None, ".ST", ".OL", ".CO", ".HE"):
        s = suffix or ".ST"
        out += [f"{dashed}{s}", f"{base}{s}", f"{base}-B{s}", f"{base}-A{s}"]
        if suffix is None:
            out += [dashed, base]
    else:
        out += [f"{dashed}{suffix}", f"{base}{suffix}"]
    seen, uniq = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def fetch_chart(symbol, start=None):
    """(meta, [(YYYY-MM-DD, close), ...]) or (None, []) if Yahoo has nothing."""
    params = {"interval": "1d"}
    if start:
        params["period1"] = int(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).timestamp())
        params["period2"] = int(time.time()) + 86400
    else:
        params["range"] = "5d"
    try:
        r = httpx.get(CHART_URL.format(symbol), params=params, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None, []
        res = (r.json().get("chart") or {}).get("result") or []
    except (httpx.HTTPError, ValueError):
        return None, []
    if not res:
        return None, []
    res = res[0]
    stamps = res.get("timestamp") or []
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    rows = [(datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat(), float(c))
            for ts, c in zip(stamps, closes) if c is not None]
    return res.get("meta") or {}, rows


def name_matches(company, meta, aliases=()):
    yahoo = _fold(" ".join(filter(None, [meta.get("longName"), meta.get("shortName")])))
    if not yahoo:
        return False
    for n in [company.name, *aliases]:
        words = norm_name(n).split()
        if words and (words[0] in yahoo.replace("-", " ") or words[0] in yahoo.replace(" ", "")):
            return True
    return False


def resolve_symbol(company):
    import json
    aliases = json.loads(company.aliases_json or "[]")
    for sym in candidates(company.ticker, company.exchange):
        meta, rows = fetch_chart(sym)
        if not rows:
            continue
        if sym.endswith("-USD") or name_matches(company, meta, aliases):
            return sym
        time.sleep(0.2)
    return None


def _store(db, symbol, rows):
    have = {d for (d,) in db.query(Price.day).filter(Price.symbol == symbol)}
    for day, close in rows:
        if day in have:
            db.query(Price).filter_by(symbol=symbol, day=day).update({Price.close: close})
        else:
            db.add(Price(symbol=symbol, day=day, close=close))


def update_prices(recheck=False, verbose=True):
    init_db()
    db = SessionLocal()
    try:
        # first mention date per company (prices are needed from just before it)
        firsts = dict(db.query(EpisodeCompanyMention.company_id, func.min(Episode.published_at))
                      .join(Episode, Episode.id == EpisodeCompanyMention.episode_id)
                      .group_by(EpisodeCompanyMention.company_id).all())
        now = datetime.utcnow()
        found = 0
        for c in db.query(Company).filter(Company.id.in_(list(firsts))).all():
            if not c.ticker or (c.listed is False and c.ticker.upper().lstrip("$") not in CRYPTO):
                continue
            stale = not c.price_checked_at or (now - c.price_checked_at).days >= RECHECK_DAYS
            if c.yahoo_symbol is None or (c.yahoo_symbol == NONE and (recheck or stale)):
                sym = resolve_symbol(c)
                c.yahoo_symbol = sym or NONE
                c.price_checked_at = now
                db.commit()
                if verbose:
                    print(f"[prices] {c.name} ({c.ticker}) -> {sym or 'no price found'}")
                found += bool(sym)

        # which symbols need prices, and from when
        need = {}
        for c in db.query(Company).filter(Company.yahoo_symbol.isnot(None), Company.yahoo_symbol != NONE):
            if c.id in firsts and firsts[c.id]:
                start = firsts[c.id].date() - timedelta(days=7)
                need[c.yahoo_symbol] = min(need.get(c.yahoo_symbol, start), start)
        if need:
            earliest = min(need.values())
            for sym in {benchmark_for(s) for s in need}:
                need[sym] = min(need.get(sym, earliest), earliest)

        for sym, start in sorted(need.items()):
            last = db.query(func.max(Price.day)).filter(Price.symbol == sym).scalar()
            first = db.query(func.min(Price.day)).filter(Price.symbol == sym).scalar()
            if last and first and first <= start.isoformat():
                start = date.fromisoformat(last) - timedelta(days=5)   # just top up
            _, rows = fetch_chart(sym, start)
            _store(db, sym, rows)
            db.commit()
            time.sleep(0.2)
        if verbose:
            print(f"[prices] {found} new symbol(s), prices updated for {len(need)} symbol(s)")
    finally:
        db.close()


def set_symbol(company_id, symbol):
    init_db()
    db = SessionLocal()
    try:
        c = db.get(Company, company_id)
        if not c:
            raise SystemExit("no such company")
        c.yahoo_symbol = symbol
        c.price_checked_at = datetime.utcnow()
        db.commit()
        print(f"{c.name} -> {symbol}")
    finally:
        db.close()
    update_prices()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Update share prices for the track record")
    ap.add_argument("--recheck", action="store_true", help="retry companies where no symbol was found")
    ap.add_argument("--set", nargs=2, metavar=("COMPANY_ID", "SYMBOL"), help="set a Yahoo symbol by hand")
    a = ap.parse_args()
    if a.set:
        set_symbol(int(a.set[0]), a.set[1])
    else:
        update_prices(recheck=a.recheck)
