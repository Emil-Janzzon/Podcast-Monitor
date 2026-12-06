"""One-off backfill script: run discover + download + transcribe + extract
in bounded batches, so you can safely re-run it and resume where it left off.
Intended to be run manually once for the historical (e.g. last 12 months) backlog.
"""
import argparse
from .discover import discover_all
from .download import download_pending
from .transcribe_local import transcribe_pending
from .extract import extract_pending
from .manage import retry_errors
from .pipeline import run_extras
from .db import SessionLocal, Podcast


def pick_podcasts(wanted):
    """Podcast ids from names (part of the name is enough, case doesn't matter) or ids."""
    db = SessionLocal()
    try:
        podcasts = db.query(Podcast).order_by(Podcast.name).all()
        ids = []
        for w in wanted:
            hits = [p for p in podcasts if str(p.id) == w or w.lower() in p.name.lower()]
            if len(hits) != 1:
                names = "\n  ".join(f"{p.id:3}  {p.name}" for p in podcasts)
                why = "matches no podcast" if not hits else "matches several podcasts"
                raise SystemExit(f"--podcast {w!r} {why}. Use a name or an id:\n  {names}")
            ids.append(hits[0].id)
        return ids
    finally:
        db.close()


def preview(days, podcast_ids):
    """What a run would fetch, per podcast, without changing anything."""
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from .config import BACKFILL_DAYS
    from .db import Episode
    days = BACKFILL_DAYS if days is None else days
    cutoff = datetime.utcnow() - timedelta(days=days) if days > 0 else None
    db = SessionLocal()
    try:
        q = db.query(Podcast)
        if podcast_ids:
            q = q.filter(Podcast.id.in_(podcast_ids))
        window = f"the last {days} days" if cutoff else "all episodes in the feed"
        print(f"Episodes to process ({window}):")
        total = 0
        for p in q.order_by(Podcast.name):
            eq = db.query(Episode).filter(Episode.podcast_id == p.id,
                                          Episode.status.in_(["discovered", "skipped"]))
            if cutoff:
                eq = eq.filter(Episode.published_at >= cutoff)
            todo = eq.count() + db.query(Episode).filter(
                Episode.podcast_id == p.id, Episode.status.in_(["downloaded", "transcribed"])).count()
            done = db.query(Episode).filter_by(podcast_id=p.id, status="done").count()
            oldest = db.query(func.min(Episode.published_at)).filter(Episode.podcast_id == p.id).scalar()
            total += todo
            print(f"  {p.name:34} {todo:4} to do   ({done} done, feed goes back to {str(oldest)[:10]})")
        hours = total * 1.0
        print(f"  {'total':34} {total:4}   ~{hours:.0f} h of audio, roughly {hours / 25:.1f} h on the GPU "
              f"and ${total * 0.005:.2f} for the analysis")
    finally:
        db.close()


def stages(podcast_ids):
    """How many episodes wait at each stage: (to download, to transcribe, to analyse)."""
    from .db import Episode
    db = SessionLocal()
    try:
        counts = []
        for status in ("discovered", "downloaded", "transcribed"):
            q = db.query(Episode).filter(Episode.status == status)
            if podcast_ids:
                q = q.filter(Episode.podcast_id.in_(podcast_ids))
            counts.append(q.count())
        return tuple(counts)
    finally:
        db.close()


def pending(podcast_ids):
    """Episodes still to download, transcribe or analyse (within the current window)."""
    return sum(stages(podcast_ids))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=10,
                         help="How many episodes to process per stage per run")
    parser.add_argument("--retry-errors", action="store_true",
                        help="Re-queue previously failed episodes first")
    parser.add_argument("--days", type=int, default=None,
                        help="Look back N days this run (overrides BACKFILL_DAYS in .env; 0 = everything)")
    parser.add_argument("--podcast", action="append", metavar="NAME",
                        help="Only these podcasts (repeatable; part of the name or its id). "
                             "With --days, only these look further back, e.g. --podcast \"Market Makers\" --days 0")
    parser.add_argument("--dry-run", action="store_true",
                        help="Only show how many episodes a run would process, per podcast")
    parser.add_argument("--all", action="store_true",
                        help="Keep running batch after batch until every episode is done")
    parser.add_argument("--now", action="store_true",
                        help="Run DeepSeek even during its peak (double price) hours")
    args = parser.parse_args()

    if args.retry_errors:
        print(f"=== Re-queued {retry_errors()} failed episodes ===")

    print("=== Backfill: discover ===")
    discover_all()
    ids = pick_podcasts(args.podcast) if args.podcast else None
    if args.dry_run:
        preview(args.days, ids)
        return

    batch, before = 0, None
    while True:
        batch += 1
        label = f" {batch}" if args.all else ""
        print(f"=== Backfill{label}: download batch ===")
        download_pending(limit=args.batch_size, days=args.days, podcast_ids=ids)

        print(f"=== Backfill{label}: transcribe batch (local) ===")
        transcribe_pending(limit=args.batch_size, podcast_ids=ids)

        print(f"=== Backfill{label}: extract batch ===")
        extract_pending(limit=args.batch_size, force_now=args.now, podcast_ids=ids)

        if not args.all:
            break
        now = stages(ids)
        left = sum(now)
        if left == 0:
            print("=== All episodes done ===")
            break
        if now == before:
            # nothing moved: DeepSeek's peak hours (use --now) or only failing episodes left
            print(f"=== Stopping: {left} episode(s) left but nothing changed in the last batch "
                  f"(DeepSeek peak hours? add --now, or see python -m app.manage status) ===")
            break
        print(f"=== {left} episode(s) left: {now[0]} to download, {now[1]} to transcribe, "
              f"{now[2]} to analyse ===")
        before = now

    run_extras(force_now=args.now)

    if not args.all:
        left = pending(ids)
        if left:
            print(f"Backfill batch complete, {left} episode(s) left. Run it again, "
                  f"or add --all to keep going until everything is done.")
        else:
            print("Backfill complete - nothing left to do.")


if __name__ == "__main__":
    main()
