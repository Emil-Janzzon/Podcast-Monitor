import calendar
import html
import re
from datetime import datetime, timezone
import feedparser

MAX_DESCRIPTION_CHARS = 5000


def _description(entry):
    """Show notes as plain text, line breaks kept (chapter lists are one per line).

    Feeds put them in `content` (often the fuller HTML version) and/or `summary`;
    take whichever is longer.
    """
    candidates = [c.get("value") or "" for c in entry.get("content") or []]
    candidates.append(entry.get("summary") or "")
    raw = max(candidates, key=len)
    if not raw.strip():
        return None
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:MAX_DESCRIPTION_CHARS] or None


def _to_datetime(struct_time):
    """feedparser gives UTC struct_time; store as naive UTC datetime."""
    if not struct_time:
        return None
    return datetime.fromtimestamp(calendar.timegm(struct_time), tz=timezone.utc).replace(tzinfo=None)


def _audio_url(entry):
    for enc in entry.get("enclosures", []) or []:
        if enc.get("type", "").startswith("audio") or enc.get("href", "").lower().split("?")[0].endswith((".mp3", ".m4a", ".aac", ".ogg", ".wav")):
            return enc.get("href")
    for link in entry.get("links", []) or []:
        if link.get("type", "").startswith("audio") or link.get("rel") == "enclosure":
            return link.get("href")
    return None


def parse_feed(url):
    """Return a list of episode dicts for a given RSS feed URL."""
    feed = feedparser.parse(url)
    if feed.get("bozo") and not feed.entries:
        raise RuntimeError(f"could not parse feed: {feed.get('bozo_exception')}")
    items = []
    for entry in feed.entries:
        audio_url = _audio_url(entry)
        items.append({
            "guid": entry.get("id") or entry.get("guid") or audio_url or entry.get("link"),
            "title": entry.get("title", "Untitled episode"),
            "published_at": _to_datetime(entry.get("published_parsed") or entry.get("updated_parsed")),
            "audio_url": audio_url,
            "description": _description(entry),
        })
    return items
