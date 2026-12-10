"""Weekly brief: one DeepSeek summary of a whole week across all podcasts.

  python -m app.weekly                 brief for this week and last week (if anything new)
  python -m app.weekly --week 2026-W49 one specific ISO week
  python -m app.weekly --force         regenerate even if nothing changed
  python -m app.weekly --now           run even during DeepSeek peak hours

It only reads the per-episode analyses already in the database (not the
transcripts), so a brief costs about a cent. The pipeline runs it after the
extraction step and only regenerates a week when new episodes for it are done.
"""
import argparse
import json
from datetime import date, datetime, timedelta

from .config import DEEPSEEK_MODEL, DEEPSEEK_THINKING, EXTRACT_OFFPEAK_ONLY
from .db import (SessionLocal, init_db, Episode, Podcast, EpisodeSummary, EpisodeCompanyMention,
                 Company, WeeklyBrief)
from .extract import client, is_peak, parse_json_loose, _usage, to_conviction

SYSTEM_PROMPT = """Du skriver ett veckobrev åt en svensk privatinvesterare som följer många finanspoddar
men inte hinner lyssna på allt. Du får strukturerade sammanfattningar av veckans avsnitt
(podd, titel, sammanfattning och vad som sades om varje bolag, med övertygelse 1-5 där
1 = mycket negativ, 3 = neutral, 5 = stark köpvilja).

Svara ENDAST med giltig JSON enligt schemat. Svenska, sakligt, konkret, inga utfyllnadsord.
Återge bara det som står i underlaget – hitta aldrig på åsikter, affärer eller siffror.

{
  "headline": "en mening som fångar veckan",
  "overview": "2 korta stycken (separera med \\n\\n) om vad poddarna pratade om",
  "themes": [{"title": "kort rubrik", "text": "1-2 meningar, vilka poddar"}],
  "companies": [{"name": "bolagsnamn", "podcasts": ["poddar som tog upp det"],
                 "consensus": "positiv | negativ | delad | neutral",
                 "text": "1-3 meningar om vad som sades och om poddarna var överens"}],
  "disagreements": [{"name": "bolag", "text": "vem tyckte vad"}],
  "trades": [{"name": "bolag", "podcast": "podd", "who": "vem eller null",
              "action": "köpt | sålt | äger | blankar", "text": "kort, med kurs/storlek om det sades"}],
  "new_ideas": [{"name": "bolag", "podcast": "podd", "text": "varför det lyftes fram"}],
  "watch": ["saker att bevaka kommande veckor, med datum om det nämndes"]
}

Regler:
- "companies": de 5-10 bolag som diskuterades mest eller med starkast åsikter, viktigast först.
- "disagreements": bara när poddar/personer faktiskt tycker olika om samma bolag.
- "trades": bara affärer som någon i podden säger att de gjort (köpt/sålt/blankar).
- "new_ideas": bolag som lyfts fram som nya case med positiv övertygelse (4-5).
- Tomma listor är okej.
"""

ACTION_SV = {"bought": "köpt", "sold": "sålt", "owns": "äger", "short": "blankar"}


