# Podcast Monitor

**Turns hours of Swedish finance podcasts into a searchable, structured view of what
was said about which stocks – and checks afterwards whether it was worth listening to.**

Every week, ten Swedish stock podcasts publish 10+ hours of discussion. Podcast Monitor
downloads new episodes, transcribes them locally on the GPU, has an LLM extract every
company discussed (with sentiment, conviction, bull/bear arguments and the exact
timestamp) and presents it all in a local web app with a track record of how the
stocks actually performed afterwards.

> The web interface is in Swedish, since the podcasts are. Code and docs are in English.

## Features

- **Automatic pipeline** – RSS discovery → download → local transcription → LLM analysis
  → share prices → weekly brief. Resumable, idempotent, runs on a schedule.
- **Per-episode analysis** – summary, key takeaways, investing tips, episode type
  (stock talk / interview / theme) and a card for every company discussed:
  conviction on a 1–5 scale, bought/sold/owns, bull and bear case, valuation, figures
  that were actually stated and what to watch.
- **Track record** – fetches share prices at the date of each opinion and compares the
  return with the index (OMXS30 for Nordic stocks, S&P 500 otherwise), per podcast:
  did the "buy" calls beat the market, were the negative calls right?
- **Weekly brief** – one LLM-written summary of the week across all podcasts: themes,
  most discussed companies and whether the podcasts agree, disagreements, trades the
  hosts made themselves, new ideas, upcoming events.
- **Trending & new names** – companies discussed far more than their usual baseline,
  and companies mentioned for the first time.
- **Listen to everything about one company** – a playlist that plays each discussion
  of a stock across all episodes back to back, from start to the next topic.
- **Full-text search** in all transcripts with clickable timestamps.
- **Share price symbols that find themselves** – company names are matched against a
  local list of ~45,000 listed companies, so misheard names ("Minsona") are suggested
  as the real company (Midsona) for you to confirm with one click.
- **Company deduplication** – share classes and spellings (`FLAT` / `FLAT B`,
  "Kambi Group plc" / "Kambi") are merged into one company; a UI to merge the rest.

## How it works

```mermaid
flowchart LR
    RSS[RSS feeds] --> D[Discover<br/>+ show notes]
    D --> DL[Download audio]
    DL --> T["Transcribe<br/>faster-whisper + KB-Whisper<br/>(local GPU)"]
    T --> X["Extract<br/>DeepSeek, JSON schema"]
    X --> DB[(SQLite)]
    DB --> P[Share prices<br/>Yahoo Finance]
    DB --> W[Weekly brief<br/>DeepSeek]
    P --> DB
    W --> DB
    DB --> WEB[Flask web app]
```

| Stage | Module | Notes |
|---|---|---|
| Discover | `app/discover.py`, `app/rss.py` | New episodes and their show notes (chapters, tickers) |
| Download | `app/download.py` | Streaming download, only episodes within `BACKFILL_DAYS` |
| Transcribe | `app/transcribe_local.py` | KBLab's Swedish Whisper, batched on GPU, int8 on CPU |
| Extract | `app/extract.py` | One LLM call per episode, strict JSON, normalised and validated |
| Companies | `app/companies.py` | Matching across share classes / spellings, merging |
| Prices | `app/prices.py` | Resolves Yahoo symbols, verifies the company name, stores daily closes |
| Ticker list | `app/universe.py` | Reference list of listed companies, exact and fuzzy name matching |
| Weekly brief | `app/weekly.py` | Summarises the stored analyses (not the transcripts) – about a cent a week |
| Web | `app/web.py`, `app/webdata.py`, `app/templates/` | Flask + Jinja, read-only SQL |

## Engineering notes

A few problems that were more interesting than they look:

- **Silent audio truncation.** Some podcast hosts splice ads into the MP3 in a way that
  leaves a corrupt frame. Decoding stopped at the first one, so a 66-minute episode was
  transcribed as 1 minute and "had no companies". Decoding is now packet by packet,
  skipping only the bad packet and a guard fails the episode if the decoded length is
  far below the file's stated duration, so it can never be silently wrong again.
- **GPU memory.** `kb-whisper-large` with batch size 16 ran out of memory on an 11 GB
  card for full-length episodes; batch 8 fits and still runs ~20–25× realtime.
