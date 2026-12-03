"""Find and cut ad/sponsor reads from a transcript before it goes to DeepSeek.

Swedish podcast ads are very formulaic ("avsnittet är sponsrat av...",
"använd koden ... för 20 % rabatt", "gå in på xyz.se"). We look for those
phrases, grow a block around them, and drop the block. Blocks are capped in
length so a real discussion is never cut by mistake; DeepSeek is also told to
ignore any ad that slips through.
"""
import re

# Phrases that on their own almost always mean an ad read.
STRONG = re.compile(
    r"(sponsra[ds]? av|sponsrat av|veckans sponsor|dagens sponsor|i samarbete med|"
    r"rabattkod|kampanjkod|använd koden|med koden|ange koden|"
    r"\d+\s*(%|procent) rabatt|rabatt på (ditt|din|första)|"
    r"(prova|testa) (det )?gratis|gratis i \d+ (dagar|veckor|månader)|\d+ dagar gratis|"
    r"betalt samarbete|annonsör|reklam(paus|inslag)|det här är en annons|"
    r"det här avsnittet (görs|är) i samarbete|presenteras av|stöttas av|"
    # the podcast's own promos: auctions, charity, events, merch, Patreon
    r"auktion(erar|era|eras|en)?\b|välgörenhet|går oavkortat till|insamling(en)?\b|"
    r"patreon|vår merch|köp (våra|vår) |biljetter (till|släpps)|livepodd)",
    re.IGNORECASE,
)

# Phrases that are typical in ads but also in normal talk; need two of them.
WEAK = re.compile(
    r"(gå in på|besök|ladda ner appen|i appen|länk(en)? i beskrivningen|erbjudande|"
    r"just nu får du|kampanj|registrera dig|skaffa|beställ|kostnadsfritt|"
    r"www\.|\b[\w-]+\.(se|com|nu|io)\b|provperiod|medlemskap|prenumeration|"
    r"lägg(er|a)? (ett )?bud|högsta budet|budgivning(en)?|vinn(er|a)? (en|ett)|anmäl dig|"
    r"pågår till|sista dagen)",
    re.IGNORECASE,
)

# Add phrases from your own podcasts here (regex, case-insensitive), e.g. a
# recurring sponsor name: r"montrose", r"lysa".
EXTRA_AD_PHRASES = []

MAX_BLOCK_SECONDS = 150   # never remove more than 2 minutes in one go
PAD_BEFORE = 5
PAD_AFTER = 2
MERGE_GAP = 45


def _score(text):
    """2 = strong ad phrase, 1 = one weak phrase, 0 = nothing."""
    if STRONG.search(text) or any(re.search(p, text, re.IGNORECASE) for p in EXTRA_AD_PHRASES):
        return 2
    weak = len(WEAK.findall(text))
    return 2 if weak >= 2 else (1 if weak == 1 else 0)


def find_ad_blocks(segments):
    """Return a list of (start, end) seconds that look like ad/promo reads."""
    scores = [_score(s.get("text", "")) for s in segments]

    # clusters of strong hits that are close together
    clusters = []  # [first_idx, last_idx, total_score]
    for i, sc in enumerate(scores):
        if sc < 2:
            continue
        if clusters and segments[i]["start"] - segments[clusters[-1][1]]["end"] <= MERGE_GAP:
            clusters[-1][1] = i
            clusters[-1][2] += sc
        else:
            clusters.append([i, i, sc])

    blocks = []
    for first, last, total in clusters:
        # grow forward over at most 2 trailing segments that still sound like
        # the promo ("...so place a bid!"). Never grow backwards, so normal talk
        # right before an ad (e.g. about a takeover bid) is kept.
        grown = 0
        while (grown < 2 and last + 1 < len(segments) and scores[last + 1] >= 1
               and segments[last + 1]["start"] - segments[last]["end"] <= 5):
            last += 1
            grown += 1
        a = max(0.0, segments[first]["start"] - PAD_BEFORE)
        b = segments[last]["end"] + PAD_AFTER
        b = min(b, a + MAX_BLOCK_SECONDS)
        if blocks and a <= blocks[-1][1]:
            blocks[-1] = (blocks[-1][0], round(max(b, blocks[-1][1]), 1))
        else:
            blocks.append((round(a, 1), round(b, 1)))
    return blocks


def remove_ads(segments):
    """Return (segments_without_ads, removed_blocks)."""
    blocks = find_ad_blocks(segments)
    if not blocks:
        return segments, []

    def in_block(seg):
        mid = (seg["start"] + seg["end"]) / 2
        return any(a <= mid <= b for a, b in blocks)

    kept = [s for s in segments if not in_block(s)]
    return kept, blocks
