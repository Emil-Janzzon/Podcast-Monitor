"""Small maintenance commands.

  python -m app.manage status              counts per status + latest errors
  python -m app.manage retry-errors        put failed episodes back in the queue
  python -m app.manage redo-transcripts    re-transcribe everything (e.g. after switching model)
  python -m app.manage redo-extraction     re-run DeepSeek on all transcribed episodes
  python -m app.manage check               scan every episode: audio there, transcript covers
                                           the whole episode, analysis saved
"""
import argparse
from sqlalchemy import func
from .db import SessionLocal, init_db, Episode, Transcript, Podcast, EpisodeSummary
from .config import project_path


def stage_for(db, ep):
    """Decide which stage a failed episode should restart from."""
    if db.query(Transcript.id).filter_by(episode_id=ep.id).first():
        return "transcribed"
    audio = project_path(ep.audio_path)
    if audio and audio.exists():
        return "downloaded"
    return "discovered"


def retry_errors(db=None):
    own = db is None
    if own:
        init_db()
    db = db or SessionLocal()
    try:
        n = 0
        for ep in db.query(Episode).filter(Episode.status == "error").all():
            ep.status = stage_for(db, ep)
            ep.error_message = None
            n += 1
        db.commit()
        return n
    finally:
        if own:
            db.close()


def reset_to(status_from, status_to):
    db = SessionLocal()
    try:
        n = db.query(Episode).filter(Episode.status.in_(status_from)).update(
            {Episode.status: status_to}, synchronize_session=False)
        db.commit()
        return n
    finally:
        db.close()


def status():
    db = SessionLocal()
    try:
        for st, n in db.query(Episode.status, func.count()).group_by(Episode.status).all():
            print(f"{st:12s} {n}")
        errs = db.query(Episode).filter(Episode.status == "error").limit(15).all()
        if errs:
            print("\nErrors:")
            for e in errs:
                print(f"  #{e.id} {e.title[:50]!r}: {e.error_message}")
    finally:
        db.close()


def audio_length(path):
    """Length of an audio file in seconds, as the file itself reports it (None if unknown)."""
    try:
        import av
        with av.open(str(path)) as c:
            return (c.duration or 0) / 1e6 or None
    except Exception:
        return None


def check():
    """Go through every episode that has got past discovery and report anything that looks
    wrong: missing audio, a transcript that stops early, a missing analysis."""
    import json
    db = SessionLocal()
    try:
        names = {p.id: p.name for p in db.query(Podcast)}
        eps = (db.query(Episode)
               .filter(Episode.status.in_(["downloaded", "transcribed", "done", "error"]))
               .order_by(Episode.podcast_id, Episode.published_at).all())
        transcripts = {t.episode_id: t for t in db.query(Transcript)}
        summaries = {s.episode_id: s for s in db.query(EpisodeSummary)}
        per_podcast, problems = {}, []
        redo_t, redo_x = [], []

        for ep in eps:
            row = per_podcast.setdefault(ep.podcast_id, {"done": 0, "waiting": 0, "error": 0, "problem": 0})
            issues = []
            audio = project_path(ep.audio_path)
            has_audio = bool(audio and audio.exists() and audio.stat().st_size > 0)

            if ep.status == "error":
                row["error"] += 1
                problems.append((ep, [f"failed: {ep.error_message or 'no message'}"]))
                continue
            if ep.status == "downloaded" and not has_audio:
                issues.append("audio file is missing")

            if ep.status in ("transcribed", "done"):
                t = transcripts.get(ep.id)
                if not t or not (t.raw_text or "").strip():
                    issues.append("no transcript")
                    redo_t.append(ep.id)
                else:
                    segs = json.loads(t.segments_json or "[]")
                    end = max((x.get("end", 0) for x in segs), default=0)
                    length = (audio_length(audio) if has_audio else None) or ep.duration_seconds
                    if length and length > 120 and end < 0.85 * length:
                        issues.append(f"transcript stops at {end/60:.0f} of {length/60:.0f} min")
                        redo_t.append(ep.id)
                    words = len(t.raw_text.split())
                    if end > 600 and words / (end / 60) < 40:
                        issues.append(f"very little text ({words} words in {end/60:.0f} min)")
                        redo_t.append(ep.id)

            if ep.status == "done":
                sm = summaries.get(ep.id)
                ok = False
                if sm:
                    try:
                        json.loads(sm.analysis_json or "{}")
                        ok = True
                    except ValueError:
                        pass
                if not ok:
                    issues.append("analysis missing or unreadable")
                    if ep.id not in redo_t:
                        redo_x.append(ep.id)

            if issues:
                row["problem"] += 1
                problems.append((ep, issues))
            elif ep.status == "done":
                row["done"] += 1
            else:
                row["waiting"] += 1

        queued = dict(db.query(Episode.podcast_id, func.count())
                      .filter(Episode.status == "discovered").group_by(Episode.podcast_id).all())
        print(f"{'Podcast':34} {'OK':>5} {'waiting':>8} {'queued':>7} {'failed':>7} {'problem':>8}")
        for pid in sorted(set(per_podcast) | set(queued), key=lambda i: names.get(i, "")):
            r = per_podcast.get(pid, {"done": 0, "waiting": 0, "error": 0, "problem": 0})
            print(f"{names.get(pid, pid)[:34]:34} {r['done']:5} {r['waiting']:8} {queued.get(pid, 0):7} "
                  f"{r['error']:7} {r['problem']:8}")
        print("\nOK = transcribed over its whole length and analysed. waiting = downloaded or "
              "transcribed, the next run continues. queued = not downloaded yet.")

        if not problems:
            print("\nNo problems found.")
            return
        print(f"\n{len(problems)} episode(s) need a look:")
        for ep, issues in problems:
            print(f"  #{ep.id:<5} {names.get(ep.podcast_id, '')[:18]:18} {str(ep.published_at)[:10]}  "
                  f"{ep.title[:45]!r}: {'; '.join(issues)}")
        if any(ep.status == "error" for ep, _ in problems):
            print("\nFailed episodes: python -m app.manage retry-errors, then run the backfill again.")
        if redo_t:
            ids = " ".join(map(str, sorted(set(redo_t))))
            print(f"\nRedo the transcription and analysis:\n  python -m app.transcribe_local --episode {ids}"
                  f"\n  python -m app.extract --episode {ids}")
        if redo_x:
            print(f"\nRedo only the analysis:\n  python -m app.extract --episode {' '.join(map(str, redo_x))}")
    finally:
        db.close()


if __name__ == "__main__":
    init_db()
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "check", "retry-errors", "redo-transcripts", "redo-extraction"])
    a = ap.parse_args()
    if a.cmd == "status":
        status()
    elif a.cmd == "check":
        check()
    elif a.cmd == "retry-errors":
        print(f"{retry_errors()} episodes re-queued")
    elif a.cmd == "redo-transcripts":
        print(f"{reset_to(['transcribed', 'done'], 'downloaded')} episodes queued for transcription")
    elif a.cmd == "redo-extraction":
        print(f"{reset_to(['done'], 'transcribed')} episodes queued for extraction")
