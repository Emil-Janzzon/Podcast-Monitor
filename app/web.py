"""Local website for browsing the podcast database.

Start:  python -m app.web          (or double-click start_gui.bat)
Opens:  http://127.0.0.1:8050
"""
import hashlib
import os
import sys
import threading
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, abort, g, redirect, render_template, request, send_file, url_for  # noqa: E402
from app.config import DB_FILE  # noqa: E402
from app import webdata as wd  # noqa: E402

app = Flask(__name__, template_folder="templates", static_folder="static")
PERIODS = [(7, "7 dagar"), (14, "14 dagar"), (30, "30 dagar"), (90, "90 dagar"), (365, "12 mån"), (0, "Allt")]
TRACK_PERIODS = [(7, "Senaste 7 dagarna"), (14, "Senaste 14 dagarna"), (30, "Senaste 30 dagarna"),
                 (90, "Senaste 3 månaderna"), (182, "Senaste 6 månaderna"), (365, "Senaste 12 månaderna"), (0, "Allt")]
AVATAR_COLORS = ["#c96f4a", "#6b8f5e", "#5b78a8", "#a0794b", "#8a6aa8", "#4f9a8c", "#b0596a", "#7d8b3c"]


# ---------------------------------------------------------------- plumbing

def db():
    if "db" not in g:
        if not DB_FILE or not Path(DB_FILE).exists():
            abort(503, f"Ingen databas hittades på {DB_FILE}. Kör först: python -m app.backfill")
        g.db = wd.connect(DB_FILE)
        if not wd.has_tables(g.db):
            abort(503, "Databasen är tom. Kör först: python -m app.backfill")
    return g.db


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _int(name, default=None):
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@app.template_filter("highlight")
def highlight(text, q):
    import re
    from markupsafe import Markup, escape
    if not q:
        return escape(text)
    pat = re.compile(re.escape(str(escape(q))), re.IGNORECASE)
    return Markup(pat.sub(lambda m: f"<mark>{m.group(0)}</mark>", str(escape(text))))


@app.template_filter("price")
def price_format(v):
    return "–" if v is None else f"{v:.4f}" if v < 1 else f"{v:.2f}"


@app.context_processor
def helpers():
    def avatar(name):
        h = int(hashlib.md5((name or "?").encode()).hexdigest(), 16)
        return AVATAR_COLORS[h % len(AVATAR_COLORS)]

    def url_with(**kw):
        args = request.args.to_dict()
        args.update({k: v for k, v in kw.items()})
        args = {k: v for k, v in args.items() if v not in (None, "")}
        return url_for(request.endpoint, **(request.view_args or {}), **args)

    def pct(v, signed=True):
        return "–" if v is None else (f"{v * 100:+.1f} %" if signed else f"{v * 100:.0f} %")

    return dict(avatar=avatar, url_with=url_with, pct=pct, CONV=wd.CONV_LABEL,
                SENT=wd.SENT_LABEL, ACTION=wd.ACTION_LABEL, SHORT_LABEL=wd.SHORT_LABEL,
                TYPE=wd.TYPE_LABEL, PERIODS=PERIODS, nav=request.endpoint)


@app.errorhandler(503)
def no_db(e):
    return render_template("message.html", title="Ingen data än", message=e.description), 503


@app.errorhandler(404)
def not_found(_e):
    return render_template("message.html", title="Hittades inte", message="Sidan finns inte."), 404


# ---------------------------------------------------------------- pages

@app.route("/")
def home():
    days = _int("days", 30)
    tdays = _int("tdays", 7)
    if tdays not in (7, 14, 30):
        tdays = 7
    pid = _int("podcast")
    return render_template(
        "home.html",
        days=days, podcast=pid, podcasts=wd.podcasts(db()),
        stats=wd.stats(db(), days or None),
        top=wd.top_companies(db(), days or None, pid, limit=10),
        latest=wd.top_companies(db(), days or None, pid, sort="latest", limit=8),
        episodes=wd.episodes(db(), podcast_id=pid, limit=6),
        trend=wd.trending(db(), tdays),
        tdays=tdays,
        briefs=wd.weekly_briefs(db())[:1],
    )


@app.route("/avsnitt")
def episode_list():
    pid, etype, q = _int("podcast"), request.args.get("typ") or None, request.args.get("q") or None
    page = max(1, _int("sida", 1))
    eps = wd.episodes(db(), podcast_id=pid, etype=etype, q=q, limit=25, offset=(page - 1) * 25)
    return render_template("episodes.html", episodes=eps, podcasts=wd.podcasts(db()), podcast=pid,
                           etype=etype, q=q or "", page=page)


