"""
Checks on what the language model writes - used in TWO places:

  1. In production, as guardrails: a day paragraph or a translation that
     fails is thrown away and the safe version (template text / English) is
     shown instead. The user never sees the bad output.
  2. In the evaluations (evals/run_llm_evals.py), as metrics: the same
     functions count how often the model breaks each rule.

Same code for both, on purpose: the eval measures exactly what production
enforces, so "the model invented a place in 4% of paragraphs" means "4% of
paragraphs would have been replaced on the live site".

Every check here is deterministic - plain text rules, no second model call -
so it is cheap enough to run on every response and gives the same answer
every time.
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# Itinerary paragraphs
# ---------------------------------------------------------------------------
PRICE_RE = re.compile(r"(₹|\brs\.?\s*\d|\binr\b|\brupees?\b)", re.I)
WEATHER_RE = re.compile(
    r"\b(rain(?:y|s|ing|fall)?|drizzle|monsoon|showers?|forecast|sunny|cloudy|overcast|"
    r"humid(?:ity)?|umbrella|°c|degrees|thunderstorms?|chilly weather|weather)\b", re.I)
# A capitalised name ending in a "place word" - the same idea as inspire.py.
_PLACE_WORDS = (
    "fort|palace|mahal|temple|mandir|masjid|mosque|church|cathedral|gurudwara|sahib|"
    "lake|beach|falls|waterfall|ghat|market|bazaar|garden|gardens|bagh|park|"
    "cafe|café|museum|point|peak|hill|dam|caves?|valley|island|bridge|"
    "monastery|stupa|tomb|maqbara|minar|darwaza|gate|chowk|haveli|kund|tal|"
    "baoli|stepwell|observatory|memorial|sanctuary|zoo|square|restaurant|dhaba"
)
_WORD = r"[A-Z][\w'’\-]*"
_JOIN = r"(?:ka|ki|ke|of|the|de|da|di|e)"
NAMED_PLACE_RE = re.compile(
    rf"\b((?:{_WORD}\s+(?:{_JOIN}\s+)?){{1,4}}(?=[A-Z])(?i:{_PLACE_WORDS}))\b")
_STOPWORDS = {"the", "of", "ka", "ki", "ke", "de", "da", "di", "e", "and", "at", "in", "a"}
# Generic words that do not identify a place on their own.
_GENERIC = set(_PLACE_WORDS.replace("?", "").split("|")) | {"old", "new", "city", "main", "grand",
                                                            "great", "royal", "local", "famous"}


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOPWORDS}


def _distinctive(name: str) -> set[str]:
    return {w for w in _tokens(name) if w not in _GENERIC and len(w) > 2}


def _close(a: str, b: str) -> bool:
    """Spelling variants of one name: Amber/Amer, Qutb/Qutub, Jantar/Jantr."""
    from difflib import SequenceMatcher
    return len(a) >= 4 and len(b) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8


def invented_places(text: str, allowed: list[str] | set[str]) -> list[str]:
    """
    Named places in `text` that match nothing in `allowed`.

    "Amer Fort" matches an allowed "Amer Fort and Palace"; "Johari Bazaar" when
    the plan has no Johari is invented. A mention counts as known when one of
    its distinctive words (not "fort", "old", "city"...) appears in an allowed
    name, or is a close spelling of one ("Amber Fort" for "Amer Fort") -
    deliberately forgiving, so a good paragraph is not thrown away over spelling.
    """
    known: set[str] = set()
    for name in allowed or []:
        known |= _distinctive(name)
    found = []
    for m in NAMED_PLACE_RE.finditer(text or ""):
        mention = re.sub(r"\s+", " ", m.group(1)).strip()
        if mention.split()[0].lower() in {"day", "after", "before", "then", "start", "end"}:
            mention = " ".join(mention.split()[1:])
        words = _distinctive(mention)
        if not words:
            continue                      # "the Fort", "Old City Market" - nothing specific
        if words & known or any(_close(w, k) for w in words for k in known):
            continue
        if mention not in found:
            found.append(mention)
    return found


def _find(word: str, text_low: str, tokens: list[tuple[int, str]]) -> int:
    """Position of `word` (or a close spelling of it) in the text, or -1."""
    at = text_low.find(word)
    if at >= 0:
        return at
    for pos, token in tokens:
        if _close(word, token):
            return pos
    return -1


def _positions(text: str) -> tuple[str, list[tuple[int, str]]]:
    low = (text or "").lower()
    return low, [(m.start(), m.group(0)) for m in re.finditer(r"[a-z0-9]+", low)]


def stop_coverage(text: str, stops: list[dict]) -> float:
    """Share of the day's stops the paragraph mentions (by a distinctive word)."""
    if not stops:
        return 1.0
    low, tokens = _positions(text)
    hits = 0
    for stop in stops:
        words = sorted(_distinctive(stop.get("name", "")), key=len, reverse=True)
        if not words or any(_find(w, low, tokens) >= 0 for w in words[:2]):
            hits += 1
    return hits / len(stops)


