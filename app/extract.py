"""Summarise episodes and extract company opinions with DeepSeek.

Credit savers:
  * deepseek-flash (cheapest current model) with thinking mode OFF.
  * The raw transcript is sent; DeepSeek ignores ads itself and reports where
    they were. (Optional local ad cutting: AD_PREFILTER=true, see app/ads.py.)
  * Runs only outside DeepSeek's peak hours (half price) unless --now.
  * The long instruction prompt is identical for every call, so DeepSeek's
    prompt cache bills it at the cache-hit price after the first call.
  * Detailed bull/bear only for companies that were actually discussed;
    passing mentions get a single line. Output tokens are the expensive part.
"""
import argparse
import json
import re
import time
from datetime import datetime, timezone
from openai import OpenAI
from .ads import remove_ads
from .companies import find_company
from .config import (DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, DEEPSEEK_MAX_TOKENS,
                     DEEPSEEK_MAX_TOKENS_CEILING,
                     DEEPSEEK_THINKING, EXTRACT_OFFPEAK_ONLY, AD_PREFILTER)
from .db import (SessionLocal, init_db, Episode, Podcast, Transcript, EpisodeSummary,
                 Company, EpisodeCompanyMention)

MAX_CHARS_PER_CALL = 600_000

# Off-peak prices per 1M tokens (deepseek-flash). Peak is double. Used for the cost log only.
PRICE_IN_MISS, PRICE_IN_HIT, PRICE_OUT = 0.15, 0.003, 0.60

