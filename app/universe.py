"""A local list of listed companies, to find share price symbols by name.

Yahoo's name search misses many small Nordic companies and the podcast analysis often
mishears names ('Minsona' for Midsona). This keeps a reference list of listed
companies with their Yahoo symbols and matches our company names against it:

  * an exact name match is used directly (when the company is thought to be listed);
  * a close match ('Minsona' ~ 'Midsona') becomes a suggestion that you accept or
    reject on the website, under Bolag -> Föreslagna symboler.

Sources (refreshed monthly, stored in data/universe/, not part of the repository):
  * FinanceDatabase (github.com/JerBouma/FinanceDatabase, MIT) - companies worldwide,
    already with Yahoo symbols;
  * Nasdaq Trader symbol directory - every US listing, updated daily.

    python -m app.universe --refresh        # download the lists again
    python -m app.universe --match          # match all companies without a symbol
"""
import argparse
import bz2
import csv
import io
import re
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from .companies import _fold, _region, norm_name
from .config import PROJECT_ROOT
from .db import SessionLocal, init_db, Company, Ticker, SymbolSuggestion, utcnow

SOURCES = {
    "equities.bz2": "https://raw.githubusercontent.com/JerBouma/FinanceDatabase/main/compression/equities.bz2",
    "nasdaqlisted.txt": "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "otherlisted.txt": "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
}
MAX_AGE_DAYS = 30
FOLDER = Path(PROJECT_ROOT) / "data" / "universe"

# where a company's shares really trade; secondary German listings and OTC are left out
NORDIC = ["STO", "OSL", "CPH", "HEL"]
US = ["NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS"]
OTHER = ["GER", "LSE", "PAR", "AMS", "TOR", "VAN", "SWX", "MIL", "MCE", "EBS", "VIE", "KSC", "KOE",
         "JPX", "HKG", "ASX", "TLV", "ATH", "JKT", "IOB", "SAO", "BRU", "LIS", "ISE", "WSE", "ICE"]
TIER = {ex: 0 for ex in NORDIC} | {ex: 1 for ex in US} | {ex: 2 for ex in OTHER}

LEGAL = {"inc", "ltd", "corp", "corporation", "plc", "ab", "publ", "asa", "as", "sa", "se", "nv", "ag",
         "oyj", "co", "the", "holding", "holdings", "group", "limited", "company", "a/s", "spa", "bv",
         "common", "stock", "shares", "ordinary", "class", "sdb", "and", "pbc", "llc", "lp"}

AUTO_MIN = 100      # only an exact (folded) name match is used without asking
# close matches from this score are suggested; a Nordic podcast mostly means Nordic shares
SUGGEST_MIN_BY_TIER = {0: 72, 1: 85, 2: 88}
UNLISTED_MIN = 95   # for companies the analysis called unlisted
HEADERS = {"User-Agent": "Mozilla/5.0"}


def same_start(a, b):
    """Same first letter; c, k and q sound alike ('Kompass' ~ 'Compass')."""
    a, b = (("k" if x[:1] in "ckq" else x[:1]) for x in (a, b))
    return a == b


def core(name):
    """'SÖDer Sportfiske Ab' -> 'soder sportfiske', 'Embellence Group AB (publ)' -> 'embellence'."""
    text = _fold(re.sub(r"\(.*?\)", " ", name or "")).replace("&", " & ")
    words = [w for w in re.split(r"[^a-z0-9&]+", text) if w and w not in LEGAL]
    return " ".join(words)


# ------------------------------------------------------------------ the reference list

def _download():
    FOLDER.mkdir(parents=True, exist_ok=True)
    for name, url in SOURCES.items():
        r = httpx.get(url, headers=HEADERS, timeout=180, follow_redirects=True)
        r.raise_for_status()
        (FOLDER / name).write_bytes(r.content)


