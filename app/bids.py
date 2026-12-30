"""Takeover bids.

An opinion given after a bid is about whether the deal goes through, not about the company,
so the track record keeps those apart ("Budcase"). Prices do not say when a bid came. This
module suggests likely bids; the user confirms or rejects them under Bolag -> Bud, and only
confirmed ones count.

  python -m app.bids          look for new suspected bids in the stored prices
"""
import json
import re
from datetime import date

from .db import SessionLocal, init_db, Bid, Company, Episode, EpisodeCompanyMention, Price

JUMP = 0.15             # a bid lifts the share at least this much in one day...
JUMP_HINT = 0.10        # ...or this much if a podcast talked about a bid around that time
QUIET_DAYS = 10         # trading days to look at after the jump
MIN_QUIET_DAYS = 3      # wait until there are this many
MAX_DRIFT = 0.04        # every close within this of the close on the day of the jump
MAX_MOVE = 0.01         # average daily move after the jump
MAX_MOVE_RATIO = 0.5    # and at most this share of the average daily move before it
STOPPED_DAYS = 10       # last close this many days older than the market's: no longer traded
HINT_BEFORE, HINT_AFTER = 10, 120       # days around the jump when talk of a bid is a clue

BID_WORDS = re.compile(r"\b(bud|budet|buden|budpliktsbud\w*|budpremi\w*|budgivar\w*|budkonsorti\w*|uppköp\w*)\b", re.I)


def bid_talk(notes_json):
    """The sentences about a bid in the analysis of a mention."""
    try:
        notes = json.loads(notes_json or "{}") or {}
    except ValueError:
        return []
    return [str(t) for k in ("points", "bull", "bear", "watch") for t in (notes.get(k) or [])
            if BID_WORDS.search(str(t))]


