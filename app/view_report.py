"""Print a quick text digest of the latest processed episodes and mentions.
(For browsing, use the GUI instead:  streamlit run app/gui.py)"""
from .db import SessionLocal, init_db, Episode, EpisodeSummary, EpisodeCompanyMention, Company, Podcast


def print_digest(limit=10):
    init_db()
    db = SessionLocal()
    try:
        episodes = (db.query(Episode).filter(Episode.status == "done")
                    .order_by(Episode.published_at.desc()).limit(limit).all())
        if not episodes:
            print("No fully processed episodes yet.")
        for ep in episodes:
            podcast = db.get(Podcast, ep.podcast_id)
            summary = db.query(EpisodeSummary).filter_by(episode_id=ep.id).first()
            mentions = db.query(EpisodeCompanyMention).filter_by(episode_id=ep.id).all()
            print("=" * 70)
            print(f"{podcast.name} — {ep.title}")
            print(f"Published: {ep.published_at}")
            if summary:
                print("\nSummary:")
                print(summary.summary_short)
            print("\nCompanies mentioned:")
            for m in mentions:
                company = db.get(Company, m.company_id)
                print(f"  - {company.name}: {m.sentiment} (confidence={m.confidence})")
            print()
    finally:
        db.close()


if __name__ == "__main__":
    print_digest()