SYSTEM_PROMPT = """Du är en skarp svensk aktieanalytiker som sammanfattar finanspoddar åt en privatinvesterare.
Du får en automatisk (speech-to-text) transkribering med tidsstämplar [mm:ss]. Den innehåller
felhörningar, särskilt av bolagsnamn ("Evolushon" = Evolution, "Atlas kopko" = Atlas Copco,
"hacksåg" = Hacksaw). Rätta namnen när det är tydligt vilket bolag som avses.

Ibland följer poddens egen AVSNITTSBESKRIVNING (show notes) med. Använd den som stöd:
- Kapitel med tidsstämplar och bolagslistor/tickers ($AAPL, "Aktier som nämns ...") visar
  vilka bolag som tas upp, hur de stavas och ungefär var. Använd det för att rätta
  felhörda namn, sätta ticker och hitta rätt "timestamp" i transkriberingen.
- Bolag som står i beskrivningen men inte hörs i transkriberingen (t.ex. för att ljudet
  saknas) får tas med, men bara med importance 1 och utan egna åsikter, och med
  "points": ["Nämns i avsnittsbeskrivningen"]. Hitta aldrig på vad som sades om dem.
- Transkriberingen är facit för vad som faktiskt sägs. Beskrivningens tidsstämplar är
  ofta ungefärliga och kan vara förskjutna av reklam.
- Länkar, rabattkoder, sponsorer och kontaktuppgifter i beskrivningen ignoreras.
- Sponsorer som nämns i beskrivningen ("huvudsponsor", "tack till X", "använd koden") är
  reklam när de läses upp i ljudet: lägg dem i "ads" och ta inte med dem som bolag.

STEG 1 – Avgör avsnittstyp:
- "aktiesnack": programledarna går igenom bolag, rapporter, köp och sälj.
- "intervju": ett samtal med en gäst om filosofi, karriär, arbetssätt och några case.
- "tema": ett ämne/en sektor/makro/utbildning snarare än enskilda bolag.
- "blandat": tydlig blandning.
Anpassa sedan tyngdpunkten: aktiesnack → fokus på bolagen. Intervju/tema → fokus på
idéer, lärdomar och tips; bolagen är fortfarande med men ofta kortare.

STEG 2 – Ignorera helt: reklam, sponsorinslag, rabattkoder och poddens egna utskick
(auktioner, välgörenhet, event, liveshower, merch, Patreon, lyssnarfrågor om podden).
Sponsorer ska inte räknas som bolag som diskuteras.

STEG 3 – Svara ENDAST med giltig JSON enligt schemat nedan. All text på svenska, sakligt,
konkret och utan utfyllnad. Återge vad som SÄGS i podden – hitta aldrig på siffror,
åsikter eller fakta som inte finns i transkriberingen. Skriv "programledaren", "gästen"
eller namnet om det framgår.

{
  "episode_type": "aktiesnack | intervju | tema | blandat",
  "guests": ["namn på gäst(er), tom lista om inga"],
  "summary": "2-3 korta stycken (separera med \\n\\n). Första meningen säger vad avsnittet handlar om.",
  "takeaways": ["3-5 viktigaste sakerna att ta med sig, en mening var"],
  "tips": ["0-5 konkreta, generella råd eller lärdomar en investerare kan använda. Viktigast för intervju/tema. Tom lista om inga finns."],
  "ads": [{"start": "mm:ss", "end": "mm:ss", "what": "några ord, t.ex. 'Nordnet-reklam' eller 'välgörenhetsauktion'"}],
  "companies": [
    {
      "name": "vanligt namn, t.ex. 'Atlas Copco', 'Vinted', 'Klarna'",
      "ticker": "börskod om noterat, t.ex. 'ATCO A', 'EVO', 'NVDA', annars null",
      "exchange": "t.ex. 'Nasdaq Stockholm', 'First North', 'NYSE', annars null",
      "listed": true,
      "importance": 1,
      "sentiment": "positive | negative | neutral | mixed",
      "conviction": 3,
      "action": "bought | sold | owns | short | none",
      "who": "vem som tyckte till, om det framgår, annars null",
      "timestamp": "mm:ss eller h:mm:ss där bolaget diskuteras första gången",
      "points": ["1-4 punkter om vad som sades"],
      "bull": ["positiva argument som nämns"],
      "bear": ["negativa argument/risker som nämns"],
      "valuation": "vad som sades om värdering, eller null",
      "figures": ["siffror som faktiskt sägs, t.ex. 'P/E 25 på 2027', 'riktkurs 300 kr', 'köpte på 42 kr', 'största innehavet, ca 10 %'. Tom lista om inga siffror nämns."],
      "watch": ["saker att bevaka framöver enligt podden"]
    }
  ]
}

Regler för "companies":
- Ta med alla bolag som diskuteras, även onoterade (sätt då listed=false och ticker=null).
  Ta inte med index, råvaror, länder eller sponsorer.
- importance: 3 = huvudcase som diskuteras ingående, 2 = diskuteras en stund med åsikt,
  1 = nämns i förbigående. För importance 1: bara "points" med en punkt, och tomma
  listor för bull/bear/watch, valuation=null.
- sentiment = talarnas syn på bolaget/aktien (inte på börsen i stort).
- conviction = talarnas syn på AKTIEN, 1-5. Skalan gäller alltid om de tror att aktien går
  upp eller ner, aldrig hur säkra de är på sin idé:
  5 = mycket stark köpvilja/övertygelse (köper, ökar, "ett av mina bästa case")
  4 = positiv, gillar aktien, kan tänka sig köpa/behålla
  3 = neutral eller avvaktande, även om de äger eller har köpt lite; blandade åsikter
  2 = skeptisk, skulle inte köpa, har minskat
  1 = mycket negativ (sålt allt, blankar, "håll er borta")
  Den som blankar eller tror att aktien ska falla får 1-2, även om de är mycket säkra.
  Exempel: "mitt bästa blankningscase" = 1, inte 5.
  Passerande omnämnanden utan åsikt får 3. Ange en heltalssiffra.
- figures: bara siffror som faktiskt sägs i podden (multiplar, riktkurser, köp/säljkurser,
  positionsstorlek, tillväxt). Gissa eller räkna aldrig fram egna siffror.
- action = om någon i podden säger att de köpt, sålt, äger eller blankar aktien.
- Slå ihop olika aktieslag/stavningar av samma bolag till ett objekt.
- Sortera bolagen i den ordning de diskuteras.
"""

