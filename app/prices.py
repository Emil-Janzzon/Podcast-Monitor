"""Share prices for the track record (Yahoo Finance, free, no key).

  python -m app.prices            find symbols for new companies + update prices
  python -m app.prices --recheck  look up symbols again for companies where none was found
  python -m app.prices --refetch  fetch every price and dividend again from the first mention

Each company gets a Yahoo symbol (FLAT B on Nasdaq Stockholm -> FLAT-B.ST). A
symbol is only accepted if Yahoo's company name matches ours, so a wrong guess
can't produce a fake track record. Fix one by hand with
  python -m app.prices --set COMPANY_ID SYMBOL
Shares Yahoo lacks (.NGM) are read from data/manual_prices.csv instead (see README).
"""
import argparse
import csv
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import func

from .companies import base_ticker, norm_name, _fold
from .db import SessionLocal, init_db, Company, EpisodeCompanyMention, Episode, Price, CorporateAction, SymbolCurrency, SymbolSuggestion, utcnow
from .indices import INDICES, NORDIC_SUFFIXES, fx_symbol

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
HEADERS = {"User-Agent": "Mozilla/5.0"}
MANUAL_PRICES = Path(__file__).resolve().parent.parent / "data" / "manual_prices.csv"      # not in git
# Payouts Yahoo does not report. Volati handed out one Salix share per share, worth
# 62.00 at Salix's first close; Yahoo lowers the price from 8 June (ex-date 10 June).
MANUAL_ACTIONS = [("VOLO.ST", "2026-06-08", "spinoff", 62.00)]
# Broken series at Yahoo: Nordic Paper (one day only), 2020 Bulkers (another company's prices)
UNRELIABLE = {"NPH.F", "2020.OL"}
# First day to trust: SubGen stands still at 12.30 for months and is at 0.10 the day after
RELIABLE_FROM = {"SUBGEN.ST": "2026-04-14"}
# Last day of trading, where Yahoo repeats the last close afterwards: Norse Atlantic went
# bankrupt on 30 Nov 2026 and was suspended the next day
RELIABLE_UNTIL = {"NORSE.OL": "2026-11-30"}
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


_BOND = re.compile(r"\d+(?:[.,]\d+)?\s?%|\bnotes? due\b|\bdue \d{4}\b|\bFRN\b|\bPERP\b|\b\d{2}/PERP\b|"
                   r"\bbonds?\b|\bdebentures?\b|\bpreferred\b|\bpref\b|\bwarrants?\b|\brights?\b|\bBTA\b|\bTO\d",
                   re.IGNORECASE)


def is_bond(yahoo_name):
    """Yahoo labels some bonds/prefs/warrants as EQUITY; their names give them away."""
    return bool(yahoo_name and _BOND.search(yahoo_name))


