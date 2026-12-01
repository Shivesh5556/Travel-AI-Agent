"""
Plan a trip from an Instagram Reel (or a YouTube Short, or any caption).

Most Indian trips start with a Reel: "5 cafes in Kasol you can't miss".
This turns that into a filled-in trip form: the destination, and the places
from the video as "Must visit ..." notes, which the planner already obeys.

Honest limits, said in the UI too:
  * Instagram hides most captions from servers unless you are logged in, so
    reading the link often fails. Pasting the caption ALWAYS works, and it is
    what we ask for when the link cannot be read.
  * We read the caption, not the video. Places only shown on screen are not
    seen.
  * The names found are suggestions. The planner still has to find each
    place in its map data; anything it cannot find is not invented.

Safety: the server fetches ONLY https links on Instagram / YouTube hosts,
never follows a redirect to anywhere else, and reads at most 1.5 MB. That
stops the endpoint being used to make the server call arbitrary addresses.
"""

from __future__ import annotations

import html
import json
import re
from urllib.parse import urlsplit

import httpx

import config
import llm
from tools import geo

ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com",
                 "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
MAX_BYTES = 1_500_000
MAX_TEXT = 2200            # Instagram's own caption limit

# Words that make a capitalised phrase look like a PLACE, for the rule reader.
PLACE_WORDS = (
    "fort|palace|mahal|temple|mandir|masjid|mosque|church|cathedral|gurudwara|sahib|"
    "lake|beach|falls|waterfall|ghat|ghats|market|bazaar|garden|gardens|bagh|park|"
    "cafe|café|museum|point|peak|hill|hills|dam|caves?|valley|pass|island|bridge|"
    "monastery|gompa|stupa|tomb|maqbara|minar|darwaza|gate|chowk|street|village|"
    "trek|trail|viewpoint|baoli|stepwell|haveli|bhawan|kund|tal|sarovar|kothi|niwas|"
    # v34, found by the Reel eval: names it used to miss
    "jhula|ashram|gali|drive|pagoda|estate|town|la|gateway"
)
# A name = capitalised words (small joining words like "ka", "of" allowed in
# the middle), ending in a place word that is itself capitalised. Matching is
# case-SENSITIVE on purpose: otherwise "and" or "aur" would count as part of a
# name and "Panna Meena Ka Kund and Jal Mahal" would come out as one place.
_WORD = r"[A-Z][\w'’\-]*"
_JOIN = r"(?:ka|ki|ke|of|the|de|da|di|e)"
PLACE_RE = re.compile(
    rf"\b((?:{_WORD}\s+(?:{_JOIN}\s+)?){{0,4}}(?=[A-Z])(?i:{PLACE_WORDS}))\b")
# v34: names where the place word comes FIRST ("Lake Pichola", "Gateway of India").
PLACE_FIRST_RE = re.compile(r"\b((?:Lake|Mount|Gateway of|Fort)\s+[A-Z][\w'’\-]+)")
CAPITALISED = re.compile(r"^[A-Z]")
DAYS_RE = re.compile(r"\b(\d{1,2})\s*(?:days?\b|d\s*\d{1,2}\s*n\b)", re.IGNORECASE)


class InspireError(ValueError):
    """A problem the user can fix (shown as-is)."""