_client = None


def client():
    global _client
    if _client is None:
        if not DEEPSEEK_API_KEY:
            raise RuntimeError("DEEPSEEK_API_KEY is not set in .env")
        _client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL, timeout=600)
    return _client


# ---------------------------------------------------------------- timing

def is_peak(now=None):
    """DeepSeek peak = 01-04 and 06-10 UTC, Monday-Friday (prices are doubled)."""
    now = now or datetime.now(timezone.utc)
    return now.weekday() < 5 and (1 <= now.hour < 4 or 6 <= now.hour < 10)


# ---------------------------------------------------------------- helpers

def fmt_ts(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def ts_to_seconds(ts):
    if not ts or not isinstance(ts, str) or not re.fullmatch(r"\d{1,2}(:\d{2}){1,2}", ts.strip()):
        return None
    parts = [int(p) for p in ts.strip().split(":")]
    return parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]


def load_segments(transcript):
    try:
        return json.loads(transcript.segments_json or "[]")
    except json.JSONDecodeError:
        return []


def segments_to_text(segments, block_seconds=60):
    """Compact timestamped text: one line per ~minute."""
    lines, cur, cur_start = [], [], None
    for s in segments:
        if cur_start is None:
            cur_start = s.get("start", 0)
        cur.append(s.get("text", "").strip())
        if s.get("end", 0) - cur_start >= block_seconds:
            lines.append(f"[{fmt_ts(cur_start)}] {' '.join(cur)}")
            cur, cur_start = [], None
    if cur:
        lines.append(f"[{fmt_ts(cur_start)}] {' '.join(cur)}")
    return "\n".join(lines)


def chunk_text(text, max_chars=MAX_CHARS_PER_CALL):
    chunks = []
    while len(text) > max_chars:
        split_at = text.rfind("\n", 0, max_chars)
        if split_at <= 0:
            split_at = max_chars
        chunks.append(text[:split_at + 1])
        text = text[split_at + 1:]
    if text.strip():
        chunks.append(text)
    return chunks


def parse_json_loose(content):
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", (content or "").strip())
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        start, end = content.find("{"), content.rfind("}")
        if start != -1 and end > start:
            return json.loads(content[start:end + 1])
        raise


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if x is not None and str(x).strip()]
    return [ln.strip(" -•*\t") for ln in str(v).splitlines() if ln.strip(" -•*\t")]


def _null(v):
    return None if v is None or str(v).strip().lower() in ("", "null", "none", "n/a", "-") else str(v).strip()


SENTIMENTS = {"positive": "positive", "positiv": "positive", "negative": "negative", "negativ": "negative",
              "neutral": "neutral", "mixed": "mixed", "blandad": "mixed"}
ACTIONS = {"bought": "bought", "köpt": "bought", "sold": "sold", "sålt": "sold", "owns": "owns",
           "äger": "owns", "short": "short", "blankar": "short", "none": "none", "ingen": "none"}
TYPES = ("aktiesnack", "intervju", "tema", "blandat")
SENTIMENT_CONVICTION = {"positive": 4, "negative": 2, "neutral": 3, "mixed": 3}


def to_conviction(value, sentiment="neutral"):
    """1-5 from DeepSeek; falls back to the sentiment if missing or garbled."""
    try:
        return max(1, min(5, int(round(float(value)))))
    except (TypeError, ValueError):
        return SENTIMENT_CONVICTION.get(sentiment, 3)


def sentiment_for(conviction, sentiment):
    """Keep sentiment consistent with conviction (4-5 positive, 1-2 negative)."""
    if conviction >= 4:
        return "positive"
    if conviction <= 2:
        return "negative"
    return sentiment if sentiment in ("neutral", "mixed") else "neutral"