@app.route("/avsnitt/<int:episode_id>")
def episode_page(episode_id):
    data = wd.episode(db(), episode_id)
    if not data:
        abort(404)
    local, remote = wd.audio_source(db(), episode_id, str(ROOT))
    audio = url_for("audio", episode_id=episode_id) if local else remote
    return render_template("episode.html", d=data, e=data["episode"], audio=audio)


@app.route("/bolag")
def company_list():
    days = _int("days", 0)
    rows = wd.top_companies(db(), days or None, _int("podcast"), listed_only=request.args.get("noterade") == "1",
                            sentiment=request.args.get("sentiment") or None, q=request.args.get("q") or None,
                            sort=request.args.get("sort", "episodes"))
    return render_template("companies.html", rows=rows, days=days, podcasts=wd.podcasts(db()),
                           podcast=_int("podcast"), q=request.args.get("q", ""),
                           sentiment=request.args.get("sentiment", ""), listed=request.args.get("noterade") == "1",
                           sort=request.args.get("sort", "episodes"))


@app.route("/bolag/<int:company_id>")
def company_page(company_id):
    data = wd.company(db(), company_id)
    if not data:
        abort(404)
    returns = {c["episode_id"]: c for c in wd.calls(db(), company_id=company_id, min_importance=0)}
    plist = wd.playlist(db(), company_id, str(ROOT), lambda eid: url_for("audio", episode_id=eid))
    return render_template("company.html", d=data, c=data["company"], returns=returns,
                           price=wd.company_price(db(), data["company"]), playlist=plist,
                           hist=wd.opinion_history(db(), data["company"], data["mentions"]))


@app.route("/bolag/dubletter", methods=["GET", "POST"])
def duplicates():
    from app.db import SessionLocal, Company
    from app.companies import duplicate_groups, merge
    s = SessionLocal()
    try:
        msg = None
        if request.method == "POST":
            keep, drop = _form_int("keep"), _form_int("drop")
            if request.form.get("all"):
                from app.companies import dedupe
                msg = f"{dedupe(s)} dubletter sammanslagna."
            elif keep and drop and keep != drop:
                k, d = s.get(Company, keep), s.get(Company, drop)
                if k and d:
                    merge(s, k, d)
                    s.commit()
                    msg = f"{d.name} slogs ihop med {k.name}."
            return redirect(url_for("duplicates", msg=msg))
        groups = [[{"id": c.id, "name": c.name, "ticker": c.ticker, "exchange": c.exchange} for c in g]
                  for g in duplicate_groups(s)]
        everything = [{"id": c.id, "name": c.name, "ticker": c.ticker}
                      for c in s.query(Company).order_by(Company.name).all()]
    finally:
        s.close()
    return render_template("duplicates.html", groups=groups, companies=everything, msg=request.args.get("msg"))


@app.route("/bolag/symboler", methods=["GET", "POST"])
def symbols():
    """Share price symbols: suggestions to accept or reject, and companies still missing one."""
    from sqlalchemy.exc import IntegrityError
    from app import universe
    from app.db import SessionLocal
    from app.prices import apply_symbol, update_prices
    s = SessionLocal()
    try:
        if request.method == "POST":
            act, msg, fetch, ok = request.form.get("action"), None, None, 1
            try:
                if act == "accept":
                    msg, fetch = universe.accept(s, _form_int("sid"), rename=bool(request.form.get("rename")))
                elif act == "reject":
                    universe.reject(s, _form_int("sid"))
                elif act == "unlisted":
                    universe.mark_unlisted(s, _form_int("cid"))
                    msg = "Markerat som onoterat."
                elif act == "set":
                    from app.db import Company
                    sym = (request.form.get("symbol") or "").strip().upper()
                    c = s.get(Company, _form_int("cid"))
                    if not c:
                        raise ValueError("Bolaget finns inte längre. Ladda om sidan.")
                    if sym:
                        msg, kept = apply_symbol(s, c, sym, (request.form.get("name") or "").strip() or None)
                        fetch = kept.yahoo_symbol
                s.commit()
            except ValueError as e:
                s.rollback()
                msg, fetch, ok = str(e), None, 0
            except IntegrityError:
                s.rollback()
                msg, fetch, ok = "Det gick inte att spara: namnet används redan av ett annat bolag. Inget är ändrat.", None, 0
            s.close()
            if fetch:
                update_prices(verbose=False, only={fetch})
            return redirect(url_for("symbols", msg=msg, ok=ok))
    finally:
        s.close()
    return render_template("symbols.html", d=wd.symbol_review(db()), msg=request.args.get("msg"),
                           ok=_int("ok", 1))