def check_url(url: str) -> str:
    """Only https Instagram / YouTube links. Returns the cleaned URL."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in ALLOWED_HOSTS:
        raise InspireError("Paste an Instagram Reel or YouTube link (https://...), or paste the caption.")
    if parts.username or parts.password or (parts.port not in (None, 443)):
        raise InspireError("That link looks unusual. Paste the caption instead.")
    return url


def _meta(page: str, name: str) -> str:
    for pattern in (rf'<meta[^>]+property=["\']{name}["\'][^>]+content=["\']([^"\']*)',
                    rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']{name}["\']',
                    rf'<meta[^>]+name=["\']{name}["\'][^>]+content=["\']([^"\']*)'):
        m = re.search(pattern, page, re.IGNORECASE)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


async def fetch_caption(url: str) -> str:
    """The caption/title behind a link, or "" when the site will not say."""
    url = check_url(url)
    host = (urlsplit(url).hostname or "").lower()
    headers = {"User-Agent": config.USER_AGENT, "Accept": "text/html,application/json"}
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False, headers=headers) as client:
            if "youtu" in host:
                # YouTube's public oEmbed gives the title without scraping.
                response = await client.get("https://www.youtube.com/oembed",
                                            params={"url": url, "format": "json"})
                if response.status_code == 200 and len(response.content) <= MAX_BYTES:
                    data = response.json()
                    return f"{data.get('title', '')} {data.get('author_name', '')}".strip()
                return ""
            response = await client.get(url)
            if response.status_code != 200 or len(response.content) > MAX_BYTES:
                return ""          # a redirect (usually to the login page) or an error
            page = response.text
    except (httpx.HTTPError, ValueError):
        return ""
    text = _meta(page, "og:description") or _meta(page, "description") or _meta(page, "og:title")
    # Instagram prefixes captions with "123 likes, 4 comments - user on date:"
    text = re.sub(r"^[\d,.KMk]+\s+likes?,\s*[\d,.KMk]+\s+comments?\s*-\s*[^:]{0,80}:\s*", "", text)
    if re.search(r"log ?in|sign ?up|create an account", text, re.IGNORECASE) and len(text) < 160:
        return ""
    return text.strip(' "“”')


# ---------------------------------------------------------------------------
# Reading places out of the text
# ---------------------------------------------------------------------------
def find_city(text: str) -> str | None:
    """The first known city named in the text or its hashtags."""
    low = text.lower()
    tags = " ".join(re.findall(r"#(\w+)", low))
    best = None
    for city in sorted(geo.KNOWN_CITIES, key=len, reverse=True):
        for source in (low, tags):
            m = re.search(rf"\b{re.escape(city)}\b", source)
            if m and (best is None or (source is low and m.start() < best[0])):
                best = (m.start() if source is low else 10**6, city)
    if not best:
        return None
    name = best[1]
    return {"new delhi": "Delhi", "bangalore": "Bengaluru", "panaji": "Goa",
            "port blair": "Andaman"}.get(name, name.title())


def parse_rules(text: str) -> dict:
    """Plain rules: known cities, and capitalised phrases ending in a place word."""
    text = (text or "")[:MAX_TEXT]
    city = find_city(text)
    places, seen = [], set()
    found = [(m.start(), m.group(1)) for m in PLACE_RE.finditer(text) if len(m.group(1).split()) >= 2]
    found += [(m.start(), m.group(1)) for m in PLACE_FIRST_RE.finditer(text)
              if not any(m.start() <= s < m.end() or s <= m.start() < s + len(g) for s, g in found)]
    for _, raw in sorted(found):
        name = re.sub(r"\s+", " ", raw).strip(" -'’")
        # Keep real names: they start with a capital and are not just "the cafe".
        if not CAPITALISED.match(name) or len(name) < 4 or len(name.split()) < 2:
            continue
        key = name.lower()
        if city and key == city.lower():
            continue
        if key not in seen:
            seen.add(key)
            places.append(name)
    days = None
    m = DAYS_RE.search(text)
    if m and 1 <= int(m.group(1)) <= 21:
        days = int(m.group(1))
    return {"destination_city": city, "places": places[:10], "days": days}


LLM_PROMPT = """Read a travel Reel caption about India. Return ONLY JSON:
{"destination_city": "<the one Indian city or region the trip is based in, or null>",
 "places": ["<specific named places to visit: forts, cafes, temples, beaches, viewpoints...>"],
 "days": <number of days if the caption says, else null>}
Rules: only places actually named in the caption, spelled as written. No generic words
("cafes", "street food"). At most 10 places. If the caption is not about a trip in India,
return {"destination_city": null, "places": [], "days": null}."""


async def read_places(text: str) -> dict:
    """Model first (it understands Hinglish and odd formatting), rules as the net."""
    rules = parse_rules(text)
    if not config.LLM_ENABLED:
        return {**rules, "via": "rules"}
    try:
        raw = await llm.ask_json(LLM_PROMPT, text[:MAX_TEXT], temperature=0.0, label="llm_reel")
    except Exception as e:
        print(f"[inspire] model could not read the caption ({type(e).__name__}), using rules")
        return {**rules, "via": "rules"}
    places = [re.sub(r"\s+", " ", str(p)).strip()[:60] for p in (raw or {}).get("places") or []
              if isinstance(p, str) and 3 <= len(p.strip()) <= 60]
    # The model may only return names that really appear in the caption.
    low = text.lower()
    places = [p for p in places if p.lower() in low][:10]
    city = (raw or {}).get("destination_city")
    city = city.strip()[:60] if isinstance(city, str) and city.strip() else None
    days = (raw or {}).get("days")
    days = days if isinstance(days, int) and 1 <= days <= 21 else None
    # v34 (found by the Reel eval): the model sometimes drops a place the
    # rules spotted. Keep the model's list and add any rule find it missed.
    import llm_checks
    for extra in rules["places"]:
        words = llm_checks._distinctive(extra)
        if not any(words & llm_checks._distinctive(p) for p in places) and len(places) < 10:
            places.append(extra)
    return {"destination_city": city or rules["destination_city"],
            "places": places or rules["places"], "days": days or rules["days"],
            "via": "model" if places or city else "rules"}


def as_notes(places: list[str]) -> str:
    """One "Must visit X." per place: the notes reader picks each one up."""
    return " ".join(f"Must visit {p}." for p in places)[:480]


async def inspire(url: str | None, text: str | None) -> dict:
    caption, source = "", "text"
    if url:
        caption = await fetch_caption(url)
        source = "link"
    combined = " ".join(part for part in (caption, text or "") if part).strip()
    if not combined:
        if url:
            raise InspireError("Instagram did not share this Reel's caption with us (it usually hides "
                               "them unless you are logged in). Open the Reel, copy the caption, and "
                               "paste it in the box.")
        raise InspireError("Paste a Reel link or its caption.")
    found = await read_places(combined)
    if not found["places"] and not found["destination_city"]:
        raise InspireError("We could not spot a city or any named places in that caption. "
                           "Try pasting the part of the caption that lists the places.")
    return {**found, "notes": as_notes(found["places"]), "source": source,
            "caption": combined[:400]}