def normalize_result(r):
    companies = []
    for c in r.get("companies") or []:
        if not isinstance(c, dict) or not _null(c.get("name")):
            continue
        try:
            importance = max(1, min(3, int(c.get("importance") or 1)))
        except (TypeError, ValueError):
            importance = 1
        listed = c.get("listed")
        ticker = _null(c.get("ticker"))
        sentiment = SENTIMENTS.get(str(c.get("sentiment") or "").lower(), "neutral")
        conviction = to_conviction(c.get("conviction"), sentiment)
        action = ACTIONS.get(str(c.get("action") or "").lower(), "none")
        if action == "short" and conviction > 2:    # rated the idea instead of the share
            conviction = 6 - conviction if conviction >= 4 else 2
        companies.append({
            "name": _null(c["name"]),
            "ticker": ticker.upper().lstrip("$") if ticker else None,
            "exchange": _null(c.get("exchange")),
            "listed": bool(listed) if isinstance(listed, bool) else bool(ticker),
            "importance": importance,
            "sentiment": sentiment_for(conviction, sentiment),
            "conviction": conviction,
            "action": action,
            "who": _null(c.get("who")),
            "timestamp": _null(c.get("timestamp")) if ts_to_seconds(_null(c.get("timestamp"))) is not None else None,
            "points": _as_list(c.get("points")),
            "bull": _as_list(c.get("bull")),
            "bear": _as_list(c.get("bear")),
            "valuation": _null(c.get("valuation")),
            "figures": _as_list(c.get("figures")),
            "watch": _as_list(c.get("watch")),
        })
    ads = []
    for a in r.get("ads") or []:
        if isinstance(a, dict) and ts_to_seconds(_null(a.get("start"))) is not None:
            ads.append({"start": a["start"].strip(), "end": _null(a.get("end")), "what": _null(a.get("what"))})
    etype = str(r.get("episode_type") or "").lower()
    return {
        "episode_type": etype if etype in TYPES else "blandat",
        "guests": _as_list(r.get("guests")),
        "summary": str(r.get("summary") or "").strip(),
        "takeaways": _as_list(r.get("takeaways")),
        "tips": _as_list(r.get("tips")),
        "ads": ads,
        "companies": companies,
    }


def call_llm(user_content, retries=3):
    last_err = None
    extra = {} if DEEPSEEK_THINKING else {"thinking": {"type": "disabled"}}
    max_tokens = DEEPSEEK_MAX_TOKENS
    for attempt in range(1, retries + 1):
        try:
            resp = client().chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=[{"role": "system", "content": SYSTEM_PROMPT},
                          {"role": "user", "content": user_content}],
                response_format={"type": "json_object"},
                temperature=0.2,
                max_tokens=max_tokens,
                extra_body=extra,
            )
            choice = resp.choices[0]
            if choice.finish_reason == "length":
                # a long episode with many companies: give the next attempt more room
                bigger = min(max_tokens * 2, DEEPSEEK_MAX_TOKENS_CEILING)
                msg = f"response was cut off at {max_tokens} tokens"
                if bigger == max_tokens:
                    raise RuntimeError(msg + " (the ceiling, DEEPSEEK_MAX_TOKENS_CEILING)")
                max_tokens = bigger
                raise RuntimeError(msg + f", retrying with {bigger}")
            if not (choice.message.content or "").strip():
                raise RuntimeError("empty response")
            return normalize_result(parse_json_loose(choice.message.content)), _usage(resp)
        except Exception as e:
            last_err = e
            print(f"[extract] attempt {attempt}/{retries} failed: {e}")
            time.sleep(5 * attempt)
    raise RuntimeError(f"DeepSeek failed after {retries} attempts: {last_err}")


