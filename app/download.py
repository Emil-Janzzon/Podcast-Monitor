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


def apply_cutoff(db, days=None):
    """Mark episodes older than `days` (default BACKFILL_DAYS) as skipped (and un-skip if the window grew)."""
    days = BACKFILL_DAYS if days is None else days
    if days <= 0:
        db.query(Episode).filter(Episode.status == "skipped").update({Episode.status: "discovered"})
        db.commit()
        return
    cutoff = datetime.utcnow() - timedelta(days=days)
    n_skip = (db.query(Episode)
              .filter(Episode.status == "discovered", Episode.published_at < cutoff)
              .update({Episode.status: "skipped"}, synchronize_session=False))
    db.query(Episode).filter(Episode.status == "skipped", Episode.published_at >= cutoff) \
        .update({Episode.status: "discovered"}, synchronize_session=False)
    db.commit()
    if n_skip:
        print(f"[download] skipped {n_skip} episodes older than {days} days "
              f"(set BACKFILL_DAYS in .env or use --days to change)")


def download_pending(limit=None, days=None):
    init_db()
    os.makedirs(AUDIO_DIR, exist_ok=True)
    db = SessionLocal()
    try:
        apply_cutoff(db, days)
        q = (db.query(Episode)
             .filter(Episode.status == "discovered")
             .order_by(Episode.published_at.desc()))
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
