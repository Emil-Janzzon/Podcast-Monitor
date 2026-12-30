"""Read-only queries for the website (plain sqlite3, no SQLAlchemy needed)."""
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta

from .indices import INDICES, NORDIC, NORDIC_SUFFIXES, OTHER, fx_symbol, index_for

MONTHS = ["jan.", "feb.", "mars", "apr.", "maj", "juni", "juli", "aug.", "sep.", "okt.", "nov.", "dec."]
SENT_LABEL = {"positive": "Positiv", "negative": "Negativ", "neutral": "Neutral", "mixed": "Blandad"}
ACTION_LABEL = {"bought": "Köpt", "sold": "Sålt", "owns": "Äger", "short": "Blankar"}
TYPE_LABEL = {"aktiesnack": "Aktiesnack", "intervju": "Intervju", "tema": "Tema", "blandat": "Blandat"}
CONV_LABEL = {1: "Mycket negativ", 2: "Skeptisk", 3: "Neutral", 4: "Positiv", 5: "Stark köpvilja"}
SHORT_LABEL = "Negativ (blankar)"
SENT_CONVICTION = {"positive": 4, "negative": 2, "neutral": 3, "mixed": 3}
NO_SYMBOL = "-"


# ---------------------------------------------------------------- helpers

def connect(db_file):
    conn = sqlite3.connect(db_file, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def has_tables(conn):
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {"episodes", "podcasts", "companies", "episode_company_mentions"} <= have


def columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def loads(s, default=None):
    if not s or not isinstance(s, str):
        return default
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return default


def to_date(v):
    if not v:
        return None
    if isinstance(v, (date, datetime)):
        return v if isinstance(v, date) else v.date()
    try:
        return datetime.fromisoformat(str(v)[:19]).date()
    except ValueError:
        return None


def sv_date(v, with_year=None):
    d = to_date(v)
    if not d:
        return ""
    if with_year is None:
        with_year = d.year != date.today().year
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if with_year else "")


