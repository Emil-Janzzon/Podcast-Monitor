# Podcast Monitor

**Turns hours of Swedish finance podcasts into a searchable, structured view of what
was said about which stocks and checks afterwards whether it was worth listening to.**

Every week, Swedish stock podcasts publish hours of discussion. Podcast Monitor
downloads new episodes, transcribes them locally on the GPU, has an LLM extract every
company discussed (with conviction, bull/bear arguments and the exact timestamp) and
presents it all in a local web app with trends, weekly briefs and a track record of
how the stocks actually performed afterwards. Add the podcasts you want to follow
yourself: see [Choosing podcasts](#choosing-podcasts).

> The web interface is in Swedish, since the podcasts are. Code and docs are in English.

## Features

- **Automatic pipeline** – RSS discovery → download → local transcription → LLM analysis
  → share prices → weekly brief. Resumable, idempotent, runs on a schedule.
- **Per-episode analysis** – summary, key takeaways, investing tips, episode type
  (stock talk / interview / theme) and a card for every company discussed:
  conviction on a 1–5 scale, bought/sold/owns, bull and bear case, valuation, figures
  that were actually stated and what to watch. Show notes (chapters, tickers) are used
  to correct misheard names.
- **Trends** – for the last 7, 14 or 30 days: the most positive and most negative
  companies, what is discussed far more than usual, new names, where the mood has
  turned and where the podcasts disagree.
- **Track record** – how the shares the podcasts were positive about have done since,
  compared with an index: did they beat the market? Per podcast and per opinion, until today
  or over a fixed 1, 3, 6 or 12 months after the opinion, for the opinions of the last week
  up to all of them. The index is picked automatically (the Stockholm market for Nordic
  shares, S&P 500 for the rest) or by you: OMXS30, the Stockholm market, Swedish small caps,
  S&P 500 or the world. Negative opinions are shown on the company pages but not scored.
- **Takeover bids kept apart** – an opinion given after a bid is about whether the deal goes
  through, so it is listed separately and not counted. Likely bids are found in the share
  prices; you confirm or reject them.
- **Weekly brief** – one LLM-written summary of the week across all podcasts: themes,
  most discussed companies, disagreements, trades the hosts made, new ideas, events.
- **How the view on a company has changed** – per podcast, conviction over time on a
  shared time axis with the share price below, and a timeline of what was actually said
  each time (arguments for and against, quotes) with "more positive/negative than last time".
- **Listen to everything about one company** – a playlist that plays each discussion
  of a stock across all episodes back to back.
- **Full-text search** in all transcripts with clickable timestamps.
- **Company names that sort themselves out** – share classes and spellings
  (`FLAT` / `FLAT B`, "Kambi Group plc" / "Kambi") are merged into one company, and
  misheard names are matched against a list of ~45,000 listed companies, so
  "Minsona" is suggested as Midsona for you to confirm with one click.

## How it works

```mermaid
flowchart LR
    RSS[RSS feeds] --> D[Discover<br/>+ show notes]
    D --> DL[Download audio]
    DL --> T["Transcribe<br/>faster-whisper + KB-Whisper<br/>(local GPU)"]
    T --> X["Extract<br/>DeepSeek, JSON schema"]
    X --> DB[(SQLite)]
    DB --> P[Share prices<br/>Yahoo Finance]
    U[List of listed<br/>companies] --> P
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
| Prices | `app/prices.py` | Resolves Yahoo symbols, verifies the company name, stores daily closes, dividends, splits and exchange rates |
| Indices | `app/indices.py` | The indices to compare with, and which one is used automatically |
| Takeover bids | `app/bids.py` | Finds likely bids in the prices (a jump, then hardly any movement) |
| Ticker list | `app/universe.py` | Reference list of listed companies, exact and fuzzy name matching |
| Weekly brief | `app/weekly.py` | Summarises the stored analyses (not the transcripts) – about a cent a week |
| Web | `app/web.py`, `app/webdata.py`, `app/templates/` | Flask + Jinja; plain SQL for reading, small forms for merging, symbols and bids |

## Engineering notes

A few problems that were more interesting than they look:

- **Silent audio truncation.** Some podcast hosts splice ads into the MP3 in a way that
  leaves a corrupt frame. Decoding stopped at the first one, so a 66-minute episode was
  transcribed as 1 minute and "had no companies". Decoding is now packet by packet,
  skipping only the bad packet, and a guard fails the episode if the decoded length is
  far below the file's stated duration, so it can never be silently wrong again.
- **GPU memory.** `kb-whisper-large` with batch size 16 ran out of memory on an 11 GB
  card for full-length episodes; batch 8 fits and still runs ~20–30× realtime.
- **LLM cost.** About $0.005 per hour-long episode: the cheapest capable model with
  "thinking" off, a fixed system prompt that hits the provider's prompt cache, detailed
  output only for companies that are actually discussed and analysis scheduled to
  the provider's off-peak (half-price) hours. An episode with 50+ companies can outgrow
  the answer limit; a cut-off answer is retried with double the room.
- **Grounding.** The prompt forbids invented numbers and opinions; show notes are used
  only to fix misheard company names and tickers and companies that appear only in the
  show notes are marked as such. Sponsor reads are detected and excluded.
- **Wrong tickers can't create a fake track record.** A Yahoo symbol is only accepted
  if Yahoo's company name matches ours. Speech-to-text mishears names and Yahoo's search
  misses many small Nordic companies, so names are also matched against a reference
  list of listed companies ([FinanceDatabase](https://github.com/JerBouma/FinanceDatabase)
  and the Nasdaq Trader symbol directory, refreshed monthly). Only exact matches are
  used automatically; close ones become suggestions to confirm in the web app. A symbol for
  another share class of a company already in the list merges the two; if it is unclear
  which company is meant, nothing is changed and the page says why.
- **A fair comparison.** Dividends and spin-offs count, for the share and for the index
  (except in the OMXS30 option without dividends, which is marked as such). With an index you
  choose, both sides are converted to SEK. A share that is no longer traded still counts, and
  both it and the index are measured to its last trading day. Only positive
  opinions are scored: conviction 4–5, or a neutral 3 if the hosts bought. Podcast figures
  are medians, so one crash doesn't decide them.
- **A confident short is not a buy.** Asked for a conviction from 1 to 5, the LLM sometimes
  rated how sure the hosts were of the idea, so a "best short" got a 5. The prompt now says that
  the scale is about the share, a high rating on a short is turned around before it is
  saved, and older ones are read the same way and shown as negative.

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

The first run downloads the Whisper model (~3 GB on GPU, ~0.5 GB on CPU) and the list
of listed companies (~20 MB). Everything you download or generate is stored in `data/`,
which is not part of the repository.

## Choosing podcasts

The podcasts to follow are the `FEEDS` list in `app/config.py` – a name and an RSS
address per podcast:

```python
FEEDS = [
    # (podcast_name, rss_url)
    ("Market Makers", "https://feeds.acast.com/public/shows/20cab95c-8102-4328-b9f1-c9c841eab5c4"),
    ("Borsens Finest", "https://rss.buzzsprout.com/2499868.rss"),
    # ...
]
```

- **Add a podcast:** add a line with its name and RSS address. The next run picks up
  its episodes from the last `BACKFILL_DAYS` days.
- **Stop following one:** remove or comment out its line (`# ("Name", "url"),`).
  Episodes already analysed stay in the database and on the website.
- **Finding the RSS address:** most hosts show it on the podcast's page (Acast,
  Buzzsprout, Libsyn, Podspace, Spotify for Creators/Anchor). For a podcast on Apple
  Podcasts, paste its Apple link into a "find RSS feed" service such as
  [podnews.net](https://podnews.net). Podcasts that are exclusive to Spotify have no
  RSS feed and can't be followed.
- **Language:** transcription uses KBLab's Swedish Whisper models and the analysis
  prompt is in Swedish, so Swedish podcasts work best. For English podcasts, set
  `WHISPER_LANGUAGE=en` and `WHISPER_MODEL=large-v3` (a multilingual model) in `.env`;
  the analysis is still written in Swedish.

A podcast is identified by its RSS address, so changing only the name in `FEEDS`
doesn't rename a podcast that is already in the database.

## Usage

```bash
python -m app.backfill                  # process one batch of 10 episodes
python -m app.backfill --all            # batch after batch until the queue is empty: start it and leave it
python -m app.backfill --batch-size 100 # a bigger batch
python -m app.backfill --days 60        # one-off: look back 60 days this run
python -m app.backfill --now            # don't wait for DeepSeek's off-peak hours
python -m app.backfill --podcast "Market Makers" --days 182 --dry-run   # how many episodes would that be?
python -m app.backfill --podcast "Market Makers" --days 182 --all   # 6 months of one podcast
python -m app.backfill --podcast "Kort o Lang" --days 0 --all     # its whole back catalogue
python -m app.poll_once                 # pick up whatever is new (for a scheduler)
python -m app.web                       # web app on http://127.0.0.1:8050
```

`--podcast` takes part of a podcast's name or its id and can be repeated. With `--days`,
only the chosen podcasts look further back; everything else keeps `BACKFILL_DAYS`.
`--dry-run` shows how many episodes a run would process, per podcast, with a rough
estimate of GPU time and analysis cost. How far back you can go depends on the
podcast's RSS feed: some list every episode since the start, others only the latest.

Without `--all`, a run stops after one batch (`--batch-size`, default 10) and tells you how
many episodes are left. With `--all` it keeps going until everything is done. If DeepSeek
is in its peak hours it still downloads and transcribes everything, then stops and leaves
the analysis for later (add `--now` to analyse anyway, at double the price).

On Windows, `start_gui.bat` starts the web app. To run automatically, schedule
`python -m app.poll_once` (e.g. Windows Task Scheduler at 06:30, 12:30 and 18:00).

### The web app

| Page | What it shows |
|---|---|
| Översikt | Most discussed companies, trends and new names (7/14/30 days), latest episodes |
| Trendar | Most positive / negative, rising, new names, mood shifts, disagreements |
| Veckobrev | The weekly briefs |
| Avsnitt | Every episode with its analysis, show notes and clickable timestamps |
| Bolag | Every company: what each podcast said, the share price since, a playlist |
| Bolag → Kurssymboler | Confirm suggested share price symbols, or enter one by hand |
| Bolag → Dubletter | Merge companies that are the same |
| Bolag → Bud | Confirm or reject suspected takeover bids, or add one by hand |
| Track record | How the positive opinions turned out, per podcast and per opinion. Choose podcast, age of the opinions (Åsikter från), index (Jämför med), rating and how long to measure (Kursutveckling) |
| Sök | Full-text search in all transcripts |
| Status | Episodes per podcast and status, and the latest errors |

### Maintenance

```bash
python -m app.manage status              # counts per status + latest errors
python -m app.manage check               # scan every episode: audio there, transcript covers the
                                         # whole episode, analysis saved; prints the commands to fix it
python -m app.manage retry-errors        # re-queue failed episodes
python -m app.manage redo-extraction     # re-run the LLM on everything (after a prompt change)
python -m app.extract --episode 12 --now # redo one episode
python -m app.companies duplicates       # list likely duplicate companies (dedupe to merge)
python -m app.prices --set 42 FLAT-B.ST  # fix a company's price symbol (merges if another company has it)
python -m app.prices --set 42 FLAT-B.ST --name "Flat Capital"   # ...and correct a misheard name
python -m app.prices                     # update share prices now (also done after every run)
python -m app.prices --recheck           # look again for symbols that were not found
python -m app.prices --refetch           # fetch all prices and dividends again
python -m app.bids                       # look for takeover bids in the stored prices
python -m app.universe --refresh         # download the list of listed companies again
python -m app.universe --match           # suggest symbols for companies that lack one
python -m app.weekly --week 2026-W49     # (re)write a weekly brief
python -m app.weekly --all                # briefs for every week with episodes (after a backfill)
python -m app.weekly --all --force        # rewrite all of them
```

The Kurssymboler page does the same as `--set` from the browser.

### Shares that Yahoo lacks

Prices for a share that Yahoo does not have can be added by hand in `data/manual_prices.csv`.
The file is optional and is not part of the repository, since price data usually may not be
republished. The symbol must end in `.NGM`; when the file is saved, set the same
symbol on the company under Bolag → Kurssymboler. One row per closing price, in SEK (made-up figures):

```csv
symbol,day,close,source
EXAMPLE.NGM,2026-01-02,12.50,example.com
```

## Configuration

All settings live in `.env` (see `.env.example`):

| Setting | Default | Meaning |
|---|---|---|
| `DEEPSEEK_API_KEY` | – | Required for the analysis step |
| `BACKFILL_DAYS` | 365 | Only process episodes from the last N days (0 = all). `.env.example` sets it to 30, for a quick start |
| `DEEPSEEK_MODEL` | `deepseek-flash` | Model for episode analysis and weekly briefs |
| `EXTRACT_OFFPEAK_ONLY` | `true` | Wait for the provider's half-price hours |
| `DEEPSEEK_MAX_TOKENS` | 16000 | Answer limit per episode; doubled automatically if an answer is cut off |
| `AD_PREFILTER` | `false` | Cut ads locally before the analysis (otherwise the LLM skips them) |
| `WHISPER_MODEL` | `auto` | `kb-whisper-large` on GPU, `kb-whisper-small` on CPU |
| `WHISPER_LANGUAGE` | `sv` | Language of the podcasts |
| `WHISPER_BATCH_SIZE` | `auto` | 8 on GPU; lower it if you run out of GPU memory |
| `DATABASE_URL` | `sqlite:///./data/podcast.db` | Where the database lives |

## Project structure

```
app/
  pipeline.py, backfill.py, poll_once.py   orchestration
  discover.py, rss.py, download.py         fetching
  transcribe_local.py, ads.py              transcription and ad detection
  extract.py, companies.py                 LLM analysis and company matching
  prices.py, indices.py, bids.py           share prices, indices and takeover bids
  universe.py, weekly.py                   ticker list and weekly brief
  db.py, config.py, manage.py              storage, settings (FEEDS), maintenance
  web.py, webdata.py, templates/, static/  web app
data/                                      database, audio, transcripts, ticker list, own prices (not in git)
```

## Disclaimer

A personal project. Nothing here is investment advice and the podcasts and their content
belong to their creators. This repository contains no audio, transcripts or analyses,
only the code to process feeds you choose to follow, for your own use.