def _usage(resp):
    u = getattr(resp, "usage", None)
    if not u:
        return {}
    prompt = getattr(u, "prompt_tokens", 0) or 0
    hit = getattr(u, "prompt_cache_hit_tokens", 0) or 0
    out = getattr(u, "completion_tokens", 0) or 0
    cost = ((prompt - hit) * PRICE_IN_MISS + hit * PRICE_IN_HIT + out * PRICE_OUT) / 1e6
    if is_peak():
        cost *= 2
    return {"prompt_tokens": prompt, "cache_hit_tokens": hit, "output_tokens": out, "est_cost_usd": round(cost, 5)}


def merge_results(results):
    """Only for extremely long transcripts that need more than one call."""
    if len(results) == 1:
        return results[0]
    merged = {**results[0], "companies": []}
    seen = {}
    for r in results[1:]:
        merged["summary"] += "\n\n" + r["summary"]
        merged["takeaways"] += r["takeaways"]
        merged["tips"] += r["tips"]
        merged["ads"] += r["ads"]
        merged["guests"] = sorted(set(merged["guests"]) | set(r["guests"]))
    for r in results:
        for c in r["companies"]:
            key = (c["ticker"] or c["name"]).lower()
            if key in seen:
                e = seen[key]
                for f in ("points", "bull", "bear", "watch"):
                    e[f] += c[f]
                e["importance"] = max(e["importance"], c["importance"])
            else:
                seen[key] = c
                merged["companies"].append(c)
    merged["takeaways"] = merged["takeaways"][:6]
    merged["tips"] = merged["tips"][:6]
    return merged


def count_mentions(text, company):
    """How many times the company is named in the (ad-free) transcript."""
    names = {company["name"]}
    first = company["name"].split()[0]
    if len(first) >= 4 and first.lower() not in ("group", "holding", "bank", "the"):
        names.add(first)
    pattern = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    n = len(re.findall(rf"\b({pattern})", text, flags=re.IGNORECASE))
    return max(1, n)


def find_or_create_company(db, c):
    # share classes (FLAT / FLAT B) and spellings ("Kambi Group plc" / "Kambi") are one company
    company = find_company(db, c["name"], c.get("ticker"), c.get("exchange"))
    if not company:
        company = Company(name=c["name"], ticker=c.get("ticker"), exchange=c.get("exchange"),
                          listed=c.get("listed"), aliases_json="[]")
        db.add(company)
        db.flush()
    else:
        company.ticker = company.ticker or c.get("ticker")
        company.exchange = company.exchange or c.get("exchange")
        if company.listed is None or c.get("ticker"):
            company.listed = c.get("listed")
        if c["name"] != company.name:
            aliases = set(json.loads(company.aliases_json or "[]")) | {c["name"]}
            company.aliases_json = json.dumps(sorted(aliases), ensure_ascii=False)
    return company


# ---------------------------------------------------------------- main