def fmt_ts(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def ts_seconds(ts):
    if not ts or not re.fullmatch(r"\d{1,2}(:\d{2}){1,2}", str(ts).strip()):
        return None
    p = [int(x) for x in str(ts).strip().split(":")]
    return p[0] * 60 + p[1] if len(p) == 2 else p[0] * 3600 + p[1] * 60 + p[2]


def overall_sentiment(pos, neg, neu):
    """One label for a company across several mentions."""
    total = pos + neg + neu
    if not total:
        return "neutral"
    if pos and neg and min(pos, neg) / max(pos, neg) >= 0.6:
        return "mixed"
    if pos > neg and pos >= 0.4 * total:
        return "positive"
    if neg > pos and neg >= 0.4 * total:
        return "negative"
    return "neutral"


def _since(days):
    return (date.today() - timedelta(days=days)).isoformat() if days else None


def _where(podcast_id=None, days=None, alias="e"):
    w, p = [], []
    if podcast_id:
        w.append(f"{alias}.podcast_id = ?")
        p.append(podcast_id)
    if days:
        w.append(f"date({alias}.published_at) >= date(?)")
        p.append(_since(days))
    return w, p


# A short rated 4-5 is a strong belief that the share will FALL: the analysis rated the idea
# instead of the share. It is read as the opposite rating, 5 -> 1 and 4 -> 2, everywhere;
# the database keeps what the analysis said.
def shorted_high(conviction, action):
    return action == "short" and conviction >= 4


def _conv_sql(conn, alias="m"):
    """SQL for a mention's 1-5 conviction (older rows: derived from sentiment)."""
    cols = columns(conn, "episode_company_mentions")
    conv = f"CASE {alias}.sentiment WHEN 'positive' THEN 4 WHEN 'negative' THEN 2 ELSE 3 END"
    if "conviction" in cols:
        conv = f"COALESCE({alias}.conviction, {conv})"
    if "action" in cols:        # same rule as shorted_high
        conv = f"CASE WHEN {alias}.action = 'short' AND {conv} >= 4 THEN 6 - {conv} ELSE {conv} END"
    return conv


def _sent_sql(conn, alias="m"):
    """SQL for a mention's sentiment, negative for a short rated 4-5."""
    if "action" not in columns(conn, "episode_company_mentions"):
        return f"{alias}.sentiment"
    return f"CASE WHEN {alias}.action = 'short' AND {alias}.sentiment = 'positive' THEN 'negative' ELSE {alias}.sentiment END"


def _mention_dict(r):
    notes = loads(r["notes_json"], {}) or {}
    keys = r.keys()
    action = (r["action"] if "action" in keys else None) or notes.get("action")
    importance = (r["importance"] if "importance" in keys else None) or notes.get("importance") or 2
    ts = r["first_mention_at"] or notes.get("timestamp")
    points = notes.get("points") or ([notes["notes"]] if notes.get("notes") else [])
    sentiment = r["sentiment"] or "neutral"
    conviction = (r["conviction"] if "conviction" in keys else None) or notes.get("conviction") \
        or SENT_CONVICTION.get(sentiment, 3)
    conviction = int(conviction)
    shorted = shorted_high(conviction, action)
    if shorted:
        conviction, sentiment = 6 - conviction, "negative"
    return {
        "conviction": conviction, "shorted": shorted, "figures": notes.get("figures") or [],
        "company_id": r["company_id"], "name": r["company"], "ticker": r["ticker"],
        "exchange": r["exchange"] if "exchange" in keys else notes.get("exchange"),
        "sentiment": sentiment, "action": action if action in ACTION_LABEL else None,
        "importance": importance, "timestamp": ts, "seconds": ts_seconds(ts),
        "mention_count": r["mention_count"] or 1, "who": notes.get("who"),
        "points": points, "bull": notes.get("bull") or [], "bear": notes.get("bear") or [],
        "valuation": notes.get("valuation"), "watch": notes.get("watch") or [],
        "quote": notes.get("quote"),
    }


# ---------------------------------------------------------------- queries

def podcasts(conn):
    return [dict(r) for r in conn.execute(
        """SELECT p.id, p.name, COUNT(e.id) AS episodes,
                  SUM(e.status = 'done') AS done, MAX(e.published_at) AS latest
           FROM podcasts p LEFT JOIN episodes e ON e.podcast_id = p.id
           GROUP BY p.id ORDER BY p.name""")]


def stats(conn, days=None):
    w, p = _where(days=days)
    where = "WHERE " + " AND ".join(w) if w else ""
    r = conn.execute(f"""SELECT COUNT(*) AS episodes, SUM(e.status='done') AS done,
                         SUM(e.status IN ('discovered','downloaded','transcribed')) AS queued,
                         SUM(e.status='error') AS errors FROM episodes e {where}""", p).fetchone()
    c = conn.execute(f"""SELECT COUNT(DISTINCT m.company_id) FROM episode_company_mentions m
                         JOIN episodes e ON e.id = m.episode_id {where}""", p).fetchone()[0]
    return {**{k: (r[k] or 0) for k in r.keys()}, "companies": c or 0}


def top_companies(conn, days=30, podcast_id=None, listed_only=False, sentiment=None,
                  q=None, sort="episodes", limit=None):
    w, p = _where(podcast_id, days)
    has_listed = "listed" in columns(conn, "companies")
    if listed_only and has_listed:
        w.append("(c.listed = 1 OR c.ticker IS NOT NULL)")
    if q:
        w.append("(c.name LIKE ? OR c.ticker LIKE ? OR c.aliases_json LIKE ?)")
        p += [f"%{q}%"] * 3
    where = "WHERE " + " AND ".join(w) if w else ""
    order = {"episodes": "episodes DESC, last DESC", "latest": "last DESC, episodes DESC",
             "name": "c.name COLLATE NOCASE"}.get(sort, "episodes DESC")
    rows = conn.execute(f"""
        SELECT c.id, c.name, c.ticker, c.exchange, {"c.listed" if has_listed else "NULL"} AS listed,
               COUNT(DISTINCT m.episode_id) AS episodes,
               COUNT(DISTINCT e.podcast_id) AS podcasts,
               SUM(COALESCE(m.mention_count, 1)) AS mentions,
               SUM({_sent_sql(conn)} = 'positive') AS pos,
               SUM({_sent_sql(conn)} = 'negative') AS neg,
               SUM({_sent_sql(conn)} IN ('neutral', 'mixed')) AS neu,
               AVG({_conv_sql(conn)}) AS conviction,
               MAX(e.published_at) AS last
        FROM companies c
        JOIN episode_company_mentions m ON m.company_id = c.id
        JOIN episodes e ON e.id = m.episode_id
        {where}
        GROUP BY c.id ORDER BY {order} {"LIMIT ?" if limit else ""}""",
        p + ([limit] if limit else [])).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["sentiment"] = overall_sentiment(d["pos"] or 0, d["neg"] or 0, d["neu"] or 0)
        d["last_label"] = sv_date(d["last"])
        out.append(d)
    if sentiment:
        out = [d for d in out if d["sentiment"] == sentiment]
    return out


def episodes(conn, podcast_id=None, days=None, etype=None, q=None, status=("done",), limit=50, offset=0):
    w, p = _where(podcast_id, days)
    if status:
        w.append(f"e.status IN ({','.join('?' * len(status))})")
        p += list(status)
    has_type = "episode_type" in columns(conn, "episode_summaries")
    if etype and has_type:
        w.append("s.episode_type = ?")
        p.append(etype)
    if q:
        w.append("(e.title LIKE ? OR s.summary_long LIKE ?)")
        p += [f"%{q}%", f"%{q}%"]
    where = "WHERE " + " AND ".join(w) if w else ""
    rows = conn.execute(f"""
        SELECT e.id, e.title, e.published_at, e.status, e.duration_seconds, p.name AS podcast,
               s.summary_long, {"s.episode_type" if has_type else "NULL"} AS episode_type
        FROM episodes e JOIN podcasts p ON p.id = e.podcast_id
        LEFT JOIN episode_summaries s ON s.episode_id = e.id
        {where}
        ORDER BY e.published_at DESC, e.id DESC LIMIT ? OFFSET ?""", p + [limit, offset]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["date_label"] = sv_date(d["published_at"])
        summary = (d["summary_long"] or "").split("\n\n")[0]
        d["teaser"] = summary[:320] + ("…" if len(summary) > 320 else "")
        d["companies"] = [
            {"id": m["company_id"], "name": m["name"], "sentiment": m["sentiment"]}
            for m in conn.execute(f"""SELECT m.company_id, c.name, {_sent_sql(conn)} AS sentiment FROM episode_company_mentions m
                                     JOIN companies c ON c.id = m.company_id WHERE m.episode_id = ?
                                     ORDER BY COALESCE(m.importance, 2) DESC, m.id""", (d["id"],))]
        out.append(d)
    return out


def episode(conn, episode_id):
    e = conn.execute("""SELECT e.*, p.name AS podcast FROM episodes e
                        JOIN podcasts p ON p.id = e.podcast_id WHERE e.id = ?""", (episode_id,)).fetchone()
    if not e:
        return None
    e = dict(e)
    s = conn.execute("SELECT * FROM episode_summaries WHERE episode_id = ?", (episode_id,)).fetchone()
    s = dict(s) if s else {}
    analysis = loads(s.get("analysis_json"), {}) or {}
    if s and not analysis:  # summaries made by the old version
        analysis = {"summary": s.get("summary_long", ""),
                    "takeaways": loads(s.get("key_points_json"), []) or []}
    mcols = columns(conn, "episode_company_mentions")
    extra = ", ".join(c for c in ("m.action", "m.importance") if c.split(".")[1] in mcols)
    rows = conn.execute(f"""
        SELECT m.*, c.name AS company, c.ticker, c.exchange {"," + extra if extra else ""}
        FROM episode_company_mentions m JOIN companies c ON c.id = m.company_id
        WHERE m.episode_id = ? ORDER BY m.id""", (episode_id,)).fetchall()
    mentions = [_mention_dict(r) for r in rows]
    mentions.sort(key=lambda m: (m["seconds"] is None, m["seconds"] or 0))
    t = conn.execute("SELECT model_name, segments_json, raw_text FROM transcripts WHERE episode_id = ?",
                     (episode_id,)).fetchone()
    segments = loads(t["segments_json"], []) if t else []
    e["date_label"] = sv_date(e["published_at"], with_year=True)
    return {
        "episode": e,
        "type": s.get("episode_type") or analysis.get("episode_type"),
        "summary": [p for p in (analysis.get("summary") or "").split("\n\n") if p.strip()],
        "takeaways": analysis.get("takeaways") or [],
        "tips": analysis.get("tips") or [],
        "guests": analysis.get("guests") or [],
        "ads": [{"start": a.get("start"), "end": a.get("end"), "what": a.get("what"),
                 "sec": ts_seconds(a.get("start"))} for a in analysis.get("ads") or []],
        "ads_cut": [(fmt_ts(a), fmt_ts(b)) for a, b in analysis.get("ads_removed") or []],
        "usage": analysis.get("_usage"),
        "mentions": mentions,
        "transcript": [{"ts": fmt_ts(x.get("start")), "sec": int(x.get("start", 0)), "text": x.get("text", "")}
                       for x in segments] or ([{"ts": "", "sec": 0, "text": t["raw_text"]}] if t else []),
        "model": t["model_name"] if t else None,
    }


def company(conn, company_id, days=None):
    c = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if not c:
        return None
    c = dict(c)
    w, p = _where(days=days)
    w.append("m.company_id = ?")
    p.append(company_id)
    mcols = columns(conn, "episode_company_mentions")
    extra = ", ".join(x for x in ("m.action", "m.importance") if x.split(".")[1] in mcols)
    rows = conn.execute(f"""
        SELECT m.*, c.name AS company, c.ticker, c.exchange, e.title, e.published_at, e.id AS ep_id,
               pd.name AS podcast {"," + extra if extra else ""}
        FROM episode_company_mentions m
        JOIN companies c ON c.id = m.company_id
        JOIN episodes e ON e.id = m.episode_id
        JOIN podcasts pd ON pd.id = e.podcast_id
        WHERE {" AND ".join(w)}
        ORDER BY e.published_at DESC""", p).fetchall()
    mentions = []
    for r in rows:
        m = _mention_dict(r)
        m.update(episode_id=r["ep_id"], episode_title=r["title"], podcast=r["podcast"],
                 date_label=sv_date(r["published_at"]), date=to_date(r["published_at"]))
        mentions.append(m)
    pos = sum(m["sentiment"] == "positive" for m in mentions)
    neg = sum(m["sentiment"] == "negative" for m in mentions)
    neu = len(mentions) - pos - neg
    c["aliases"] = loads(c.get("aliases_json"), []) or []
    return {"company": c, "mentions": mentions, "pos": pos, "neg": neg, "neu": neu,
            "sentiment": overall_sentiment(pos, neg, neu),
            "podcasts": sorted({m["podcast"] for m in mentions})}


def opinion_history(conn, company, mentions):
    """How each podcast's view of one company has changed: points over time per podcast
    (conviction 1-5), first vs latest view, and the share price over the same period.
    `mentions` as returned by company() (newest first)."""
    if len(mentions) < 2:
        return None
    by_pod = {}
    for m in sorted(mentions, key=lambda m: m["date"]):
        by_pod.setdefault(m["podcast"], []).append(m)
    days = [m["date"] for m in mentions if m["date"]]
    start, end = min(days), max(max(days), date.today())
    span = max((end - start).days, 1)
    pad = max(span * 0.03, 2)
    x0, x1 = start - timedelta(days=pad), end + timedelta(days=pad)
    total = (x1 - x0).days

    def x(d):                       # 0..1 along the shared time axis
        return (d - x0).days / total

    rows = []
    for pod, ms in by_pod.items():
        real = [m for m in ms if m["importance"] >= 2] or ms
        first, last = real[0], real[-1]
        timeline, prev = [], None
        for m in ms:
            changed = None
            if m["importance"] >= 2:
                if prev is not None and m["conviction"] != prev:
                    changed = m["conviction"] - prev
                prev = m["conviction"]
            timeline.append({"date": m["date_label"], "conv": m["conviction"], "shorted": m["shorted"],
                             "passing": m["importance"] < 2,
                             "action": ACTION_LABEL.get(m["action"]), "action_key": m["action"],
                             "who": m["who"], "points": m["points"][:3], "bull": m["bull"][:2],
                             "bear": m["bear"][:2], "quote": m["quote"], "episode_id": m["episode_id"],
                             "seconds": m["seconds"], "changed": changed})
        rows.append({
            "podcast": pod, "timeline": timeline,
            "points": [{"x": x(m["date"]), "conv": m["conviction"], "passing": m["importance"] < 2,
                        "date": m["date_label"], "episode_id": m["episode_id"], "title": m["episode_title"],
                        "label": SHORT_LABEL if m["shorted"] else CONV_LABEL.get(m["conviction"]), "action": ACTION_LABEL.get(m["action"]),
                        "point": (m["points"] or [""])[0]} for m in ms],
            "line": [(x(m["date"]), m["conviction"]) for m in real],
            "first": first, "last": last, "n": len(real),
            "change": last["conviction"] - first["conviction"] if len(real) > 1 else None,
        })
    rows.sort(key=lambda r: r["last"]["date"], reverse=True)

    # month ticks on the shared axis
    ticks, d = [], date(x0.year, x0.month, 1)
    step = 1 if total <= 200 else 3 if total <= 800 else 12
    while d <= x1:
        if d >= x0:
            ticks.append({"x": x(d), "label": MONTHS[d.month - 1] + (f" {d.year}" if d.month == 1 or not ticks else "")})
        m = d.month - 1 + step
        d = date(d.year + m // 12, m % 12 + 1, 1)

    price = None
    sym = company.get("yahoo_symbol")
    if sym and sym != NO_SYMBOL and _has_prices(conn):
        pts = [(to_date(day), close) for day, close in conn.execute(
            "SELECT day, close FROM prices WHERE symbol = ? AND day >= ? AND day <= ? ORDER BY day",
            (sym, x0.isoformat(), x1.isoformat()))]
        pts = [(d, c) for d, c in pts if d and c]
        if len(pts) >= 2:
            paid = PriceBook(conn, {sym}).payouts(sym, pts[0][0].isoformat(), pts[-1][0].isoformat())
            lo, hi = min(c for _, c in pts), max(c for _, c in pts)
            price = {"symbol": sym, "lo": lo, "hi": hi, "first": pts[0], "last": pts[-1],
                     "first_label": sv_date(pts[0][0]), "last_label": sv_date(pts[-1][0]),
                     "change": (pts[-1][1] + paid) / pts[0][1] - 1,      # payouts included
                     "line": [(x(d), (c - lo) / (hi - lo) if hi > lo else 0.5) for d, c in pts]}

    all_real = [m for m in mentions if m["importance"] >= 2] or mentions
    recent_cut = date.today() - timedelta(days=30)
    recent = [m["conviction"] for m in all_real if m["date"] >= recent_cut]
    before = [m["conviction"] for m in all_real if m["date"] < recent_cut]
    return {"rows": rows, "ticks": ticks, "price": price,
            "recent": sum(recent) / len(recent) if recent else None,
            "before": sum(before) / len(before) if before else None,
            "n_recent": len(recent), "n_before": len(before)}


def search(conn, query, podcast_id=None, days=None, max_episodes=40, max_hits=6):
    if not query or not query.strip():
        return []
    w, p = _where(podcast_id, days)
    w.append("t.raw_text LIKE ?")
    p.append(f"%{query.strip()}%")
    rows = conn.execute(f"""
        SELECT e.id, e.title, e.published_at, pd.name AS podcast, t.raw_text, t.segments_json
        FROM transcripts t JOIN episodes e ON e.id = t.episode_id JOIN podcasts pd ON pd.id = e.podcast_id
        WHERE {" AND ".join(w)} ORDER BY e.published_at DESC LIMIT ?""", p + [max_episodes]).fetchall()
    pat = re.compile(re.escape(query.strip()), re.IGNORECASE)
    out = []
    for r in rows:
        segs = loads(r["segments_json"], []) or []
        hits = []
        for i, s in enumerate(segs):
            if pat.search(s.get("text", "")):
                ctx = " ".join(x.get("text", "") for x in segs[max(0, i - 1): i + 2])
                hits.append({"ts": fmt_ts(s.get("start")), "sec": int(s.get("start", 0)), "text": ctx})
                if len(hits) >= max_hits:
                    break
        if not hits:
            for m in list(pat.finditer(r["raw_text"]))[:max_hits]:
                a, b = max(0, m.start() - 160), m.end() + 160
                hits.append({"ts": "", "sec": None, "text": "…" + r["raw_text"][a:b] + "…"})
        out.append({"id": r["id"], "title": r["title"], "podcast": r["podcast"],
                    "date_label": sv_date(r["published_at"]), "total": len(pat.findall(r["raw_text"])),
                    "hits": hits})
    return out


def pipeline_status(conn):
    rows = conn.execute("""SELECT p.name AS podcast, e.status, COUNT(*) AS n FROM episodes e
                           JOIN podcasts p ON p.id = e.podcast_id GROUP BY p.name, e.status""").fetchall()
    table = {}
    for r in rows:
        table.setdefault(r["podcast"], {})[r["status"]] = r["n"]
    errors = [dict(r) for r in conn.execute(
        """SELECT e.id, e.title, e.published_at, e.error_message, p.name AS podcast FROM episodes e
           JOIN podcasts p ON p.id = e.podcast_id WHERE e.status = 'error'
           ORDER BY e.published_at DESC LIMIT 100""")]
    cost = None
    if "analysis_json" in columns(conn, "episode_summaries"):
        total = 0.0
        n = 0
        for (a,) in conn.execute("SELECT analysis_json FROM episode_summaries WHERE analysis_json IS NOT NULL"):
            u = (loads(a, {}) or {}).get("_usage") or {}
            if u:
                total += u.get("est_cost_usd", 0)
                n += 1
        cost = {"total": total, "episodes": n, "avg": total / n if n else 0}
    return {"table": table, "errors": errors, "cost": cost}


def retry_errors(conn, project_root):
    rows = conn.execute("""SELECT e.id, e.audio_path,
                                  EXISTS(SELECT 1 FROM transcripts t WHERE t.episode_id = e.id) AS has_t
                           FROM episodes e WHERE e.status = 'error'""").fetchall()
    for r in rows:
        if r["has_t"]:
            new = "transcribed"
        else:
            path = r["audio_path"]
            if path and not os.path.isabs(path):
                path = os.path.join(project_root, path)
            new = "downloaded" if path and os.path.exists(path) else "discovered"
        conn.execute("UPDATE episodes SET status = ?, error_message = NULL WHERE id = ?", (new, r["id"]))
    conn.commit()
    return len(rows)


def audio_source(conn, episode_id, project_root):
    r = conn.execute("SELECT audio_path, audio_url FROM episodes WHERE id = ?", (episode_id,)).fetchone()
    if not r:
        return None, None
    path = r["audio_path"]
    if path and not os.path.isabs(path):
        path = os.path.join(project_root, path)
    return (path if path and os.path.exists(path) else None), r["audio_url"]


# ---------------------------------------------------------------- prices / track record

def _has_prices(conn):
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return "prices" in have and "yahoo_symbol" in columns(conn, "companies")


class PriceBook:
    """Closing prices and payouts per symbol, with lookups by day."""

    def __init__(self, conn, symbols):
        from bisect import bisect_left
        self._bisect = bisect_left
        self.data, self.paid = {}, {}
        symbols = {s for s in symbols if s and s != NO_SYMBOL}
        if not symbols:
            return
        q = ",".join("?" * len(symbols))
        for sym, day, close in conn.execute(
                f"SELECT symbol, day, close FROM prices WHERE symbol IN ({q}) ORDER BY symbol, day", list(symbols)):
            days, closes = self.data.setdefault(sym, ([], []))
            days.append(day)
            closes.append(close)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'corporate_actions'").fetchone():
            for sym, day, amount, kind in conn.execute(
                    f"SELECT symbol, day, amount, kind FROM corporate_actions WHERE kind IN ('dividend', 'spinoff') "
                    f"AND symbol IN ({q})", list(symbols)):
                if kind == "dividend" or self._fell(sym, day):
                    self.paid.setdefault(sym, []).append((day, amount))

    def _fell(self, sym, day):
        """Is the drop from a spin-off in the prices? If Yahoo has recalculated the older
        closes it is not, and adding the spin-off would count it twice."""
        days, closes = self.data.get(sym, ([], []))
        i = self._bisect(days, day)
        return 0 < i < len(days) and closes[i] / closes[i - 1] - 1 < -SPINOFF_DROP

    def payouts(self, sym, after, until, rate=lambda day: 1):
        """Dividends and spin-offs per share with after < day <= until."""
        return sum(a * rate(d) for d, a in self.paid.get(sym, ()) if after < d <= until)

    def rate(self, currency, day):
        """SEK per unit of a currency on a day (or the last one before it). Raises LookupError
        if unknown: better no figure than a wrong one."""
        if not currency:
            raise LookupError("unknown currency")
        fx = fx_symbol(currency)
        if not fx:
            return 1.0
        found, rate = self.on_or_before(fx, day)
        if not found or found < _plus(day, -MAX_RATE_AGE):
            raise LookupError(f"no {fx} on {day}")
        return rate

    def on_or_before(self, sym, day):
        if sym not in self.data or not day:
            return None, None
        days, closes = self.data[sym]
        i = self._bisect(days, day + "~") - 1       # '~' sorts after the day itself
        return (days[i], closes[i]) if i >= 0 else (None, None)

    def on_or_after(self, sym, day):
        if sym not in self.data or not day:
            return None, None
        days, closes = self.data[sym]
        i = self._bisect(days, day)
        return (days[i], closes[i]) if i < len(days) else (None, None)

    def latest(self, sym):
        if sym not in self.data or not self.data[sym][0]:
            return None, None
        return self.data[sym][0][-1], self.data[sym][1][-1]

    def biggest_jump(self, sym, day_from, day_to):
        """Largest single-day move (as a fraction) between two days, payouts included."""
        if sym not in self.data or not day_from:
            return 0.0
        days, closes = self.data[sym]
        i, j = self._bisect(days, day_from), self._bisect(days, day_to + "~")
        return max((abs((closes[k] + self.payouts(sym, days[k - 1], days[k])) / closes[k - 1] - 1)
                    for k in range(i + 1, j) if closes[k - 1]), default=0.0)


# Approximate closing time (UTC) per market. An episode published after the close
# could only be acted on at the next session, so its entry price is the next close.
CLOSE_UTC = {"nordic": 15.5, "europe": 15.5, "us": 20.0}
JUMP_WARNING = 0.40
SPINOFF_DROP = 0.40
MAX_RATE_AGE = 7         # an exchange rate may be this many days old
MAX_ENTRY_GAP = 5        # calendar days from the opinion to the first close
MIN_PRICE = 0.001        # below this a "price" is a placeholder, not a trade
HORIZONS = {0: "Fram till i dag", 30: "1 månad", 91: "3 månader", 182: "6 månader", 365: "12 månader"}
STALE_DAYS = 10          # last close this much older than the index: no longer traded


def entry_day(published_at, symbol):
    dt = None
    try:
        dt = datetime.fromisoformat(str(published_at)[:19])
    except ValueError:
        return str(published_at or "")[:10]
    if symbol.endswith("-USD"):          # crypto: the next daily close
        return (dt.date() + timedelta(days=1)).isoformat()
    market = ("nordic" if symbol.endswith(NORDIC_SUFFIXES) else
              "us" if "." not in symbol else "europe")
    after_close = dt.hour + dt.minute / 60 >= CLOSE_UTC[market]
    return (dt.date() + timedelta(days=1 if after_close else 0)).isoformat()


def _plus(day, n):
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def measure(book, sym, bench, day, horizon=0, currencies=None):
    """How a share did from `day` (the first close on/after it) and `horizon` days on, or
    to the latest close if 0. Payouts count; the index is measured over the same days.

    status: ok / missing (no usable price) / waiting (horizon not reached) / new (no later
    close yet). `stopped`: the share is no longer traded, so both it and the index are
    measured to its last trading day.

    `currencies` (of the share and of the index): count both in SEK, payouts at the rate of
    the day they were paid. Without it each is measured in its own currency.
    """
    out = dict.fromkeys(("ret", "bench_ret", "excess", "price_then", "price_now", "entry_day",
                         "exit_day", "stopped"))
    out.update(status="missing", paid=0.0, jump=0.0)
    today = book.latest(bench)[0]
    if not sym or not day or not today or not book.latest(sym)[0]:
        return out
    d0, p0 = book.on_or_after(sym, day)
    pending = "waiting" if horizon else "new"
    if not d0:
        out["status"] = pending if today <= _plus(day, MAX_ENTRY_GAP) else "missing"
        return out
    if d0 > _plus(day, MAX_ENTRY_GAP) or p0 < MIN_PRICE:
        return out
    out.update(price_then=p0, entry_day=d0)
    last, last_close = book.latest(sym)
    target = _plus(day, horizon) if horizon else today
    if target > max(today, last):
        out["status"] = pending
        return out
    stopped = last < target and last < _plus(today, -STALE_DAYS)
    if stopped or not horizon:
        d1, p1 = last, last_close
    else:
        d1, p1 = book.on_or_after(sym, target)
    if not d1 or d1 <= d0:
        out["status"] = "missing" if stopped else pending       # stopped: there will be no later close
        return out
    b0, b1 = book.on_or_before(bench, d0)[1], book.on_or_before(bench, d1)[1]
    paid = book.payouts(sym, d0, d1)
    ret = (p1 + paid) / p0 - 1
    bret = b1 / b0 - 1 if b0 and b1 else None
    if currencies:
        share, index = currencies
        try:
            in_sek = book.payouts(sym, d0, d1, lambda d: book.rate(share, d))
            ret = (p1 * book.rate(share, d1) + in_sek) / (p0 * book.rate(share, d0)) - 1
            if bret is not None:
                bret = (1 + bret) * book.rate(index, d1) / book.rate(index, d0) - 1
        except LookupError:
            return out
    out.update(status="ok", ret=ret, bench_ret=bret, excess=ret - bret if bret is not None else None,
               price_now=p1, exit_day=d1, stopped=d1 if stopped else None, paid=paid,
               jump=book.biggest_jump(sym, d0, d1))
    return out


# The track record only scores positive opinions: whether a negative one was "right" was hard
# to read. True scores them again (right = the share lagged the index), but the Track record
# page then needs its columns for them back (see track.html in commit 5ad45db).
SCORE_NEGATIVE = False


def direction(conviction, action):
    """+1 = a positive opinion, -1 = negative, 0 = not counted. The conviction decides; for
    a neutral 3 what they did does (just owning the share is not an opinion). Shorting is
    always negative, whatever the conviction."""
    if action == "short":
        way = -1
    elif conviction != 3:
        way = 1 if conviction > 3 else -1
    else:
        way = {"bought": 1, "sold": -1, "short": -1}.get(action, 0)
    return way if way > 0 or SCORE_NEGATIVE else 0


def confirmed_bids(conn):
    """{company_id: [(first day, end day or None)]}"""
    out = {}
    if columns(conn, "bids"):
        for cid, day, end in conn.execute("SELECT company_id, bid_day, end_day FROM bids WHERE status = 'confirmed'"):
            out.setdefault(cid, []).append((day, end))
    return out


def calls(conn, days=None, podcast_id=None, min_importance=2, company_id=None, horizon=0,
          index=None):
    """Every opinion on a listed company, with how the stock did over the following
    `horizon` days (0 = until now).

    index: a key in INDICES compares every share with that one, counted in SEK. Otherwise
    Nordic shares get the Nordic index and the rest the S&P 500, in local currency."""
    chosen = INDICES.get(index)
    if not _has_prices(conn):
        return []
    w, p = _where(podcast_id, days)
    if company_id:
        w.append("m.company_id = ?")
        p.append(company_id)
    if min_importance and "importance" in columns(conn, "episode_company_mentions"):
        w.append("COALESCE(m.importance, 2) >= ?")
        p.append(min_importance)
    rows = conn.execute(f"""
        SELECT m.company_id, c.name, c.ticker, c.exchange, c.yahoo_symbol, {_conv_sql(conn)} AS conviction,
               m.sentiment, m.action, m.notes_json, e.id AS episode_id, e.title, e.published_at,
               pd.id AS podcast_id, pd.name AS podcast
        FROM episode_company_mentions m
        JOIN companies c ON c.id = m.company_id
        JOIN episodes e ON e.id = m.episode_id
        JOIN podcasts pd ON pd.id = e.podcast_id
        {"WHERE " + " AND ".join(w) if w else ""}
        ORDER BY e.published_at DESC""", p).fetchall()
    syms = {r["yahoo_symbol"] for r in rows} | ({chosen.symbol} if chosen else {NORDIC.symbol, OTHER.symbol})
    currency = {}
    if chosen and columns(conn, "symbol_currencies"):
        currency = {s: c for s, c in conn.execute("SELECT symbol, currency FROM symbol_currencies") if s in syms}
        syms |= {fx_symbol(c) for c in (*currency.values(), chosen.currency)} - {None}
    book, bids = PriceBook(conn, syms), confirmed_bids(conn)
    out = []
    for r in rows:
        day = str(r["published_at"] or "")[:10]
        sym = r["yahoo_symbol"] if r["yahoo_symbol"] != NO_SYMBOL else None
        bench = chosen or index_for(sym, r["exchange"])
        start = entry_day(r["published_at"], sym) if sym else None
        m = measure(book, sym, bench.symbol, start, horizon,
                    (currency.get(sym), bench.currency) if chosen else None)
        conviction, ex = int(r["conviction"]), m["excess"]
        way = direction(conviction, r["action"])
        # entry price from after the bid: a bet on the deal, not an opinion on the company
        bought = m["entry_day"] or start or day
        bid_case = any(b <= bought and (not end or bought < end) for b, end in bids.get(r["company_id"], ()))
        right = None if ex is None or not way else ex * way > 0
        notes = loads(r["notes_json"], {}) or {}
        out.append({
            "company_id": r["company_id"], "name": r["name"], "ticker": r["ticker"], "symbol": sym,
            "conviction": conviction, "sentiment": r["sentiment"],
            "action": r["action"] if r["action"] in ACTION_LABEL else None, "who": notes.get("who"),
            "episode_id": r["episode_id"], "episode_title": r["title"], "podcast_id": r["podcast_id"],
            "podcast": r["podcast"], "date_label": sv_date(r["published_at"]), "day": day,
            **m, "bench": bench.label, "direction": way, "right": right, "bid_case": bid_case, "warn": m["jump"] >= JUMP_WARNING,
            "entry_label": sv_date(m["entry_day"]), "exit_label": sv_date(m["exit_day"]),
        })
    return out


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def _stats(cs, way):
    """`way`: +1 if beating the index is right, -1 if lagging it is. Medians: one rights-issue crash (-80 %) must not decide a podcast's record."""
    cs = [c for c in cs if c["excess"] is not None]
    if not cs:
        return {"n": 0}
    return {"n": len(cs), "avg_ret": _median([c["ret"] for c in cs]),
            "avg_excess": _median([c["excess"] for c in cs]),
            "beat": sum(c["excess"] > 0 for c in cs) / len(cs),
            "hit": sum(c["excess"] * way > 0 for c in cs) / len(cs)}


def _score(group):
    """Summary of a set of calls: positive ones should beat the index, negative ones lag it."""
    return {"bull": _stats([c for c in group if c["direction"] > 0], 1),
            "bear": _stats([c for c in group if c["direction"] < 0], -1)}


def track_record(conn, days=None, podcast_id=None, conviction=None, horizon=0,
                 index=None):
    cs = calls(conn, days, podcast_id, horizon=horizon, index=index)
    after_bid, cs = [c for c in cs if c["bid_case"]], [c for c in cs if not c["bid_case"]]
    views = [c for c in cs if c["direction"]]
    by_pod = {}
    for c in views:
        by_pod.setdefault(c["podcast"], []).append(c)
    pods = [{"podcast": k, "id": v[0]["podcast_id"], **_score(v)} for k, v in by_pod.items()]
    pods = [p for p in pods if p["bull"]["n"] or p["bear"]["n"]]
    pods.sort(key=lambda p: -p["bull"]["avg_excess"] if p["bull"]["n"] else 9)

    def listed(group):
        group = [c for c in group if c["excess"] is not None and (c["direction"] or SCORE_NEGATIVE and conviction == 3)
                 and (not conviction or c["conviction"] == conviction)]
        # best first (a negative opinion is right when the share lags the index)
        return sorted(group, key=lambda c: -c["excess"] * (c["direction"] or 1))

    bid_calls = listed(after_bid)
    # the shares they own or bought themselves
    own = [{"action": a, "up": a != "sold",
            **_stats([c for c in (cs if SCORE_NEGATIVE else views) if c["action"] == a], -1 if a == "sold" else 1)}
           for a in (("owns", "bought", "sold") if SCORE_NEGATIVE else ("owns", "bought"))]
    total = _score(views)
    status = [c["status"] for c in views]
    return {"total": total, "podcasts": pods, "calls": listed(cs), "own": own,
            "bid_calls": bid_calls, "bid_excess": _median([c["excess"] for c in bid_calls]),
            "bid_ret": _median([c["ret"] for c in bid_calls]),
            "count": total["bull"]["n"] + total["bear"]["n"], "all": len(views),
            "waiting": status.count("waiting"), "too_new": status.count("new"),
            "unpriced": status.count("missing")}


def company_price(conn, company):
    sym = company.get("yahoo_symbol")
    if not sym or sym == NO_SYMBOL or not _has_prices(conn):
        return None
    book = PriceBook(conn, {sym})
    day, close = book.latest(sym)
    return {"symbol": sym, "close": close, "day": sv_date(day)} if close else None


# ---------------------------------------------------------------- trending

def trending(conn, days=7, weeks_back=8):
    """Companies discussed more than usual in the last `days`, and brand-new names."""
    since = _since(days)
    base_since = _since(days + weeks_back * 7)
    rows = conn.execute(f"""
        SELECT c.id, c.name, c.ticker,
               COUNT(DISTINCT CASE WHEN date(e.published_at) >= date(?) THEN m.episode_id END) AS recent,
               COUNT(DISTINCT CASE WHEN date(e.published_at) >= date(?) THEN e.podcast_id END) AS pods,
               COUNT(DISTINCT CASE WHEN date(e.published_at) < date(?) AND date(e.published_at) >= date(?)
                                   THEN m.episode_id END) AS prior,
               MIN(e.published_at) AS first_seen,
               AVG(CASE WHEN date(e.published_at) >= date(?) THEN {_conv_sql(conn)} END) AS conviction,
               MAX(CASE WHEN date(e.published_at) >= date(?) THEN COALESCE(m.importance, 2) END) AS importance
        FROM companies c JOIN episode_company_mentions m ON m.company_id = c.id
        JOIN episodes e ON e.id = m.episode_id
        GROUP BY c.id HAVING recent > 0""", (since, since, since, base_since, since, since)).fetchall()
    history_days = conn.execute("SELECT julianday(?) - julianday(MIN(published_at)) FROM episodes e "
                                "WHERE status = 'done'", (since,)).fetchone()[0] or 0
    weeks_hist = max(0.0, min(weeks_back, history_days / 7))
    hot, new = [], []
    for r in rows:
        d = dict(r)
        d["expected"] = d["prior"] / weeks_hist * (days / 7) if weeks_hist else 0
        d["lift"] = d["recent"] - d["expected"]
        if str(d["first_seen"])[:10] >= since:
            new.append(d)
        if d["recent"] >= 2 and d["lift"] >= 1:
            hot.append(d)
    hot.sort(key=lambda d: (-d["lift"], -d["pods"]))
    new.sort(key=lambda d: (-(d["importance"] or 0), -d["recent"], -(d["conviction"] or 3)))
    return {"hot": hot, "new": new, "history_weeks": round(weeks_hist, 1), "days": days}


def trends(conn, days=7, weeks_back=8, podcast_id=None, sort="talked"):
    """Everything for the Trendar page: what is rising, new, most discussed, where the
    mood is shifting and where the podcasts disagree - for the last `days`."""
    since = _since(days)
    base_since = _since(days + weeks_back * 7)
    spark_since = (date.today() - timedelta(days=weeks_back * 7)).isoformat()
    w, p = ["date(e.published_at) >= date(?)"], [min(base_since, spark_since)]
    if podcast_id:
        w.append("e.podcast_id = ?")
        p.append(podcast_id)
    rows = conn.execute(f"""
        SELECT c.id, c.name, c.ticker, c.yahoo_symbol, m.episode_id, e.podcast_id, pd.name AS podcast,
               date(e.published_at) AS day, COALESCE(m.importance, 2) AS importance,
               {_conv_sql(conn)} AS conviction
        FROM episode_company_mentions m
        JOIN companies c ON c.id = m.company_id
        JOIN episodes e ON e.id = m.episode_id
        JOIN podcasts pd ON pd.id = e.podcast_id
        WHERE {" AND ".join(w)}""", p).fetchall()
    first_seen = {r[0]: str(r[1])[:10] for r in conn.execute(
        "SELECT m.company_id, MIN(e.published_at) FROM episode_company_mentions m "
        "JOIN episodes e ON e.id = m.episode_id GROUP BY m.company_id")}
    history_days = conn.execute("SELECT julianday(?) - julianday(MIN(published_at)) FROM episodes "
                                "WHERE status = 'done'", (since,)).fetchone()[0] or 0
    weeks_hist = max(0.0, min(weeks_back, history_days / 7))
    today = date.today()

    co = {}
    for r in rows:
        d = co.setdefault(r["id"], {"id": r["id"], "name": r["name"], "ticker": r["ticker"],
                                    "symbol": r["yahoo_symbol"], "recent_eps": set(), "pods": {},
                                    "prior_eps": set(), "conv_now": [], "conv_before": [],
                                    "week_eps": [set() for _ in range(weeks_back)],
                                    "bulls": set(), "bears": set()})
        day = r["day"]
        age = (today - date.fromisoformat(day)).days
        if 0 <= age < weeks_back * 7:
            d["week_eps"][weeks_back - 1 - age // 7].add(r["episode_id"])
        if day >= since:
            d["recent_eps"].add(r["episode_id"])
            d["pods"][r["podcast_id"]] = r["podcast"]
            if r["importance"] >= 2:
                d["conv_now"].append(r["conviction"])
                if r["conviction"] >= 4:
                    d["bulls"].add(r["podcast"])
                elif r["conviction"] <= 2:
                    d["bears"].add(r["podcast"])
        elif day >= base_since:
            d["prior_eps"].add(r["episode_id"])
            if r["importance"] >= 2:
                d["conv_before"].append(r["conviction"])

    out = []
    for d in co.values():
        if not d["recent_eps"]:
            continue
        d["recent"] = len(d["recent_eps"])
        d["prior"] = len(d["prior_eps"])
        d["n_pods"] = len(d["pods"])
        d["podcasts"] = sorted(d["pods"].values())
        d["expected"] = d["prior"] / weeks_hist * (days / 7) if weeks_hist else 0
        d["lift"] = d["recent"] - d["expected"]
        d["first_seen"] = first_seen.get(d["id"], "")
        d["is_new"] = d["first_seen"] >= since
        d["conviction"] = sum(d["conv_now"]) / len(d["conv_now"]) if d["conv_now"] else None
        d["conv_prior"] = sum(d["conv_before"]) / len(d["conv_before"]) if d["conv_before"] else None
        d["shift"] = (d["conviction"] - d["conv_prior"]
                      if d["conviction"] is not None and d["conv_prior"] is not None else None)
        d["weeks"] = [len(s) for s in d["week_eps"]]
        d["bulls"], d["bears"] = sorted(d["bulls"]), sorted(d["bears"])
        out.append(d)

    book = PriceBook(conn, {d["symbol"] for d in out})
    for d in out:
        sym = d["symbol"] if d["symbol"] != NO_SYMBOL else None
        _, p0 = book.on_or_after(sym, since) if sym else (None, None)
        _, p1 = book.latest(sym) if sym else (None, None)
        d["move"] = (p1 / p0 - 1) if p0 and p1 else None

    by = lambda key: sorted(out, key=key)
    rated = [d for d in out if d["conviction"] is not None]
    top_keys = {
        "talked": lambda d: (-d["recent"], -d["n_pods"], d["name"]),
        "conviction": lambda d: (-(d["conviction"] if d["conviction"] is not None else 0), -d["recent"]),
        "move": lambda d: (-(d["move"] if d["move"] is not None else -9), -d["recent"]),
    }
    return {
        "days": days,
        "history_weeks": round(weeks_hist, 1),
        "weeks_back": weeks_back,
        "hot": [d for d in by(lambda d: (-d["lift"], -d["n_pods"])) if d["recent"] >= 2 and d["lift"] >= 1],
        "new": [d for d in by(lambda d: (-d["recent"], -(d["conviction"] or 3))) if d["is_new"]],
        "top": by(top_keys.get(sort, top_keys["talked"]))[:30],
        "sort": sort if sort in top_keys else "talked",
        # mood of the period: average 1-5 conviction over real discussions (not passing mentions)
        "bullish": sorted([d for d in rated if d["conviction"] >= 3.5],
                          key=lambda d: (-d["conviction"], -len(d["conv_now"])))[:12],
        "bearish": sorted([d for d in rated if d["conviction"] <= 2.5],
                          key=lambda d: (d["conviction"], -len(d["conv_now"])))[:12],
        "warmer": [d for d in by(lambda d: -(d["shift"] or 0)) if (d["shift"] or 0) >= 1],
        "cooler": [d for d in by(lambda d: d["shift"] or 0) if (d["shift"] or 0) <= -1],
        "split": [d for d in by(lambda d: (-(len(d["bulls"]) + len(d["bears"])), d["name"]))
                  if d["bulls"] and d["bears"]],
        "companies": len(out),
        "episodes": len({e for d in out for e in d["recent_eps"]}),
    }


def symbol_review(conn):
    """Companies without a share price symbol, with any suggestions from the ticker list."""
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    rows = conn.execute("""
        SELECT c.id, c.name, c.ticker, c.exchange, c.listed, COUNT(m.id) AS mentions,
               MAX(COALESCE(m.importance, 2)) AS importance, MAX(e.published_at) AS last_seen
        FROM companies c JOIN episode_company_mentions m ON m.company_id = c.id
        JOIN episodes e ON e.id = m.episode_id
        WHERE COALESCE(c.yahoo_symbol, '-') = '-'
        GROUP BY c.id ORDER BY importance DESC, mentions DESC, c.name""").fetchall()
    sugg = {}
    if "symbol_suggestions" in have:
        for r in conn.execute("SELECT * FROM symbol_suggestions WHERE status = 'pending' ORDER BY score DESC"):
            sugg.setdefault(r["company_id"], []).append(dict(r))
    out = []
    for r in rows:
        d = dict(r)
        note = conn.execute("""SELECT m.notes_json, pd.name FROM episode_company_mentions m
            JOIN episodes e ON e.id = m.episode_id JOIN podcasts pd ON pd.id = e.podcast_id
            WHERE m.company_id = ? ORDER BY COALESCE(m.importance, 2) DESC LIMIT 1""", (r["id"],)).fetchone()
        n = loads(note["notes_json"], {}) if note else {}
        d["hint"] = " ".join((n.get("points") or [])[:2])
        d["podcast"] = note["name"] if note else ""
        d["suggestions"] = sugg.get(r["id"], [])
        out.append(d)
    return {
        "suggested": [d for d in out if d["suggestions"]],
        "listed": [d for d in out if not d["suggestions"] and d["listed"] != 0],
        "unlisted": [d for d in out if not d["suggestions"] and d["listed"] == 0],
        "pending": sum(len(d["suggestions"]) for d in out),
    }


def bid_review(conn):
    """Suspected, confirmed and rejected takeover bids, with prices and what the podcasts said."""
    from app.bids import bid_talk
    out = {"suspected": [], "confirmed": [], "rejected": []}
    if not columns(conn, "bids"):
        return out
    rows = [dict(r) for r in conn.execute("""SELECT b.*, c.name, c.yahoo_symbol FROM bids b
        JOIN companies c ON c.id = b.company_id ORDER BY b.bid_day DESC, c.name""")]
    book = PriceBook(conn, {r["yahoo_symbol"] for r in rows})
    for r in rows:
        sym = r["symbol"] = r["yahoo_symbol"] if r["yahoo_symbol"] != NO_SYMBOL else None
        day, after = book.on_or_after(sym, r["bid_day"])
        prev, before = book.on_or_before(sym, _plus(day, -1)) if day else (None, None)
        last, latest = book.latest(sym)
        r.update(before=before, before_label=sv_date(prev), after=after, after_label=sv_date(day),
                 jump=after / before - 1 if after and before else None, latest=latest, latest_label=sv_date(last))
        r["talk"], r["n_before"], r["n_after"] = [], 0, 0
        for m in conn.execute("""SELECT e.published_at, p.name AS podcast, m.notes_json, m.importance
                FROM episode_company_mentions m JOIN episodes e ON e.id = m.episode_id
                JOIN podcasts p ON p.id = e.podcast_id WHERE m.company_id = ? ORDER BY e.published_at""",
                              (r["company_id"],)):
            start = entry_day(m["published_at"], sym or "")
            if (m["importance"] or 2) >= 2:
                r["n_after" if start >= r["bid_day"] else "n_before"] += 1
            text = bid_talk(m["notes_json"])
            if text and len(r["talk"]) < 3 and start >= _plus(r["bid_day"], -10):
                r["talk"].append({"podcast": m["podcast"], "date_label": sv_date(m["published_at"]),
                                  "text": " ".join(text[:2])})
        out[r["status"]].append(r)
    # the ones checked against a source first, the unlikely ones last
    out["suspected"].sort(key=lambda r: {"Kontrollerat bud": 0, "Troligen inget bud": 2}.get(
        (r["note"] or "").split(":")[0], 1))
    return out


# ---------------------------------------------------------------- weekly briefs

def weekly_briefs(conn):
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "weekly_briefs" not in have:
        return []
    return [dict(r) for r in conn.execute(
        "SELECT week, episode_count, created_at FROM weekly_briefs ORDER BY week DESC")]


def weekly_brief(conn, week):
    r = conn.execute("SELECT * FROM weekly_briefs WHERE week = ?", (week,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["brief"] = loads(d["brief_json"], {}) or {}
    names = {}
    for item in d["brief"].get("companies") or []:
        n = item.get("name")
        if n:
            row = conn.execute("SELECT id FROM companies WHERE name = ? COLLATE NOCASE OR aliases_json LIKE ?",
                               (n, f'%"{n}"%')).fetchone()
            names[n] = row["id"] if row else None
    d["company_ids"] = names
    return d


# ---------------------------------------------------------------- playlist

def playlist(conn, company_id, project_root, audio_url_for):
    """Every discussion of a company as (audio, start, end), oldest first.

    A discussion ends where the next company in that episode starts (max 10 min).
    """
    rows = conn.execute("""
        SELECT m.episode_id, m.first_mention_at, e.title, e.published_at, pd.name AS podcast,
               e.duration_seconds
        FROM episode_company_mentions m JOIN episodes e ON e.id = m.episode_id
        JOIN podcasts pd ON pd.id = e.podcast_id
        WHERE m.company_id = ? ORDER BY e.published_at""", (company_id,)).fetchall()
    out = []
    for r in rows:
        start = ts_seconds(r["first_mention_at"])
        if start is None:
            continue
        local, remote = audio_source(conn, r["episode_id"], project_root)
        src = audio_url_for(r["episode_id"]) if local else remote
        if not src:
            continue
        later = sorted(s for s in (ts_seconds(x[0]) for x in conn.execute(
            "SELECT first_mention_at FROM episode_company_mentions WHERE episode_id = ?", (r["episode_id"],)))
            if s is not None and s > start + 20)
        end = min(later[0] if later else start + 300, start + 600)
        if r["duration_seconds"]:
            end = min(end, r["duration_seconds"])
        out.append({"src": src, "start": start, "end": end, "ts": fmt_ts(start),
                    "label": f"{r['podcast']} · {sv_date(r['published_at'])}", "title": r["title"]})
    return out