def _days(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _moves(closes):
    return [abs(b / a - 1) for a, b in zip(closes, closes[1:]) if a]


def find_jumps(prices, market_day, talk_days=()):
    """Days in [(day, close)] that look like a bid: [(day, description)]. The share jumps
    and then hardly moves, or jumps and stops trading."""
    out = []
    for i in range(1, len(prices)):
        day, close = prices[i]
        before = prices[i - 1][1]
        if not before or not close:
            continue
        jump = close / before - 1
        hinted = any(-HINT_BEFORE <= _days(day, d) <= HINT_AFTER for d in talk_days)
        if jump < (JUMP_HINT if hinted else JUMP):
            continue
        after = [c for _, c in prices[i + 1:i + 1 + QUIET_DAYS]]
        last = prices[-1][0]
        if len(after) < QUIET_DAYS and _days(last, market_day) > STOPPED_DAYS:
            out.append((day, f"Upp {jump * 100:.0f} % och slutade handlas {last}"))
            continue
        if len(after) < MIN_QUIET_DAYS:
            continue
        drift = max(abs(c / close - 1) for c in after)
        moves = _moves([close, *after])
        move = sum(moves) / len(moves)
        usual = _moves([c for _, c in prices[max(0, i - 31):i]])
        if drift > MAX_DRIFT or move > MAX_MOVE:
            continue
        if len(usual) >= 5 and move > MAX_MOVE_RATIO * sum(usual) / len(usual):
            continue
        out.append((day, f"Upp {jump * 100:.0f} %, sedan högst {drift * 100:.1f} % därifrån på {len(after)} handelsdagar"))
    return out


def _known(bids, day):
    """Is this jump already suggested, confirmed or rejected?"""
    for b in bids:
        if day in (b.found_day, b.bid_day):
            return True
        if b.status != "rejected" and abs(_days(b.bid_day, day)) <= 10:
            return True
        if b.status == "confirmed" and b.bid_day <= day and (not b.end_day or day < b.end_day):
            return True         # a raised bid is still the same bid
    return False


def suggest_bids(db, only=None):
    """Add new suspected bids. Existing rows are never changed. Returns the new ones."""
    from .prices import NONE, RELIABLE_UNTIL
    talk = {}
    for cid, published, notes in (db.query(EpisodeCompanyMention.company_id, Episode.published_at,
                                           EpisodeCompanyMention.notes_json)
                                  .join(Episode, Episode.id == EpisodeCompanyMention.episode_id)):
        if published and bid_talk(notes):
            talk.setdefault(cid, []).append(published.date().isoformat())
    by_company = {}
    for b in db.query(Bid):
        by_company.setdefault(b.company_id, []).append(b)
    companies = [c for c in db.query(Company).filter(Company.yahoo_symbol.isnot(None), Company.yahoo_symbol != NONE)
                 if (not only or c.yahoo_symbol in only) and c.yahoo_symbol not in RELIABLE_UNTIL]
    prices, wanted = {}, {c.yahoo_symbol for c in companies}
    market_day = ""
    for sym, day, close in db.query(Price.symbol, Price.day, Price.close).order_by(Price.symbol, Price.day):
        market_day = max(market_day, day)
        if sym in wanted:
            prices.setdefault(sym, []).append((day, close))
    new = []
    for c in companies:
        known = by_company.setdefault(c.id, [])
        for day, why in find_jumps(prices.get(c.yahoo_symbol, []), market_day, talk.get(c.id, ())):
            if not _known(known, day):
                b = Bid(company_id=c.id, bid_day=day, found_day=day, status="suspected", note=why)
                db.add(b)
                known.append(b)
                new.append(b)
    db.flush()
    return new


# ---------------------------------------------------------------- the user's decisions

def _day(text, what):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(f"{what} ska skrivas som ÅÅÅÅ-MM-DD.")


def save_bid(db, bid=None, company_id=None, day=None, end=None, price=None, source=None, status=None):
    """Create a bid or change one. Raises ValueError with a message for the user."""
    day, end = _day(day, "Datumet"), _day(end, "Slutdatumet")
    if not day:
        raise ValueError("Fyll i datumet då budet kom.")
    if end and end <= day:
        raise ValueError("Slutdatumet måste vara efter datumet då budet kom.")
    try:
        price = float(price.replace(" ", "").replace(",", ".")) if (price or "").strip() else None
    except ValueError:
        raise ValueError("Budpriset ska vara ett tal, till exempel 62 eller 11,25.")
    if price is not None and not 0 < price < float("inf"):
        raise ValueError("Budpriset måste vara större än noll.")
    if bid is None:
        if not company_id or not db.get(Company, company_id):
            raise ValueError("Välj ett bolag.")
        bid = db.query(Bid).filter_by(company_id=company_id, bid_day=day).first() or Bid(company_id=company_id)
    elif db.query(Bid).filter(Bid.company_id == bid.company_id, Bid.bid_day == day, Bid.id != bid.id).first():
        raise ValueError(f"Bolaget har redan ett bud med datumet {day}.")
    bid.bid_day, bid.end_day, bid.bid_price = day, end, price
    bid.source = (source or "").strip() or None
    if status:
        bid.status = status
    db.add(bid)
    db.flush()
    return bid


def move_bids(db, keep_id, drop_id):
    """Merging two companies: the bids follow. If both have one on the same day, the one the
    user has decided on wins."""
    rank = {"suspected": 0, "rejected": 1, "confirmed": 2}
    for b in db.query(Bid).filter_by(company_id=drop_id).all():
        clash = db.query(Bid).filter_by(company_id=keep_id, bid_day=b.bid_day).first()
        if not clash:
            b.company_id = keep_id
            continue
        if rank[b.status] > rank[clash.status]:
            for f in ("status", "end_day", "bid_price", "source", "note", "found_day"):
                setattr(clash, f, getattr(b, f))
        db.delete(b)
    db.flush()


def main():
    init_db()
    db = SessionLocal()
    try:
        new = suggest_bids(db)
        db.commit()
        for b in new:
            print(f"{db.get(Company, b.company_id).name}: {b.bid_day} {b.note}")
        print(f"{len(new)} new suspected bid(s) to review under Bolag -> Bud")
    finally:
        db.close()


if __name__ == "__main__":
    main()