- **LLM cost.** About $0.005 per hour-long episode: the cheapest capable model with
  "thinking" off, a fixed system prompt that hits the provider's prompt cache, detailed
  output only for companies that are actually discussed and analysis scheduled to
  the provider's off-peak (half-price) hours.
- **Grounding.** The prompt forbids invented numbers and opinions; show notes are used
  only to fix misheard company names and tickers and companies that appear only in the
  show notes are marked as such. Sponsor reads are detected and excluded.
- **Wrong tickers can't create a fake track record.** A Yahoo symbol is only accepted
  if Yahoo's company name matches ours. Speech-to-text mishears company names, so names
  are also fuzzy-matched against a reference list of listed companies
  ([FinanceDatabase](https://github.com/JerBouma/FinanceDatabase) and the Nasdaq Trader
  symbol directory, refreshed monthly); only exact matches are used automatically,
  close ones become suggestions to confirm in the web app.

## Setup

Requirements: Python 3.11+ and ideally an NVIDIA GPU (CPU works, just slower).
A [DeepSeek API key](https://platform.deepseek.com) for the analysis step.

```bash
git clone https://github.com/Emil-Janzzon/Podcast-Monitor.git
cd Podcast-Monitor
python -m venv venv
venv\Scripts\activate          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env           # then put your DeepSeek key in .env
```

The podcasts to follow are listed in `FEEDS` in `app/config.py`. The first run
downloads the Whisper model (~3 GB on GPU, ~0.5 GB on CPU).

## Usage

```bash
python -m app.backfill --batch-size 5   # process a batch; repeat until the queue is empty
python -m app.backfill --batch-size 100 --days 60   # one-off: look back 60 days this run
python -m app.poll_once                 # pick up whatever is new (for a scheduler)
python -m app.web                       # web app on http://127.0.0.1:8050
```

On Windows, `start_gui.bat` starts the web app. To run automatically, schedule
`python -m app.poll_once` (e.g. Windows Task Scheduler at 06:30, 12:30 and 18:00).

Maintenance:

```bash
python -m app.manage status              # counts per status + latest errors
python -m app.manage retry-errors        # re-queue failed episodes
python -m app.manage redo-extraction     # re-run the LLM on everything (after a prompt change)
python -m app.extract --episode 12       # redo one episode
python -m app.companies duplicates       # list likely duplicate companies (dedupe to merge)
python -m app.prices --set 42 FLAT-B.ST  # fix a company's price symbol by hand (merges if another company has it)
python -m app.prices --set 42 FLAT-B.ST --name "Flat Capital"   # ...and correct a misheard name
python -m app.universe --refresh         # download the list of listed companies again
python -m app.universe --match           # suggest symbols for companies that lack one
python -m app.weekly --week 2026-W49     # (re)write a weekly brief
```

## Configuration

All settings live in `.env` (see `.env.example`):

| Setting | Default | Meaning |
|---|---|---|
| `DEEPSEEK_API_KEY` | – | Required for the analysis step |
| `BACKFILL_DAYS` | 30 | Only process episodes from the last N days |
| `DEEPSEEK_MODEL` | `deepseek-flash` | Model for episode analysis and weekly briefs |
| `EXTRACT_OFFPEAK_ONLY` | `true` | Wait for the provider's half-price hours |
| `WHISPER_MODEL` | `auto` | `kb-whisper-large` on GPU, `kb-whisper-small` on CPU |
| `WHISPER_BATCH_SIZE` | `auto` | 8 on GPU; lower it if you run out of GPU memory |

## Project structure

```
app/
  pipeline.py, backfill.py, poll_once.py   orchestration
  discover.py, rss.py, download.py         fetching
  transcribe_local.py, ads.py              transcription and ad detection
  extract.py, companies.py                 LLM analysis and company matching
  prices.py, universe.py, weekly.py        track record, ticker list and weekly brief
  db.py, config.py, manage.py              storage, settings, maintenance
  web.py, webdata.py, templates/, static/  web app
```

## Disclaimer

A personal project. Nothing here is investment advice and the podcasts and their content
belong to their creators. This repository contains no audio, transcripts or analyses,
only the code to process feeds you choose to follow, for your own use.
