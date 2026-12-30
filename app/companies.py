"""Company matching and merging.

The same company shows up under different share classes and spellings:
"Flat Capital" FLAT / FLAT B, "Atlas Copco" ATCO A / ATCO B, "Kambi Group plc" / "Kambi".
They are treated as ONE company (one page, one track record).

  python -m app.companies duplicates          list companies that look like duplicates
  python -m app.companies dedupe              merge all of them
  python -m app.companies merge KEEP_ID DROP_ID   merge two specific companies
"""
import argparse
import json
import re
import unicodedata

from .db import SessionLocal, init_db, Company, EpisodeCompanyMention

SHARE_CLASS = {"A", "B", "C", "D", "SDB", "PREF", "PREFB", "PREFA", "SER", "SERIE"}
NAME_SUFFIXES = {"ab", "publ", "asa", "as", "a/s", "oyj", "plc", "inc", "corp", "corporation", "ltd",
                 "limited", "sa", "se", "nv", "ag", "group", "holding", "holdings", "co", "company",
                 "the", "aktiebolag", "class", "ser", "serie", "a", "b", "c", "d", "sdb", "pref", "&", "and"}
NORDIC = ("stockholm", "first north", "spotlight", "ngm", "oslo", "copenhagen", "köpenhamn", "helsinki",
          "helsingfors", "nordic", "sweden", "sverige")


def base_ticker(ticker):
    """'FLAT B' -> 'FLAT', 'SAAB-B' -> 'SAAB', 'TIGO SDB' -> 'TIGO', '$NVDA' -> 'NVDA'."""
    if not ticker:
        return None
    t = ticker.upper().strip().lstrip("$")
    t = re.sub(r"\.(ST|OL|CO|HE)$", "", t)
    parts = [p for p in re.split(r"[\s\-._]+", t) if p]
    while len(parts) > 1 and parts[-1] in SHARE_CLASS:
        parts.pop()
    return " ".join(parts) or None


def _fold(text):
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def norm_name(name):
    """'Kambi Group plc' -> 'kambi', 'Flat Capital AB (publ)' -> 'flat capital'."""
    if not name:
        return ""
    words = re.split(r"[^\w&/]+", _fold(name))
    words = [w for w in words if w]
    while len(words) > 1 and words[-1] in NAME_SUFFIXES:
        words.pop()
    return " ".join(words)


def _region(exchange):
    if not exchange:
        return None
    e = exchange.lower()
    return "nordic" if any(n in e for n in NORDIC) else e


def same_company(a_name, a_ticker, a_exchange, b_name, b_ticker, b_exchange):
    na, nb = norm_name(a_name), norm_name(b_name)
    if na and na == nb:
        return True
    ta, tb = base_ticker(a_ticker), base_ticker(b_ticker)
    if ta and ta == tb:
        ra, rb = _region(a_exchange), _region(b_exchange)
        # same base ticker on the same market, or names that start the same way
        if ra is None or rb is None or ra == rb:
            return True
        if na.split()[:1] == nb.split()[:1]:
            return True
    return False


def find_company(db, name, ticker=None, exchange=None):
    """Find an existing company that is the same as (name, ticker, exchange)."""
    for c in db.query(Company).all():
        if same_company(name, ticker, exchange, c.name, c.ticker, c.exchange):
            return c
        aliases = json.loads(c.aliases_json or "[]")
        if any(norm_name(a) == norm_name(name) for a in aliases):
            return c
    return None


def _mention_count(db, company_id):
    return db.query(EpisodeCompanyMention).filter_by(company_id=company_id).count()


def merge(db, keep, drop):
    """Move everything from `drop` into `keep` and delete `drop`."""
    if keep.id == drop.id:
        return
    for m in db.query(EpisodeCompanyMention).filter_by(company_id=drop.id).all():
        clash = db.query(EpisodeCompanyMention).filter_by(episode_id=m.episode_id, company_id=keep.id).first()
        if clash:
            # both share classes discussed in the same episode: keep the richer mention
            if (m.importance or 1) > (clash.importance or 1):
                clash.sentiment, clash.conviction, clash.action = m.sentiment, m.conviction, m.action
                clash.importance, clash.notes_json, clash.first_mention_at = m.importance, m.notes_json, m.first_mention_at
            clash.mention_count = (clash.mention_count or 1) + (m.mention_count or 1)
            db.delete(m)
        else:
            m.company_id = keep.id
    aliases = set(json.loads(keep.aliases_json or "[]")) | set(json.loads(drop.aliases_json or "[]"))
    if drop.name != keep.name:
        aliases.add(drop.name)
    if drop.ticker and keep.ticker and drop.ticker != keep.ticker:
        aliases.add(drop.ticker)
    aliases.discard(keep.name)
    keep.aliases_json = json.dumps(sorted(aliases), ensure_ascii=False)
    keep.ticker = keep.ticker or drop.ticker
    keep.exchange = keep.exchange or drop.exchange
    if keep.listed is None:
        keep.listed = drop.listed
    if getattr(keep, "yahoo_symbol", None) is None and getattr(drop, "yahoo_symbol", None):
        keep.yahoo_symbol = drop.yahoo_symbol
    from .bids import move_bids
    move_bids(db, keep.id, drop.id)
    db.flush()
    db.delete(drop)
    db.flush()


def duplicate_groups(db):
    """Groups of companies that look like the same company, biggest first in each group."""
    companies = db.query(Company).order_by(Company.id).all()
    groups, used = [], set()
    for i, a in enumerate(companies):
        if a.id in used:
            continue
        group = [a]
        for b in companies[i + 1:]:
            if b.id not in used and same_company(a.name, a.ticker, a.exchange, b.name, b.ticker, b.exchange):
                group.append(b)
                used.add(b.id)
        if len(group) > 1:
            used.add(a.id)
            group.sort(key=lambda c: (-_mention_count(db, c.id), c.id))
            groups.append(group)
    return groups


def dedupe(db):
    n = 0
    for group in duplicate_groups(db):
        for other in group[1:]:
            merge(db, group[0], other)
            n += 1
    db.commit()
    return n


def main():
    init_db()
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("duplicates")
    sub.add_parser("dedupe")
    m = sub.add_parser("merge")
    m.add_argument("keep", type=int)
    m.add_argument("drop", type=int)
    a = ap.parse_args()
    db = SessionLocal()
    try:
        if a.cmd == "duplicates":
            groups = duplicate_groups(db)
            for g in groups:
                print("  ".join(f"#{c.id} {c.name} ({c.ticker})" for c in g))
            print(f"{len(groups)} group(s)")
        elif a.cmd == "dedupe":
            print(f"merged {dedupe(db)} duplicate(s)")
        else:
            keep, drop = db.get(Company, a.keep), db.get(Company, a.drop)
            if not keep or not drop:
                raise SystemExit("no such company id")
            merge(db, keep, drop)
            db.commit()
            print(f"merged #{drop.id} into #{keep.id} {keep.name}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
