from sqlalchemy import (
    create_engine, event, Column, Integer, String, Text, DateTime, ForeignKey,
    Boolean, Float, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, sessionmaker
from datetime import datetime, timezone
from .config import DATABASE_URL

is_sqlite = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}

def utcnow():
    """The current UTC time without a timezone, the way it is stored in the database
    (datetime.utcnow() is deprecated)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

engine = create_engine(DATABASE_URL, connect_args=connect_args)

if is_sqlite:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        # WAL lets the GUI read while the pipeline is writing.
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class Podcast(Base):
    __tablename__ = "podcasts"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    rss_url = Column(String, nullable=False, unique=True)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)


class Episode(Base):
    __tablename__ = "episodes"
    id = Column(Integer, primary_key=True)
    podcast_id = Column(Integer, ForeignKey("podcasts.id"), nullable=False)
    guid = Column(String, nullable=False)
    title = Column(String, nullable=False)
    published_at = Column(DateTime, nullable=True)
    audio_url = Column(String, nullable=True)
    audio_path = Column(String, nullable=True)
    description = Column(Text, nullable=True)      # show notes from the RSS feed (chapters, tickers)
    duration_seconds = Column(Integer, nullable=True)
    status = Column(String, default="discovered")
    # discovered -> downloaded -> transcribed -> done ; any stage can -> error
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("podcast_id", "guid", name="uq_episode_guid"),)


class Transcript(Base):
    __tablename__ = "transcripts"
    id = Column(Integer, primary_key=True)
    episode_id = Column(Integer, ForeignKey("episodes.id"), nullable=False, unique=True)
    model_name = Column(String, nullable=False)
    raw_text = Column(Text, nullable=False)
    language = Column(String, nullable=True)
    segments_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class EpisodeSummary(Base):
    __tablename__ = "episode_summaries"
    id = Column(Integer, primary_key=True)
    episode_id = Column(Integer, ForeignKey("episodes.id"), nullable=False, unique=True)
    summary_short = Column(Text, nullable=False)
    summary_long = Column(Text, nullable=False)
    key_points_json = Column(Text, nullable=False)
    episode_type = Column(String, nullable=True)   # aktiesnack / intervju / tema / blandat
    analysis_json = Column(Text, nullable=True)    # full DeepSeek result (takeaways, tips, ads...)
    created_at = Column(DateTime, default=utcnow)


class Company(Base):
    __tablename__ = "companies"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    ticker = Column(String, nullable=True, index=True)
    exchange = Column(String, nullable=True)
    country = Column(String, nullable=True)
    aliases_json = Column(Text, nullable=True)
    listed = Column(Boolean, nullable=True)        # publicly traded or not
    yahoo_symbol = Column(String, nullable=True)   # e.g. FLAT-B.ST; "-" = no price found
    price_checked_at = Column(DateTime, nullable=True)


class Price(Base):
    """Daily closing prices from Yahoo Finance, for the track record."""
    __tablename__ = "prices"
    id = Column(Integer, primary_key=True)
    symbol = Column(String, nullable=False, index=True)
    day = Column(String, nullable=False)           # YYYY-MM-DD
    close = Column(Float, nullable=False)
    __table_args__ = (UniqueConstraint("symbol", "day", name="uq_price_day"),)


class CorporateAction(Base):
    """Money paid out per share (dividends, spin-offs), and the splits already accounted for."""
    __tablename__ = "corporate_actions"
    id = Column(Integer, primary_key=True)
    symbol = Column(String, nullable=False, index=True)
    day = Column(String, nullable=False)           # ex-date, YYYY-MM-DD
    kind = Column(String, nullable=False)          # dividend / spinoff / split
    amount = Column(Float, nullable=False)         # per share; for a split new shares per old
    source = Column(String, nullable=False)        # yahoo / manual
    __table_args__ = (UniqueConstraint("symbol", "day", "kind", name="uq_action"),)


class SymbolCurrency(Base):
    """The currency Yahoo quotes a symbol in (GBp = pence)."""
    __tablename__ = "symbol_currencies"
    symbol = Column(String, primary_key=True)
    currency = Column(String, nullable=False)


class Ticker(Base):
    """Reference list of listed companies (FinanceDatabase + Nasdaq Trader), Yahoo symbols."""
    __tablename__ = "tickers"
    symbol = Column(String, primary_key=True)
    name = Column(String, nullable=False)
    norm = Column(String, index=True)               # folded core name, for matching
    exchange = Column(String)
    market = Column(String)
    country = Column(String)
    delisted = Column(Boolean, default=False)
    source = Column(String)


class SymbolSuggestion(Base):
    """A possible Yahoo symbol for a company, waiting for the user to accept or reject."""
    __tablename__ = "symbol_suggestions"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True, nullable=False)
    symbol = Column(String, nullable=False)
    name = Column(String)
    exchange = Column(String)
    score = Column(Float)
    status = Column(String, default="pending")      # pending / accepted / rejected
    created_at = Column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("company_id", "symbol", name="uq_suggestion"),)


class Bid(Base):
    """A takeover bid. Only confirmed ones count in the track record."""
    __tablename__ = "bids"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True, nullable=False)
    bid_day = Column(String, nullable=False)       # first trading day with the bid in the price, YYYY-MM-DD
    end_day = Column(String, nullable=True)        # the day it was withdrawn or failed, if it was
    bid_price = Column(Float, nullable=True)
    status = Column(String, default="suspected", nullable=False)    # suspected / confirmed / rejected
    source = Column(String, nullable=True)         # URL or text
    note = Column(Text, nullable=True)             # why it was suggested
    found_day = Column(String, nullable=True)      # the jump that was found, even if bid_day is changed
    created_at = Column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("company_id", "bid_day", name="uq_bid"),)


class WeeklyBrief(Base):
    """DeepSeek summary of one week across all podcasts."""
    __tablename__ = "weekly_briefs"
    id = Column(Integer, primary_key=True)
    week = Column(String, nullable=False, unique=True)   # ISO week, e.g. 2026-W49
    brief_json = Column(Text, nullable=False)
    episode_count = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class EpisodeCompanyMention(Base):
    __tablename__ = "episode_company_mentions"
    id = Column(Integer, primary_key=True)
    episode_id = Column(Integer, ForeignKey("episodes.id"), nullable=False)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=False)
    sentiment = Column(String, nullable=False)  # positive / negative / neutral
    confidence = Column(Float, nullable=True)
    mention_count = Column(Integer, default=1)
    first_mention_at = Column(String, nullable=True)
    last_mention_at = Column(String, nullable=True)
    notes_json = Column(Text, nullable=True)
    action = Column(String, nullable=True)         # bought / sold / owns / short / none
    importance = Column(Integer, nullable=True)    # 1 = passing mention ... 3 = main case
    conviction = Column(Integer, nullable=True)    # 1 = very negative ... 3 = neutral ... 5 = strong buy
    __table_args__ = (UniqueConstraint("episode_id", "company_id", name="uq_episode_company"),)


class Job(Base):
    __tablename__ = "jobs"
    id = Column(Integer, primary_key=True)
    job_type = Column(String, nullable=False)
    entity_id = Column(Integer, nullable=True)
    status = Column(String, default="queued")
    attempt_count = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


def _add_missing_columns():
    """Tiny migration: add new columns to databases created by older versions."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    coltype = col.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {coltype}'))


_initialised = False


def init_db():
    global _initialised
    if _initialised:
        return
    Base.metadata.create_all(bind=engine)
    _add_missing_columns()
    _initialised = True