def iso_week(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_range(week):
    y, w = week.split("-W")
    start = date.fromisocalendar(int(y), int(w), 1)
    return start, start + timedelta(days=7)


def _episodes_in(db, week):
    start, end = week_range(week)
    return (db.query(Episode).filter(Episode.status == "done", Episode.published_at >= start,
                                     Episode.published_at < end)
            .order_by(Episode.published_at).all())


def all_weeks(db):
    """Every ISO week that has at least one analysed episode, oldest first."""
    days = db.query(Episode.published_at).filter(Episode.status == "done",
                                                 Episode.published_at.isnot(None)).all()
    return sorted({iso_week(d.date()) for (d,) in days})


def build_input(db, episodes):
    parts = []
    for ep in episodes:
        pod = db.get(Podcast, ep.podcast_id)
        s = db.query(EpisodeSummary).filter_by(episode_id=ep.id).first()
        lines = [f"### {pod.name if pod else '?'} – {ep.title} ({ep.published_at:%Y-%m-%d})"]
        if s:
            lines.append((s.summary_long or "").split("\n\n")[0])
        for m, c in (db.query(EpisodeCompanyMention, Company)
                     .join(Company, Company.id == EpisodeCompanyMention.company_id)
                     .filter(EpisodeCompanyMention.episode_id == ep.id)
                     .order_by(EpisodeCompanyMention.importance.desc()).all()):
            notes = json.loads(m.notes_json or "{}")
            conv = m.conviction or to_conviction(None, m.sentiment)
            bits = [f"- {c.name}{f' ({c.ticker})' if c.ticker else ''}: övertygelse {conv}/5"]
            if m.action and m.action != "none":
                bits.append(f"{ACTION_SV.get(m.action, m.action)}{' av ' + notes['who'] if notes.get('who') else ''}")
            pts = (notes.get("points") or [])[:2] + (notes.get("figures") or [])[:2]
            if (m.importance or 1) >= 2 and pts:
                bits.append("; ".join(pts))
            if (m.importance or 1) >= 2 and notes.get("watch"):
                bits.append("bevaka: " + "; ".join(notes["watch"][:2]))
            lines.append(" | ".join(bits))
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def generate(db, week, force=False):
    episodes = _episodes_in(db, week)
    existing = db.query(WeeklyBrief).filter_by(week=week).first()
    if not episodes:
        return None
    if existing and existing.episode_count == len(episodes) and not force:
        return None
    start, end = week_range(week)
    content = (f"Vecka {week} ({start:%Y-%m-%d} – {end - timedelta(days=1):%Y-%m-%d}), "
               f"{len(episodes)} avsnitt:\n\n" + build_input(db, episodes))
    extra = {} if DEEPSEEK_THINKING else {"thinking": {"type": "disabled"}}
    resp = client().chat.completions.create(
        model=DEEPSEEK_MODEL,
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}],
        response_format={"type": "json_object"}, temperature=0.3, max_tokens=6000, extra_body=extra)
    brief = parse_json_loose(resp.choices[0].message.content)
    brief["_usage"] = _usage(resp)
    brief["_episodes"] = [ep.id for ep in episodes]
    if existing:
        existing.brief_json = json.dumps(brief, ensure_ascii=False)
        existing.episode_count = len(episodes)
        existing.created_at = datetime.utcnow()
    else:
        db.add(WeeklyBrief(week=week, brief_json=json.dumps(brief, ensure_ascii=False),
                           episode_count=len(episodes)))
    db.commit()
    return brief


def update_briefs(weeks=None, force=False, force_now=False, every_week=False):
    """Write briefs for `weeks` (default: last week and this week). `every_week`: every week
    with analysed episodes, e.g. after backfilling older episodes."""
    init_db()
    if EXTRACT_OFFPEAK_ONLY and is_peak() and not force_now:
        print("[weekly] DeepSeek peak hours – skipping, will run on the next off-peak run (--now forces).")
        return
    today = date.today()
    weeks = weeks or [iso_week(today - timedelta(days=7)), iso_week(today)]
    db = SessionLocal()
    try:
        if every_week:
            weeks = all_weeks(db)
            print(f"[weekly] {len(weeks)} week(s) with episodes, {weeks[0]} to {weeks[-1]}"
                  f"{'' if force else ' (unchanged weeks are skipped; --force rewrites them)'}")
        for week in weeks:
            try:
                brief = generate(db, week, force)
            except Exception as e:
                db.rollback()
                print(f"[weekly] {week} failed: {e}")
                continue
            if brief:
                print(f"[weekly] {week}: brief written (~${brief['_usage'].get('est_cost_usd', 0):.4f})")
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write weekly briefs across all podcasts")
    ap.add_argument("--week", nargs="*", help="ISO week(s), e.g. 2026-W49")
    ap.add_argument("--all", action="store_true", help="every week that has analysed episodes")
    ap.add_argument("--force", action="store_true", help="regenerate even if nothing changed")
    ap.add_argument("--now", action="store_true", help="run even during DeepSeek peak hours")
    a = ap.parse_args()
    update_briefs(a.week, a.force, a.now, every_week=a.all)