@app.route("/bolag/bud", methods=["GET", "POST"])
def bids():
    """Takeover bids: suspected ones to confirm or reject, and bids added by hand."""
    from app.bids import save_bid
    from app.db import SessionLocal, Bid, Company
    s = SessionLocal()
    try:
        if request.method == "POST":
            act, msg, ok = request.form.get("action"), None, 1
            bid = s.get(Bid, _form_int("bid")) if _form_int("bid") else None
            values = {k: request.form.get(k) for k in ("day", "end", "price", "source")}
            try:
                if act == "add":
                    b = save_bid(s, company_id=_form_int("company"), status="confirmed", **values)
                    msg = f"Bud på {s.get(Company, b.company_id).name} {b.bid_day} är inlagt."
                elif bid and act in ("confirm", "save"):
                    save_bid(s, bid, status="confirmed" if act == "confirm" else None, **values)
                    msg = f"Budet på {s.get(Company, bid.company_id).name} är {'bekräftat' if act == 'confirm' else 'ändrat'}."
                elif bid and act in ("reject", "undo"):
                    bid.status = "rejected" if act == "reject" else "suspected"
                    msg = "Avvisat. Det föreslås inte igen." if act == "reject" else "Ångrat. Budet ligger bland de misstänkta igen."
                s.commit()
            except ValueError as e:
                s.rollback()
                msg, ok = str(e), 0
            return redirect(url_for("bids", msg=msg, ok=ok))
        everything = [{"id": c.id, "name": c.name, "ticker": c.ticker}
                      for c in s.query(Company).order_by(Company.name).all()]
    finally:
        s.close()
    return render_template("bids.html", d=wd.bid_review(db()), companies=everything,
                           msg=request.args.get("msg"), ok=_int("ok", 1))


def _form_int(name):
    try:
        return int(request.form.get(name))
    except (TypeError, ValueError):
        return None


@app.route("/track")
def track():
    days = _int("days", 0)          # how old the opinions may be
    if days not in dict(TRACK_PERIODS):
        days = 0
    conv = _int("conv")
    if conv not in (5, 4, 3):       # only positive opinions are scored
        conv = None
    horizon = _int("horizon", 0)    # how long after each opinion to measure, 0 = until today
    if horizon not in wd.HORIZONS:
        horizon = 0
    index = request.args.get("index")
    if index not in wd.INDICES:
        index = None                # automatic
    data = wd.track_record(db(), days or None, _int("podcast"), conv, horizon, index)
    return render_template("track.html", d=data, days=days, conviction=conv, podcast=_int("podcast"),
                           horizon=horizon, HORIZONS=wd.HORIZONS, TRACK_PERIODS=TRACK_PERIODS, index=index, INDICES=wd.INDICES,
                           podcasts=wd.podcasts(db()), CONV=wd.CONV_LABEL)


@app.route("/trendar")
def trends():
    days = _int("days", 7)
    if days not in (7, 14, 30):
        days = 7
    pid = _int("podcast")
    sort = request.args.get("sort", "talked")
    return render_template("trends.html", t=wd.trends(db(), days, podcast_id=pid, sort=sort), days=days,
                           podcast=pid, podcasts=wd.podcasts(db()))


@app.route("/vecka")
def weeks():
    briefs = wd.weekly_briefs(db())
    if briefs:
        return redirect(url_for("week_page", week=briefs[0]["week"]))
    return render_template("message.html", title="Inga veckobrev än",
                           message="Veckobrev skapas automatiskt efter analysen. Kör: python -m app.weekly")


@app.route("/vecka/<week>")
def week_page(week):
    d = wd.weekly_brief(db(), week)
    if not d:
        abort(404)
    return render_template("week.html", d=d, b=d["brief"], briefs=wd.weekly_briefs(db()), week=week)


@app.route("/sok")
def search():
    q = request.args.get("q", "").strip()
    return render_template("search.html", q=q, results=wd.search(db(), q, _int("podcast")) if q else [],
                           podcasts=wd.podcasts(db()), podcast=_int("podcast"))


@app.route("/status", methods=["GET", "POST"])
def status():
    if request.method == "POST":
        n = wd.retry_errors(db(), str(ROOT))
        return redirect(url_for("status", requeued=n))
    return render_template("status.html", s=wd.pipeline_status(db()), stats=wd.stats(db()),
                           requeued=request.args.get("requeued"))


@app.route("/audio/<int:episode_id>")
def audio(episode_id):
    local, _ = wd.audio_source(db(), episode_id, str(ROOT))
    if not local:
        abort(404)
    return send_file(local, conditional=True)  # supports seeking (range requests)


def main():
    from app.db import init_db
    init_db()  # adds new columns/tables to an older database
    port = int(os.getenv("WEB_PORT", "8050"))
    url = f"http://127.0.0.1:{port}"
    print(f"Podcast Monitor körs på {url}  (stäng med Ctrl+C)")
    if os.getenv("NO_BROWSER") != "1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
