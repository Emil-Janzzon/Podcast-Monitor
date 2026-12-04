import os
from pathlib import Path
from dotenv import load_dotenv

# Everything is resolved relative to the project folder (the one containing
# app/), so the scripts, Task Scheduler and the GUI all use the SAME database
# and audio files no matter which folder they are started from.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _resolve_db_url(url: str) -> str:
    """Turn a relative sqlite URL (sqlite:///./data/podcast.db) into an absolute one."""
    prefix = "sqlite:///"
    if url.startswith(prefix):
        p = Path(url[len(prefix):])
        if not p.is_absolute():
            p = (PROJECT_ROOT / p).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return prefix + p.as_posix()
    return url


def project_path(path):
    """Resolve a path stored in the DB (older runs stored relative paths)."""
    if not path:
        return None
    p = Path(path)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


DATABASE_URL = _resolve_db_url(os.getenv("DATABASE_URL", "sqlite:///./data/podcast.db"))
DB_FILE = DATABASE_URL[len("sqlite:///"):] if DATABASE_URL.startswith("sqlite:///") else None

# --- DeepSeek -------------------------------------------------------------
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
# "deepseek-flash" = DeepSeek-V4.1-Flash, the current cheap model.
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
# a cap, not a cost: you pay only for tokens actually written. Doubled on cut-off answers.
DEEPSEEK_MAX_TOKENS = int(os.getenv("DEEPSEEK_MAX_TOKENS", "16000"))
DEEPSEEK_MAX_TOKENS_CEILING = int(os.getenv("DEEPSEEK_MAX_TOKENS_CEILING", "64000"))
# Thinking mode is on by default at DeepSeek and burns extra output tokens.
# Summarising does not need it, so it is off unless you set this to true.
DEEPSEEK_THINKING = os.getenv("DEEPSEEK_THINKING", "false").lower() == "true"
# DeepSeek charges half price outside peak hours (peak = 01-04 and 06-10 UTC,
# Mon-Fri). With this on, extraction waits for off-peak and catches up on the
# next scheduled run.
EXTRACT_OFFPEAK_ONLY = os.getenv("EXTRACT_OFFPEAK_ONLY", "true").lower() == "true"
# Cut ads locally before sending (app/ads.py). Off by default: DeepSeek gets the
# raw transcript, ignores ads itself and reports where they were.
AD_PREFILTER = os.getenv("AD_PREFILTER", "false").lower() == "true"

# --- Whisper ---------------------------------------------------------------
# "auto" picks KBLab's Swedish KB-Whisper: large on an NVIDIA GPU, small on CPU
# (small is fast and still beats OpenAI's large-v3 on Swedish).
# Override with e.g. KBLab/kb-whisper-medium if you want more accuracy on CPU.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "auto")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "auto")          # auto / cpu / cuda
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "auto")  # auto / int8 / float16
WHISPER_LANGUAGE = os.getenv("WHISPER_LANGUAGE", "sv")
WHISPER_BEAM_SIZE = os.getenv("WHISPER_BEAM_SIZE", "auto")    # auto = 2 on CPU, 5 on GPU
WHISPER_BATCH_SIZE = os.getenv("WHISPER_BATCH_SIZE", "auto")  # auto = 16 on GPU, off on CPU
WHISPER_CPU_THREADS = int(os.getenv("WHISPER_CPU_THREADS", str(os.cpu_count() or 4)))

# Only download/process episodes published in the last N days (0 = everything).
# Older episodes stay in the database marked "skipped"; raise this later to include them.
BACKFILL_DAYS = int(os.getenv("BACKFILL_DAYS", "365"))

AUDIO_DIR = str(PROJECT_ROOT / "data" / "audio")
TRANSCRIPT_DIR = str(PROJECT_ROOT / "data" / "transcripts")

FEEDS = [
    # (podcast_name, rss_url)
    ("Market Makers", "https://feeds.acast.com/public/shows/20cab95c-8102-4328-b9f1-c9c841eab5c4"),
    ("Borsens Finest", "https://rss.buzzsprout.com/2499868.rss"),
    ("Veckans Trade", "https://feed.pod.space/veckanstrade"),
    ("Gott Tjot Om Aktier", "https://feeds.acast.com/public/shows/60e853e7e01843001413a51a"),
    ("Kvalitetsaktiepodden", "https://feeds.acast.com/public/shows/kvalitetsaktiepodden"),
    ("Borsmagasinet", "https://feeds.acast.com/public/shows/borsmagasinet"),
    ("Fill or Kill", "https://rss.libsyn.com/shows/76427/destinations/341185.xml"),
    ("Mosiga Tankar om Kvalitetsaktier", "https://feeds.acast.com/public/shows/69d63a883ae78d6f1132b67b"),
    ("Level2Podden", "https://anchor.fm/s/1187fb3e0/podcast/rss"),
    ("Kort o Lang", "https://feed.pod.space/analyspodden"),
]