def _finance_database():
    with io.TextIOWrapper(bz2.open(FOLDER / "equities.bz2"), encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["exchange"] in TIER and r["name"] and r["symbol"]:
                yield dict(symbol=r["symbol"], name=r["name"].strip(), exchange=r["exchange"],
                           market=r["market"], country=r["country"], delisted=r["delisted"] == "True",
                           source="financedatabase")


_US_NOISE = re.compile(r"\s+-\s+.*$|\s+(class [a-z] )?(common stock|ordinary shares?|american depositary shares?.*)$", re.I)


def _nasdaq_trader():
    def rows(fname):
        text = (FOLDER / fname).read_text(encoding="utf-8", errors="replace")
        lines = [l for l in text.splitlines() if l and not l.startswith("File Creation Time")]
        return csv.DictReader(lines, delimiter="|")
    for r in rows("nasdaqlisted.txt"):
        if r.get("ETF") == "N" and r.get("Test Issue") == "N" and re.fullmatch(r"[A-Z]+", r["Symbol"] or ""):
            yield dict(symbol=r["Symbol"], name=_US_NOISE.sub("", r["Security Name"]).strip(), exchange="NMS",
                       market="NASDAQ", country="", delisted=False, source="nasdaqtrader")
    exch = {"N": "NYQ", "A": "ASE", "P": "PCX", "Z": "BTS"}
    for r in rows("otherlisted.txt"):
        sym = (r.get("CQS Symbol") or "").replace(".", "-")
        if r.get("ETF") == "N" and r.get("Test Issue") == "N" and re.fullmatch(r"[A-Z]+(-[A-Z])?", sym):
            yield dict(symbol=sym, name=_US_NOISE.sub("", r["Security Name"]).strip(),
                       exchange=exch.get(r["Exchange"], "NYQ"), market="NYSE", country="", delisted=False,
                       source="nasdaqtrader")


def refresh(force=False, verbose=True):
    """Download the lists if they are older than MAX_AGE_DAYS and load them into `tickers`."""
    init_db()
    marker = FOLDER / "equities.bz2"
    fresh = marker.exists() and datetime.now() - datetime.fromtimestamp(marker.stat().st_mtime) < timedelta(days=MAX_AGE_DAYS)
    db = SessionLocal()
    try:
        if fresh and not force and db.query(Ticker).first():
            return False
        if not fresh or force:
            _download()
        seen = {}
        for row in _finance_database():
            seen[row["symbol"]] = row
        for row in _nasdaq_trader():          # newer US listings that FinanceDatabase lacks
            if row["symbol"] not in seen:
                seen[row["symbol"]] = row
        db.query(Ticker).delete()
        db.bulk_insert_mappings(Ticker, [dict(r, norm=core(r["name"])) for r in seen.values()])
        db.commit()
        if verbose:
            print(f"[universe] {len(seen)} listed companies loaded")
        return True
    finally:
        db.close()


# ------------------------------------------------------------------ matching

class Index:
    """The reference list in memory, for many lookups in a row."""

    def __init__(self, db):
        self.rows = [r for r in db.query(Ticker).filter(Ticker.delisted.is_(False)).all() if r.norm]
        self.by_norm = {}
        for r in self.rows:
            self.by_norm.setdefault(r.norm, []).append(r)
        self.norms = list(self.by_norm)
        self.squashed = [n.replace(" ", "") for n in self.norms]
        self.by_start = {}                      # first word -> names, for 'noba' ~ 'noba bank'
        for n in self.norms:
            self.by_start.setdefault(n.split()[0], []).append(n)

    def __bool__(self):
        return bool(self.rows)

    @staticmethod
    def _best(rows):
        return sorted(rows, key=lambda r: (TIER.get(r.exchange, 9), "-" in r.symbol and not r.symbol.endswith("-B.ST")))

    def exact(self, names):
        for n in names:
            hit = self.by_norm.get(core(n))
            if hit:
                return self._best(hit)[0]
        return None

    def close(self, names, limit=3, nordic_only=False):
        """[(Ticker, score)] for names that are close but not equal ('minsona' ~ 'midsona',
        'bim object' ~ 'bimobject', 'noba' ~ 'noba bank'). Outside the Nordics the first
        letter must match too: 'gomero' is not 'omeros'."""
        from rapidfuzz import fuzz, process
        found = {}
        for n in names:
            q = core(n)
            q_sq = q.replace(" ", "")
            if len(q_sq) < 4:
                continue
            qwords = q.split()
            pool = {self.norms[i] for _, _, i in process.extract(q_sq, self.squashed, scorer=fuzz.ratio, limit=15)}
            pool |= {m for m in self.by_start.get(qwords[0], []) if m.split()[:len(qwords)] == qwords}
            for norm in pool:
                n_sq = norm.replace(" ", "")
                score = fuzz.ratio(q_sq, n_sq)
                if norm.split()[:len(qwords)] == qwords and norm != q:
                    score = max(score, 90.0)            # our whole name starts theirs
                # the names must start alike: 'head engineering' is not 'aida engineering'
                first_ok = (fuzz.ratio(qwords[0], norm.split()[0]) >= 70
                            or n_sq.startswith(q_sq[:4]) or q_sq.startswith(n_sq[:4]))
                t = self._best(self.by_norm[norm])[0]
                tier = TIER.get(t.exchange, 9)
                if tier > 0 and (nordic_only or not same_start(q_sq, n_sq)):
                    continue
                need = SUGGEST_MIN_BY_TIER.get(tier, 101)
                if first_ok and score >= need:
                    found[t.symbol] = max(found.get(t.symbol, (0, t))[0], score), t
        out = sorted(((t, sc) for sc, t in found.values()), key=lambda x: (-x[1], TIER.get(x[0].exchange, 9)))
        return out[:limit]


def _names(company):
    import json
    from .prices import _name_variants
    return _name_variants(company, json.loads(company.aliases_json or "[]"))


def auto_symbol(index, company):
    """A symbol we can use without asking: our exact name on a main market, with prices."""
    from .prices import fetch_chart
    if not index or company.listed is False:
        return None
    t = index.exact(_names(company))
    if not t:
        return None
    _, rows = fetch_chart(t.symbol)
    return t.symbol if rows else None


def suggest(db, index, company):
    """Store close matches as suggestions; returns how many new ones."""
    from .prices import fetch_chart
    if not index:
        return 0
    names = _names(company)
    # a podcast that named a Nordic exchange does not mean a look-alike in New York
    hits = index.close(names, nordic_only=_region(company.exchange) == "nordic")
    t = index.exact(names)
    if t and t.symbol not in {h.symbol for h, _ in hits}:
        hits.insert(0, (t, 100.0))           # exact, but the company was thought to be unlisted
    if company.listed is False:
        # most of these really are private (Voi, Polarium): only a near-exact name is worth asking about
        hits = [(h, sc) for h, sc in hits if sc >= UNLISTED_MIN]
    known = {s.symbol for s in db.query(SymbolSuggestion).filter_by(company_id=company.id)}
    new = 0
    for t, score in hits:
        if t.symbol in known:
            continue
        _, rows = fetch_chart(t.symbol)
        if not rows:
            continue
        db.add(SymbolSuggestion(company_id=company.id, symbol=t.symbol, name=t.name, exchange=t.exchange,
                                score=round(score, 1)))
        new += 1
    return new


def match_missing(verbose=True):
    """Suggestions for every mentioned company that has no symbol yet."""
    from .db import EpisodeCompanyMention
    init_db()
    db = SessionLocal()
    try:
        index = Index(db)
        if not index:
            print("[universe] the list is empty - run with --refresh first")
            return 0
        ids = {i for (i,) in db.query(EpisodeCompanyMention.company_id).distinct()}
        todo = [c for c in db.query(Company).filter(Company.id.in_(ids)).all()
                if c.yahoo_symbol in (None, "-")]
        total = 0
        for c in todo:
            n = suggest(db, index, c)
            total += n
            if n and verbose:
                print(f"[universe] {c.name}: {n} suggestion(s)")
        db.commit()
        if verbose:
            print(f"[universe] {total} new suggestion(s) for {len(todo)} companies without a symbol")
        return total
    finally:
        db.close()


# ------------------------------------------------------------------ accept / reject

def display_name(name):
    """'Embellence Group AB (publ)' -> 'Embellence Group', 'Verisure PLC' -> 'Verisure'."""
    name = re.sub(r"\s*\(publ\)", "", name or "", flags=re.I).strip()
    while True:
        short = re.sub(r"[\s,]+(AB|ASA|A/S|Oyj|plc|Inc\.?|Ltd\.?|Co\.?|SE|N\.V\.|AG|S\.A\.)$", "", name, flags=re.I).strip()
        if short == name or not short:
            return name
        name = short


def remember_name(db, symbol, full_name):
    """Keep the full name as an alias ('Corem' also answers to 'Corem Property Group')."""
    import json
    db.flush()
    c = db.query(Company).filter(Company.yahoo_symbol == symbol).first()
    if not c or not full_name or db.query(Company).filter(Company.name == full_name).first():
        return
    aliases = json.loads(c.aliases_json or "[]")
    if norm_name(full_name) not in {norm_name(n) for n in [c.name, *aliases]}:
        c.aliases_json = json.dumps([*aliases, full_name], ensure_ascii=False)


def clean_suggestions(db):
    """Remove pending suggestions that no longer apply: the company is gone or has a symbol,
    or today's rules would not suggest them. Returns the removed rows."""
    index, gone = Index(db), []
    if not index:
        return gone
    for s in db.query(SymbolSuggestion).filter_by(status="pending").all():
        c = db.get(Company, s.company_id)
        if c and c.yahoo_symbol in (None, "-"):
            names = _names(c)
            t = index.exact(names)
            ok = {h.symbol for h, _ in index.close(names, 15, _region(c.exchange) == "nordic")}
            if s.symbol in ok or (t and t.symbol == s.symbol):
                continue
        gone.append((s.company_id, c.name if c else None, s.symbol, s.name))
        db.delete(s)
    return gone


def _suggestion(db, suggestion_id):
    s = db.get(SymbolSuggestion, suggestion_id)
    if not s or not db.get(Company, s.company_id):
        raise ValueError("Förslaget finns inte längre. Ladda om sidan.")
    return s


def accept(db, suggestion_id, rename=False):
    """Returns (message, the symbol the company ended up with)."""
    from .prices import apply_symbol
    s = _suggestion(db, suggestion_id)
    company = db.get(Company, s.company_id)
    company_id, symbol, full_name = company.id, s.symbol, display_name(s.name)
    # a company that already has the symbol keeps its own name
    taken = db.query(Company).filter(Company.yahoo_symbol == symbol, Company.id != company_id).first()
    msg, kept = apply_symbol(db, company, symbol, full_name if rename and not taken else None)
    if kept.id != company_id:               # merged: its suggestions are gone with it
        remember_name(db, kept.yahoo_symbol, full_name)
        return msg, kept.yahoo_symbol
    if not rename:
        remember_name(db, symbol, full_name)
    s.status = "accepted"
    for other in db.query(SymbolSuggestion).filter_by(company_id=company_id, status="pending"):
        if other.id != s.id:            # this session does not autoflush: `s` still reads as pending
            other.status = "rejected"
    return msg, symbol


def reject(db, suggestion_id):
    _suggestion(db, suggestion_id).status = "rejected"


def mark_unlisted(db, company_id):
    c = db.get(Company, company_id)
    if not c:
        raise ValueError("Bolaget finns inte längre. Ladda om sidan.")
    c.listed = False
    c.yahoo_symbol = "-"
    c.price_checked_at = utcnow()
    for s in db.query(SymbolSuggestion).filter_by(company_id=company_id, status="pending"):
        s.status = "rejected"


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Reference list of listed companies, for share price symbols")
    ap.add_argument("--refresh", action="store_true", help="download the lists again")
    ap.add_argument("--match", action="store_true", help="suggest symbols for companies without one")
    a = ap.parse_args()
    if a.refresh or not a.match:
        refresh(force=a.refresh)
    if a.match:
        match_missing()