def manual_prices():
    """{symbol: [(YYYY-MM-DD, close), ...]} from data/manual_prices.csv, empty if there is no such file."""
    out = {}
    if MANUAL_PRICES.exists():
        with open(MANUAL_PRICES, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                out.setdefault(r["symbol"], []).append((r["day"], float(r["close"])))
    return {s: sorted(rows) for s, rows in out.items()}


def fetch_chart(symbol, start=None):
    """(meta, [(YYYY-MM-DD, close), ...]) or (None, []) if there is nothing."""
    return fetch_history(symbol, start)[:2]


def fetch_history(symbol, start=None):
    """Like fetch_chart, plus {"dividend": [(day, amount)], "split": [(day, new per old)]}."""
    none = None, [], {"dividend": [], "split": []}
    if symbol in UNRELIABLE:
        return none
    if symbol.endswith(".NGM"):
        rows = manual_prices().get(symbol)
        return ({"longName": symbol, "currency": "SEK"}, rows, none[2]) if rows else none
    params = {"interval": "1d", "events": "div,splits"}
    if start:
        params["period1"] = int(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).timestamp())
        params["period2"] = int(time.time()) + 86400
    else:
        params["range"] = "5d"
    try:
        r = httpx.get(CHART_URL.format(symbol), params=params, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return none
        res = (r.json().get("chart") or {}).get("result") or []
    except (httpx.HTTPError, ValueError):
        return none
    if not res:
        return none
    res = res[0]
    stamps = res.get("timestamp") or []
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    def day(ts):
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()

    if symbol.endswith("=X"):       # a currency day starts at midnight in London, 23 UTC in summer
        stamps = [ts + 3600 for ts in stamps]
    rows = [(day(ts), float(c)) for ts, c in zip(stamps, closes)
            if c is not None and RELIABLE_FROM.get(symbol, "") <= day(ts) <= RELIABLE_UNTIL.get(symbol, "9999")]
    rows = sorted(dict(rows).items())
    events = res.get("events") or {}
    return res.get("meta") or {}, rows, {
        "dividend": sorted((day(e["date"]), float(e["amount"])) for e in (events.get("dividends") or {}).values()
                           if e.get("amount")),
        "split": sorted((day(e["date"]), e["numerator"] / e["denominator"])
                        for e in (events.get("splits") or {}).values() if e.get("numerator") and e.get("denominator"))}


def name_matches(company, meta, aliases=()):
    yahoo = _fold(" ".join(filter(None, [meta.get("longName"), meta.get("shortName")])))
    if not yahoo:
        return False
    for n in [company.name, *aliases]:
        words = norm_name(n).split()
        if words and (words[0] in yahoo.replace("-", " ") or words[0] in yahoo.replace(" ", "")):
            return True
    return False


SEARCH_URL = "https://query1.finance.yahoo.com/v1/finance/search"
# Yahoo exchange codes for main listings, by market. Secondary listings (Frankfurt,
# Munich, OTC "PNK", Brazilian BDRs ...) are never picked.
HOME_EXCHANGES = {
    ".ST": {"STO", "OSTO"}, ".OL": {"OSL"}, ".CO": {"CPH"}, ".HE": {"HEL"}, ".DE": {"GER"},
    ".L": {"LSE"}, ".TO": {"TOR", "VAN"}, ".PA": {"PAR"}, ".AS": {"AMS"},
    "": {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS"},
}
MAIN_EXCHANGES = ["STO", "OSL", "CPH", "HEL", "NMS", "NYQ", "NGM", "NCM", "ASE", "GER", "LSE",
                  "PAR", "AMS", "TOR", "VAN", "KSC", "JPX", "HKG", "SWX", "MIL", "MCE", "CCC",
                  "OSTO", "KOE", "TLV", "ATH", "JKT", "IOB"]   # OSTO: some Stockholm small caps


def _name_variants(company, aliases):
    """'Fjällräven (Fenix Outdoor)' -> also 'Fenix Outdoor'."""
    import re
    out = []
    # aliases can hold tickers from merged share classes ('KLAR'); those are not names
    for n in [company.name, *(a for a in aliases if not re.fullmatch(r"[A-Z0-9 .\-$]{1,10}", a))]:
        out.append(n)
        out += [m.strip() for m in __import__("re").findall(r"\(([^)]+)\)", n)]
    return [n for n in dict.fromkeys(out) if n]


GENERIC_WORDS = {"nordic", "nordiska", "svenska", "swedish", "sweden", "scandinavian", "international",
                 "global", "first", "new", "north", "green", "energy", "capital", "invest", "investment",
                 "investments", "american", "general", "united", "national", "bank", "real", "estate",
                 "solar", "health", "pharma", "tech", "technology", "gaming", "media", "group", "industries",
                 "industri", "fastigheter", "properties", "property", "systems", "solutions"}
LEGAL_WORDS = {"inc", "ltd", "corp", "corporation", "plc", "ab", "publ", "asa", "as", "sa", "se", "nv",
               "ag", "oyj", "co", "the", "holding", "holdings", "group", "limited", "company", "pbc", "llc", "lp"}


def strict_name_match(names, yahoo_name, home=True):
    """Does one of our names really name Yahoo's company?

    Whole words only ('attraction' is not 'Attractions'); compounds ('Flatex DEGIRO' =
    'flatexDEGIRO'); abbreviations by initials ('AMD' = Advanced Micro Devices,
    'TSMC' = Taiwan Semiconductor Manufacturing Company).
    """
    import re
    ywords = [w for w in re.split(r"[^\w&]+", _fold(yahoo_name or "")) if w]
    if not ywords:
        return False
    yset = set(ywords)
    core = [w for w in ywords if w not in LEGAL_WORDS]
    squashed = "".join(core)
    initials = {"".join(w[0] for w in core),
                "".join(w[0] for w in ywords if w not in LEGAL_WORDS - {"company"})}
    for n in names:
        words = [w for w in norm_name(re.sub(r"\([^)]*\)", "", n)).split() if len(w) > 1 or w.isdigit()]
        if not words:
            continue
        joined = "".join(words)
        if not home:
            # another market than the podcast named: the whole name must be there
            # ('Klarna' = Klarna Group plc on NYSE, but 'Clean Air' != Clean Energy Fuels)
            if all(w in yset for w in words) or (len(joined) >= 6 and squashed.startswith(joined)):
                return True
            continue
        if all(w in yset for w in words[:2]):
            return True
        # 'Hacksaw Gaming' = 'Hacksaw AB': one distinctive word is enough ('Nordic' is not);
        # on the named market also as the start of Yahoo's first word ('Orex' = Orexo)
        first = words[0]
        if len(first) >= 4 and first not in GENERIC_WORDS and (first in yset or (core and core[0].startswith(first))):
            return True
        if (len(words) > 1 and len(joined) >= 6 or "&" in joined) and squashed.startswith(joined):
            return True
        if len(words) == 1 and 2 <= len(joined) <= 5 and joined in initials:
            return True
    return False


def search_symbol(company, aliases, exact=False):
    """Look the company up by name (and ticker) in Yahoo's search."""
    names = _name_variants(company, aliases)
    want_ticker = base_ticker(company.ticker) if company.ticker else None
    suffix = _suffix_for(company.exchange)
    home = HOME_EXCHANGES.get(suffix, set()) if suffix is not None else set()
    found = []
    for q in names[:3] + ([company.ticker] if company.ticker else []):
        try:
            r = httpx.get(SEARCH_URL, params={"q": q, "quotesCount": 10, "newsCount": 0},
                          headers=HEADERS, timeout=20)
            quotes = r.json().get("quotes") or []
        except (httpx.HTTPError, ValueError):
            continue
        is_crypto = bool(company.ticker) and company.ticker.upper().lstrip("$") in CRYPTO
        for x in quotes:
            sym, exch = x.get("symbol"), x.get("exchange")
            if x.get("quoteType") != ("CRYPTOCURRENCY" if is_crypto else "EQUITY") or exch not in MAIN_EXCHANGES:
                continue
            yname = x.get("longname") or x.get("shortname") or ""
            if is_bond(yname) or is_bond(x.get("shortname")):
                continue
            same_ticker = want_ticker and base_ticker(sym.split(".")[0].replace("-", " ")) == want_ticker
            # the name must match; an equal ticker only ranks higher (the podcast's
            # ticker can be wrong: KLAR on Stockholm is Klaria Pharma, not Klarna)
            if (exact_name_match(names, yname) if exact else strict_name_match(names, yname, home=exch in home)):
                rank = (0 if same_ticker else 1, 0 if exch in home else 1, MAIN_EXCHANGES.index(exch))
                found.append((rank, sym))
        time.sleep(0.2)
    for _, sym in sorted(found):
        _, rows = fetch_chart(sym)
        if rows:
            return sym
    return None


def name_guesses(company, aliases=()):
    """Nordic symbols built from the name: Yahoo's search misses many small Swedish
    companies whose symbol is simply the name ('Söder Sportfiske' -> SODER.ST,
    'Alligo' -> ALLIGO-B.ST, 'I-Tech' -> ITECH.ST)."""
    suffix = _suffix_for(company.exchange)
    if suffix not in (None, ".ST", ".OL", ".CO", ".HE"):
        return []
    sufs = [suffix] if suffix else [".ST", ".OL", ".CO", ".HE"]
    roots = []
    for n in _name_variants(company, list(aliases))[:2]:
        words = [w for w in re.split(r"[^a-z0-9]+", _fold(re.sub(r"\(.*?\)", "", n))) if w]
        words = [w for w in words if w not in LEGAL_WORDS] or words
        if not words:
            continue
        joined = "".join(words)
        first = words[0] if len(words[0]) >= 3 else joined
        roots += [first, joined[:6], first[:4], joined[:4]]
        if "-" in n:
            roots.append("".join(re.split(r"[^a-z0-9]+", _fold(n.split("(")[0]))))
    out = []
    for r in dict.fromkeys(x.upper() for x in roots if len(x) >= 2):
        for suf in sufs[:1]:
            out += [f"{r}{suf}", f"{r}-B{suf}"]
        out += [f"{r}{suf}" for suf in sufs[1:]]
    return list(dict.fromkeys(out))[:14]


def _try(symbols, names, home=True, exact=False):
    for sym in symbols:
        meta, rows = fetch_chart(sym)
        time.sleep(0.15)
        if not rows:
            continue
        yname = "  ".join(filter(None, [meta.get("longName"), meta.get("shortName")]))
        if is_bond(yname):
            continue
        if exact:
            if exact_name_match(names, yname):
                return sym
        elif sym.endswith("-USD") or strict_name_match(names, yname, home=home):
            return sym
    return None


def exact_name_match(names, yahoo_name):
    """Stricter test for companies the analysis thought were unlisted: Yahoo's name must
    start with ours and add only generic words ('Noba' = 'NOBA Bank Group AB', but
    'Connect' is not 'Connect Biopharma' and 'Offshore' is not 'BW Offshore')."""
    def core(n):
        return [w for w in re.split(r"[^a-z0-9&]+", _fold(re.sub(r"\(.*?\)", "", n or ""))) if w and w not in LEGAL_WORDS]
    theirs = core(yahoo_name.split("  ")[0]) if yahoo_name else []
    for n in names:
        ours = core(n)
        if ours and theirs[:len(ours)] == ours and all(w in GENERIC_WORDS for w in theirs[len(ours):]):
            return True
    return False


def _nordic_or_us(symbol):
    return "." not in symbol or symbol.endswith(NORDIC_SUFFIXES)


def resolve_symbol(company):
    import json
    aliases = json.loads(company.aliases_json or "[]")
    names = _name_variants(company, aliases)
    if company.listed is False:
        # thought to be unlisted: only an unmistakable name match on a Nordic or US
        # market counts ('Igloo', bought by Dometic, is not IGLOO Corporation in Korea)
        sym = (_try(candidates(company.ticker, company.exchange), names, exact=True)
               or search_symbol(company, aliases, exact=True)
               or _try(name_guesses(company, aliases), names, exact=True))
        return sym if sym and _nordic_or_us(sym) else None
    sym = _try(candidates(company.ticker, company.exchange), names)
    if sym:
        return sym
    # wrong or missing ticker from the podcast analysis: search by company name
    sym = search_symbol(company, aliases)
    if sym:
        return sym
    # Yahoo's search misses many small Nordic companies: guess the symbol from the
    # name, and require every word of our name in Yahoo's (a guess must not misfire)
    return _try(name_guesses(company, aliases), names, home=False)


def fix_ticker(company, symbol):
    """Show the real ticker: 'WESPORT' (guessed in the analysis) -> 'WSG' once WSG.ST is found."""
    if not symbol or symbol == NONE or symbol.endswith("-USD") or symbol.startswith("^"):
        return
    real = symbol.rsplit(".", 1)[0] if "." in symbol else symbol
    real = real.replace("-", " ")
    if not company.ticker or base_ticker(company.ticker) != base_ticker(real):
        company.ticker = real


def _store(db, symbol, rows):
    have = {d for (d,) in db.query(Price.day).filter(Price.symbol == symbol)}
    for day, close in rows:
        if day in have:
            db.query(Price).filter_by(symbol=symbol, day=day).update({Price.close: close})
        else:
            db.add(Price(symbol=symbol, day=day, close=close))


def _believable(rows, day, amount):
    """A payout of more than 15 % must show up as a fall in the price. Yahoo gives some
    dividends ten times too large (Lärkberget: 2.00 on a 2.40 share that barely moved)."""
    before = [c for d, c in rows if d < day]
    after = [c for d, c in rows if d >= day]
    if not before or not after or amount <= 0.15 * before[-1]:
        return True
    return before[-1] - after[0] >= amount / 2


def _store_actions(db, symbol, rows, events):
    """Save dividends and splits. Rows entered by hand are never touched, and a dividend
    within a few days of one is taken to be the same payout."""
    have = {(a.day, a.kind): a for a in db.query(CorporateAction).filter_by(symbol=symbol)}
    manual = [date.fromisoformat(a.day) for a in have.values() if a.source == "manual"]
    for kind in ("dividend", "split"):
        for day, amount in events[kind]:
            if kind == "dividend":
                if any(abs((date.fromisoformat(day) - m).days) <= 5 for m in manual):
                    continue
                if not _believable(rows, day, amount):
                    print(f"[prices] {symbol}: ignoring a dividend of {amount:g} on {day}, the price did not react")
                    continue
            if (day, kind) not in have:
                db.add(CorporateAction(symbol=symbol, day=day, kind=kind, amount=amount, source="yahoo"))
            elif have[day, kind].source != "manual":
                have[day, kind].amount = amount


def _store_manual(db):
    for symbol, rows in manual_prices().items():
        _store(db, symbol, rows)
        _store_currency(db, symbol, fetch_history(symbol)[0])
    for symbol, day, kind, amount in MANUAL_ACTIONS:
        a = db.query(CorporateAction).filter_by(symbol=symbol, day=day, kind=kind).first()
        if not a:
            a = CorporateAction(symbol=symbol, day=day, kind=kind)
            db.add(a)
        a.amount, a.source = amount, "manual"
    for symbol, first in RELIABLE_FROM.items():
        db.query(Price).filter(Price.symbol == symbol, Price.day < first).delete()
    for symbol, last in RELIABLE_UNTIL.items():
        db.query(Price).filter(Price.symbol == symbol, Price.day > last).delete()
    db.commit()


def _store_currency(db, symbol, meta):
    if (meta or {}).get("currency") and not symbol.endswith("=X"):
        db.merge(SymbolCurrency(symbol=symbol, currency=meta["currency"]))


def _save_history(db, symbol, start, full_start, rows, events):
    """Store what was fetched from `start`. Yahoo recalculates all history at a split, so a
    split we have not seen means everything from `full_start` is fetched again and replaced."""
    stored = db.query(func.min(Price.day)).filter(Price.symbol == symbol).scalar()
    seen = {d for (d,) in db.query(CorporateAction.day).filter_by(symbol=symbol, kind="split")}
    if stored and any(day not in seen and day > stored for day, _ in events["split"]):
        full_start = min(full_start, date.fromisoformat(stored))
        if start > full_start:
            _, rows, events = fetch_history(symbol, full_start)
        if not rows or date.fromisoformat(rows[0][0]) > date.fromisoformat(stored) + timedelta(days=10):
            print(f"[prices] {symbol}: split, but the full history could not be fetched - trying again next time")
            return
        db.query(Price).filter(Price.symbol == symbol).delete()
        db.query(CorporateAction).filter(CorporateAction.symbol == symbol, CorporateAction.source != "manual").delete()
        db.flush()
        db.expire_all()
        print(f"[prices] {symbol}: split, all prices replaced")
    _store(db, symbol, rows)
    _store_actions(db, symbol, rows, events)


def update_prices(recheck=False, verbose=True, only=None, refetch=False):
    """Resolve symbols and top up prices. `only`: just fetch prices for these symbols.
    `refetch`: from the first mention instead of the last stored day."""
    init_db()
    db = SessionLocal()
    try:
        # first mention date per company (prices are needed from just before it)
        firsts = dict(db.query(EpisodeCompanyMention.company_id, func.min(Episode.published_at))
                      .join(Episode, Episode.id == EpisodeCompanyMention.episode_id)
                      .group_by(EpisodeCompanyMention.company_id).all())
        now = utcnow()
        found = suggested = 0
        index = None
        _store_manual(db)
        if not only:
            from . import universe
            try:
                universe.refresh(verbose=verbose)       # monthly; a network hiccup is not fatal
            except Exception as e:
                print(f"[prices] could not refresh the ticker list: {e}")
        for c in ([] if only else db.query(Company).filter(Company.id.in_(list(firsts))).all()):
            # companies the analysis called unlisted are looked up too: the model's idea of
            # what is listed is often out of date (new IPOs), and a match needs the full name
            stale = not c.price_checked_at or (now - c.price_checked_at).days >= RECHECK_DAYS
            if c.yahoo_symbol is None or (c.yahoo_symbol == NONE and (recheck or stale)):
                if index is None:
                    index = universe.Index(db)
                name = c.name
                sym = universe.auto_symbol(index, c) or resolve_symbol(c)
                if sym:
                    try:
                        msg, _ = apply_symbol(db, c, sym)       # merges if the list already has the company
                        found += 1
                    except ValueError as e:                 # unclear which company: leave it for the review page
                        c.yahoo_symbol = NONE
                        c.price_checked_at = now
                        msg = f"{name}: {e}"
                else:
                    c.yahoo_symbol = NONE
                    c.price_checked_at = now
                    suggested += universe.suggest(db, index, c)
                    msg = f"{name} -> no price found"
                db.commit()
                if verbose:
                    print(f"[prices] {msg}")
        if verbose and suggested:
            print(f"[prices] {suggested} new symbol suggestion(s) to review under Bolag -> Kurssymboler")

        # which symbols need prices, and from when
        need = {}
        for c in db.query(Company).filter(Company.yahoo_symbol.isnot(None), Company.yahoo_symbol != NONE):
            if only and c.yahoo_symbol not in only:
                continue
            if c.id in firsts and firsts[c.id]:
                start = firsts[c.id].date() - timedelta(days=7)
                need[c.yahoo_symbol] = min(need.get(c.yahoo_symbol, start), start)
        shares = len(need)
        if need:
            earliest = min(need.values())
            for index in INDICES.values():
                need[index.symbol] = min(need.get(index.symbol, earliest), earliest)

        # work out each symbol's start here, fetch from Yahoo a few at a time, store here
        # (the database stays on this thread)
        spans = dict(db.query(Price.symbol, func.min(Price.day)).group_by(Price.symbol).all())
        lasts = dict(db.query(Price.symbol, func.max(Price.day)).group_by(Price.symbol).all())

        def fetch(job):
            sym, start = job
            time.sleep(0.1)
            return sym, start, *fetch_history(sym, start)

        from concurrent.futures import ThreadPoolExecutor
        from tqdm import tqdm

        def fetch_all(need, desc):
            jobs = []
            for sym, start in sorted(need.items()):
                if sym.endswith(".NGM"):        # from manual_prices.csv, already stored
                    continue
                first, last = spans.get(sym), lasts.get(sym)
                if last and first and first <= start.isoformat() and not refetch:
                    start = date.fromisoformat(last) - timedelta(days=5)   # just top up
                jobs.append((sym, start))
            with ThreadPoolExecutor(max_workers=8) as pool:
                for sym, start, meta, rows, events in tqdm(pool.map(fetch, jobs), total=len(jobs), desc=desc,
                                                           disable=not verbose or not jobs):
                    if not rows:
                        print(f"[prices] {sym}: nothing from Yahoo")
                    _store_currency(db, sym, meta)
                    _save_history(db, sym, start, need[sym], rows, events)
                    db.commit()

        fetch_all(need, "Share prices")
        # exchange rates to SEK, for the currencies the shares and indices turned out to be in
        currencies = dict(db.query(SymbolCurrency.symbol, SymbolCurrency.currency).all())
        rates = {fx_symbol(currencies[s]) for s in need if s in currencies} - {None}
        fetch_all({s: earliest for s in rates}, "Exchange rates")
        from .bids import suggest_bids
        new_bids = suggest_bids(db, only)
        db.commit()
        if verbose:
            print(f"[prices] {found} new symbol(s), prices updated for {shares} symbol(s)")
            if new_bids:
                print(f"[prices] {len(new_bids)} suspected takeover bid(s) to review under Bolag -> Bud")
    finally:
        db.close()


def _split_symbol(symbol):
    """'CORE-A.ST' -> ('CORE', 'ST'): the same for every share class of a company."""
    root, _, suffix = symbol.rpartition(".") if "." in symbol else (symbol, "", "")
    return base_ticker(root), suffix


def _same_company(db, c, symbol, name):
    """The other company that `c` turns out to be: another share class of `symbol`, or a
    company already called `name`. None if there is none; ValueError if it is unclear."""
    import json
    share, wanted = _split_symbol(symbol), norm_name(name)
    found = []
    for other in db.query(Company).filter(Company.id != c.id).order_by(Company.id):
        has = other.yahoo_symbol if other.yahoo_symbol != NONE else None
        same_share = bool(has) and _split_symbol(has) == share
        names = [other.name, *json.loads(other.aliases_json or "[]")]
        if same_share or wanted and wanted in {norm_name(n) for n in names}:
            found.append((other, has, same_share))
    if len(found) > 1:
        raise ValueError("Flera bolag i listan passar: " + ", ".join(f"{o.name} ({has or 'utan kurs'})" for o, has, _ in found)
                         + ". Inget är ändrat. Slå ihop rätt bolag under Bolag -> Dubletter.")
    if not found:
        return None
    other, has, same_share = found[0]
    if has and not same_share:
        raise ValueError(f"{other.name} finns redan i listan med kursen {has}. Inget är ändrat. "
                         "Kontrollera symbolen, eller slå ihop bolagen under Bolag -> Dubletter.")
    return other


def apply_symbol(db, c, symbol, name=None):
    """Give company `c` a Yahoo symbol. If the list already has the company (same symbol,
    another share class, or the same name) `c` is merged into it, and a symbol it already
    has is kept. Returns (message, the company that is left); raises ValueError, with
    nothing changed, if Yahoo has no prices or it is unclear which company it is."""
    from .companies import merge
    meta, rows = fetch_chart(symbol)
    if not rows:
        raise ValueError(f"Yahoo has no prices for {symbol} - check the symbol (e.g. ABC-B.ST, ABC.OL, ABC)")
    yname = (meta or {}).get("longName") or (meta or {}).get("shortName") or "?"
    owner = db.query(Company).filter(Company.yahoo_symbol == symbol, Company.id != c.id).first()
    keep = owner or _same_company(db, c, symbol, name)
    if keep:
        old = c.name
        db.query(SymbolSuggestion).filter_by(company_id=c.id, status="pending").delete()
        merge(db, keep, c)
        if keep.yahoo_symbol in (None, NONE):
            _set_symbol(keep, symbol)
        note = ""
        if owner and name and name != owner.name:
            if db.query(Company).filter(Company.name == name, Company.id != owner.id).first():
                note = f". Namnet {name} används redan av ett annat bolag, så namnet ändrades inte"
            else:
                _rename(owner, name)
        return f"{old} slogs ihop med {keep.name} ({keep.yahoo_symbol}){note}", keep
    _set_symbol(c, symbol)
    if name:
        _rename(c, name)
    return f"#{c.id} {c.name} -> {symbol} (Yahoo: {yname})", c


def _set_symbol(c, symbol):
    c.yahoo_symbol = symbol
    c.listed = True
    c.price_checked_at = utcnow()
    fix_ticker(c, symbol)


def set_symbol(company_id, symbol, name=None):
    """Command-line version of apply_symbol, then fetch the prices for the symbol."""
    init_db()
    db = SessionLocal()
    try:
        c = db.get(Company, company_id)
        if not c:
            raise SystemExit("no such company")
        try:
            msg, kept = apply_symbol(db, c, symbol, name)
        except ValueError as e:
            raise SystemExit(str(e))
        symbol = kept.yahoo_symbol          # a merged company keeps the symbol it had
        db.commit()
        print(msg)
    finally:
        db.close()
    update_prices(verbose=False, only={symbol})


def _rename(c, name):
    """New display name; the old (misheard) one is kept as an alias so it still matches."""
    import json
    if not name or name == c.name:
        return
    aliases = json.loads(c.aliases_json or "[]")
    if c.name not in aliases:
        aliases.append(c.name)
    c.aliases_json = json.dumps(aliases, ensure_ascii=False)
    c.name = name


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Update share prices for the track record")
    ap.add_argument("--recheck", action="store_true", help="retry companies where no symbol was found")
    ap.add_argument("--refetch", action="store_true", help="fetch all prices and dividends again from the start")
    ap.add_argument("--set", nargs=2, metavar=("COMPANY_ID", "SYMBOL"), help="set a Yahoo symbol by hand")
    ap.add_argument("--name", help="with --set: also rename the company (the old name is kept as an alias)")
    a = ap.parse_args()
    if a.set:
        set_symbol(int(a.set[0]), a.set[1], a.name)
    else:
        update_prices(recheck=a.recheck, refetch=a.refetch)