def order_kept(text: str, stops: list[dict]) -> bool:
    """Stops that are mentioned appear in the planned order."""
    low, tokens = _positions(text)
    positions = []
    for stop in stops:
        words = sorted(_distinctive(stop.get("name", "")), key=len, reverse=True)[:2]
        spots = [p for p in (_find(w, low, tokens) for w in words) if p >= 0]
        if spots:
            positions.append(min(spots))
    return positions == sorted(positions)


def _known_names(day: dict, allowed: list[str] | None) -> list[str]:
    names = [s.get("name", "") for s in day.get("stops") or []] + list(allowed or [])
    if day.get("lunch"):
        names.append(day["lunch"].get("name", ""))
    return names + list(day.get("extra_ideas") or [])


def audit_paragraph(text: str, day: dict, allowed: list[str] | None = None) -> dict:
    """
    Everything we can check about one day's paragraph.

    `allowed`: names the paragraph may mention besides the day's own stops -
    the lunch spot, the hotel, "if you have time" ideas, cities, tips.
    Hard failures (the paragraph is replaced in production):
        empty, mentions a price, covers less than half the stops, invents a place.
    Soft signals (measured, not enforced):
        talks about the weather on a day not marked wettest, reorders stops.
    """
    stops = day.get("stops") or []
    names = _known_names(day, allowed)
    invented = invented_places(text, names)
    coverage = stop_coverage(text, stops)
    price = bool(PRICE_RE.search(text or ""))
    weather = bool(WEATHER_RE.search(text or "")) and not day.get("is_wettest")
    ordered = order_kept(text, stops)
    problems = []
    if not (text or "").strip():
        problems.append("empty")
    if price:
        problems.append("mentions a price")
    if stops and coverage < 0.5:
        problems.append(f"covers only {coverage:.0%} of the stops")
    if invented:
        problems.append("invents " + ", ".join(invented[:3]))
    return {"ok": not problems, "problems": problems, "coverage": round(coverage, 2),
            "invented": invented, "price": price, "weather": weather, "order_kept": ordered}


def repair_paragraph(text: str, day: dict, allowed: list[str] | None = None) -> tuple[str, list[str]]:
    """
    v34 (found by the LLM evals): most failing paragraphs are fine except for
    ONE bad sentence ("Entry is about Rs 500 each."). Throwing the whole
    paragraph away for that wastes good writing, so we first try dropping just
    the sentences that break a rule: a price, an invented place, or weather
    talk on a day that is not the wettest.

    Returns (repaired text, what was dropped). The caller re-runs
    audit_paragraph on the result and only uses it if it now passes
    (in particular it must still cover at least half the stops).
    """
    names = _known_names(day, allowed)
    kept, dropped = [], []
    for sentence in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        if not sentence:
            continue
        if PRICE_RE.search(sentence):
            dropped.append("a price")
        elif invented_places(sentence, names):
            dropped.append("a place not in the plan")
        elif WEATHER_RE.search(sentence) and not day.get("is_wettest"):
            dropped.append("weather talk")
        else:
            kept.append(sentence)
    return " ".join(kept), dropped


# ---------------------------------------------------------------------------
# Translations
# ---------------------------------------------------------------------------
SCRIPTS = {               # Unicode block each target language is written in
    "hi": (0x0900, 0x097F), "mr": (0x0900, 0x097F), "bn": (0x0980, 0x09FF),
    "pa": (0x0A00, 0x0A7F), "gu": (0x0A80, 0x0AFF), "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F),
}
_PLACEHOLDER_RE = re.compile(r"\{[a-z_]+\}")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)?\b", re.I)
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> list[str]:
    return sorted(n.replace(",", "") for n in _NUMBER_RE.findall(text or ""))


def translation_problems(source: str, output: str, lang: str) -> list[str]:
    """
    Why a translation must not be shown, or [] if it is fine.
    The prompt asks the model to keep numbers, times, rupee amounts and
    {placeholders} exactly; this checks that it did, and that the output is
    really in the target script and not suspiciously short or long.
    """
    problems = []
    out = output or ""
    if not out.strip():
        return ["empty"]
    if sorted(_PLACEHOLDER_RE.findall(source)) != sorted(_PLACEHOLDER_RE.findall(out)):
        problems.append("placeholders changed")
    if _numbers(source) != _numbers(out):
        problems.append("numbers changed")
    if sorted(t.replace(" ", "").upper() for t in _TIME_RE.findall(source)) != \
            sorted(t.replace(" ", "").upper() for t in _TIME_RE.findall(out)):
        problems.append("times changed")
    if ("₹" in source or re.search(r"\bRs\b", source)) and not ("₹" in out or "Rs" in out):
        problems.append("currency dropped")
    block = SCRIPTS.get(lang)
    letters = [ch for ch in out if ch.isalpha()]
    if block and letters and len(re.findall(r"[a-zA-Z]", source)) >= 12:
        native = sum(1 for ch in letters if block[0] <= ord(ch) <= block[1])
        if native / len(letters) < 0.3:
            problems.append("not in the target script")
    ratio = len(out) / max(1, len(source))
    if len(source) >= 20 and not 0.4 <= ratio <= 3.0:
        problems.append("length looks wrong")
    return problems