def extract_episode(db, ep):
    transcript = db.query(Transcript).filter_by(episode_id=ep.id).first()
    if not transcript:
        raise RuntimeError("no transcript in database")
    podcast = db.get(Podcast, ep.podcast_id)

    segments = load_segments(transcript)
    ad_blocks = []
    if segments and AD_PREFILTER:
        segments, ad_blocks = remove_ads(segments)
        if ad_blocks:
            print(f"[extract] #{ep.id}: cut {len(ad_blocks)} ad block(s) locally "
                  f"({sum(b - a for a, b in ad_blocks)/60:.1f} min)")
    text = segments_to_text(segments) if segments else transcript.raw_text

    header = f"Podd: {podcast.name if podcast else '?'}\nAvsnitt: {ep.title}\n"
    if ep.published_at:
        header += f"Publicerat: {ep.published_at:%Y-%m-%d}\n"
    if ep.description:
        header += f"\nAVSNITTSBESKRIVNING (från podden):\n{ep.description}\n"
    chunks = chunk_text(text)
    results, usage = [], {"prompt_tokens": 0, "cache_hit_tokens": 0, "output_tokens": 0, "est_cost_usd": 0.0}
    for i, chunk in enumerate(chunks, 1):
        part = f"(Del {i} av {len(chunks)})\n" if len(chunks) > 1 else ""
        result, u = call_llm(header + part + "\nTRANSKRIBERING:\n" + chunk)
        results.append(result)
        for k in usage:
            usage[k] += u.get(k, 0)
    merged = merge_results(results)
    merged["ads_removed"] = [[a, b] for a, b in ad_blocks]  # cut locally (if AD_PREFILTER)
    merged["_usage"] = usage

    # Re-runs replace earlier output for this episode.
    db.query(EpisodeCompanyMention).filter_by(episode_id=ep.id).delete()
    db.query(EpisodeSummary).filter_by(episode_id=ep.id).delete()
    db.add(EpisodeSummary(
        episode_id=ep.id,
        summary_short="\n".join(f"• {t}" for t in merged["takeaways"]),
        summary_long=merged["summary"],
        key_points_json=json.dumps(merged["takeaways"], ensure_ascii=False),
        episode_type=merged["episode_type"],
        analysis_json=json.dumps(merged, ensure_ascii=False),
    ))

    seen = {}
    for c in merged["companies"]:
        company = find_or_create_company(db, c)
        if company.id in seen:
            continue
        m = EpisodeCompanyMention(
            episode_id=ep.id,
            company_id=company.id,
            sentiment=c["sentiment"],
            confidence=None,
            mention_count=count_mentions(text, c),
            first_mention_at=c["timestamp"],
            notes_json=json.dumps(c, ensure_ascii=False),
            action=c["action"],
            importance=c["importance"],
            conviction=c["conviction"],
        )
        db.add(m)
        seen[company.id] = m
    return len(seen), usage


def extract_pending(limit=None, episode_ids=None, force_now=False, podcast_ids=None):
    init_db()
    if EXTRACT_OFFPEAK_ONLY and is_peak() and not force_now:
        print("[extract] DeepSeek peak hours (01-04/06-10 UTC weekdays, double price) – "
              "skipping now, will run on the next off-peak run. Use --now to force.")
        return
    db = SessionLocal()
    total_cost = 0.0
    try:
        q = db.query(Episode)
        if episode_ids:
            q = q.filter(Episode.id.in_(episode_ids))
        else:
            q = q.filter(Episode.status == "transcribed").order_by(Episode.published_at.desc())
            if podcast_ids:
                q = q.filter(Episode.podcast_id.in_(podcast_ids))
        if limit:
            q = q.limit(limit)
        ids = [e.id for e in q.all()]

        for ep_id in ids:
            ep = db.get(Episode, ep_id)
            try:
                n, usage = extract_episode(db, ep)
                ep.status = "done"
                ep.error_message = None
                db.commit()
                total_cost += usage.get("est_cost_usd", 0)
                print(f"[extract] #{ep.id} {ep.title[:60]!r}: {n} companies, "
                      f"{usage.get('prompt_tokens', 0)} in / {usage.get('output_tokens', 0)} out tokens, "
                      f"~${usage.get('est_cost_usd', 0):.4f}")
            except Exception as e:
                db.rollback()
                ep = db.get(Episode, ep_id)
                ep.status = "error"
                ep.error_message = f"extract: {e}"
                db.commit()
                print(f"[extract] #{ep_id} failed: {e}")
        if ids:
            print(f"[extract] estimated DeepSeek cost this run: ~${total_cost:.4f}")
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Run DeepSeek summaries/company extraction")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--episode", type=int, nargs="*", help="re-extract specific episode ids")
    ap.add_argument("--now", action="store_true", help="run even during DeepSeek peak hours")
    a = ap.parse_args()
    extract_pending(limit=a.limit, episode_ids=a.episode, force_now=a.now)
