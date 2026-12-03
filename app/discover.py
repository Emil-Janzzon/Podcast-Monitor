"""Discover episodes for all configured feeds and insert new ones into the DB."""
from .db import SessionLocal, init_db, Podcast, Episode
from .rss import parse_feed
from .config import FEEDS


def discover_all():
    init_db()
    db = SessionLocal()
    new_count = 0
    try:
        for name, rss_url in FEEDS:
            podcast = db.query(Podcast).filter_by(rss_url=rss_url).first()
            if not podcast:
                podcast = Podcast(name=name, rss_url=rss_url)
                db.add(podcast)
                db.commit()
                db.refresh(podcast)

            try:
                items = parse_feed(rss_url)
            except Exception as e:
                print(f"[discover] failed to parse feed for {name}: {e}")
                continue

            for item in items:
                if not item["guid"]:
                    continue
                exists = (
                    db.query(Episode)
                    .filter_by(podcast_id=podcast.id, guid=item["guid"])
                    .first()
                )
                if exists:
                    # episodes found before show notes were stored get them now
                    if not exists.description and item.get("description"):
                        exists.description = item["description"]
                    continue
                ep = Episode(
                    podcast_id=podcast.id,
                    guid=item["guid"],
                    title=item["title"],
                    published_at=item["published_at"],
                    audio_url=item["audio_url"],
                    description=item.get("description"),
                    status="discovered",
                )
                db.add(ep)
                new_count += 1
            db.commit()
    finally:
        db.close()
    print(f"[discover] inserted {new_count} new episodes")
    return new_count


if __name__ == "__main__":
    discover_all()
