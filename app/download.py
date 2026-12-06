"""Download audio for episodes that are discovered but not yet downloaded."""
import os
import re
from urllib.parse import urlparse
import httpx
from tqdm import tqdm
from .db import SessionLocal, init_db, Episode, Podcast
from datetime import datetime, timedelta
from .config import AUDIO_DIR, BACKFILL_DAYS


def _safe_name(text, max_len=80):
    text = re.sub(r"[^\w\-]+", "_", text).strip("_")
    return text[:max_len] or "episode"


def _extension(url):
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    return ext if ext in (".mp3", ".m4a", ".aac", ".ogg", ".wav", ".opus") else ".mp3"


def apply_cutoff(db, days=None, podcast_ids=None, quiet=False):
    """Mark episodes older than `days` (default BACKFILL_DAYS) as skipped (and un-skip if the
    window grew). With `podcast_ids`, only those podcasts' episodes are touched."""
    days = BACKFILL_DAYS if days is None else days

    def scope(q):
        return q.filter(Episode.podcast_id.in_(podcast_ids)) if podcast_ids else q

    if days <= 0:
        scope(db.query(Episode).filter(Episode.status == "skipped")) \
            .update({Episode.status: "discovered"}, synchronize_session=False)
        db.commit()
        return
    cutoff = datetime.utcnow() - timedelta(days=days)
    n_skip = (scope(db.query(Episode).filter(Episode.status == "discovered", Episode.published_at < cutoff))
              .update({Episode.status: "skipped"}, synchronize_session=False))
    scope(db.query(Episode).filter(Episode.status == "skipped", Episode.published_at >= cutoff)) \
        .update({Episode.status: "discovered"}, synchronize_session=False)
    db.commit()
    if n_skip and not podcast_ids and not quiet:
        print(f"[download] skipped {n_skip} episodes older than {days} days "
              f"(set BACKFILL_DAYS in .env or use --days to change)")


def download_pending(limit=None, days=None, podcast_ids=None):
    """Download the newest queued episodes. `days`/`podcast_ids`: look back further for
    just these podcasts, e.g. all of one podcast's episodes (days=0)."""
    init_db()
    os.makedirs(AUDIO_DIR, exist_ok=True)
    db = SessionLocal()
    try:
        if podcast_ids:
            apply_cutoff(db, None, quiet=True)      # everyone else keeps the normal window
        apply_cutoff(db, days, podcast_ids)
        q = (db.query(Episode)
             .filter(Episode.status == "discovered")
             .order_by(Episode.published_at.desc()))
        if podcast_ids:
            q = q.filter(Episode.podcast_id.in_(podcast_ids))
        queued = q.count()
        if queued:
            print(f"[download] {queued} episode(s) waiting{f', downloading {min(limit, queued)} now' if limit else ''}")
        if limit:
            q = q.limit(limit)
        episodes = q.all()

        for ep in tqdm(episodes, desc="Downloading audio"):
            if not ep.audio_url:
                ep.status = "error"
                ep.error_message = "download: feed entry has no audio URL"
                db.commit()
                continue

            podcast = db.get(Podcast, ep.podcast_id)
            folder = os.path.join(AUDIO_DIR, _safe_name(podcast.name))
            os.makedirs(folder, exist_ok=True)
            filepath = os.path.join(folder, _safe_name(f"{ep.id}_{ep.title}") + _extension(ep.audio_url))
            tmp = filepath + ".part"

            try:
                if not (os.path.exists(filepath) and os.path.getsize(filepath) > 0):
                    timeout = httpx.Timeout(60.0, read=120.0)
                    with httpx.stream("GET", ep.audio_url, follow_redirects=True, timeout=timeout,
                                      headers={"User-Agent": "Mozilla/5.0 podcast-monitor"}) as r:
                        r.raise_for_status()
                        with open(tmp, "wb") as f:
                            for chunk in r.iter_bytes(1 << 16):
                                f.write(chunk)
                    os.replace(tmp, filepath)
                ep.audio_path = os.path.abspath(filepath)
                ep.status = "downloaded"
                ep.error_message = None
            except Exception as e:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                ep.status = "error"
                ep.error_message = f"download: {e}"

            db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    download_pending()
