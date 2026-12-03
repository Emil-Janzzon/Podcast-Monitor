"""Small maintenance commands.

  python -m app.manage status              counts per status + latest errors
  python -m app.manage retry-errors        put failed episodes back in the queue
  python -m app.manage redo-transcripts    re-transcribe everything (e.g. after switching model)
  python -m app.manage redo-extraction     re-run DeepSeek on all transcribed episodes
"""
import argparse
from sqlalchemy import func
from .db import SessionLocal, init_db, Episode, Transcript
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


if __name__ == "__main__":
    init_db()
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "retry-errors", "redo-transcripts", "redo-extraction"])
    a = ap.parse_args()
    if a.cmd == "status":
        status()
    elif a.cmd == "retry-errors":
        print(f"{retry_errors()} episodes re-queued")
    elif a.cmd == "redo-transcripts":
        print(f"{reset_to(['transcribed', 'done'], 'downloaded')} episodes queued for transcription")
    elif a.cmd == "redo-extraction":
        print(f"{reset_to(['done'], 'transcribed')} episodes queued for extraction")
