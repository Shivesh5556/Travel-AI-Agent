"""
Real flight fares and real hotel rates from Google Flights / Google Hotels,
through SerpApi (v35).

Why SerpApi (see docs/free_travel_apis.md for the full comparison):
  - Amadeus closed its free portal on 17 July 2026, Hotellook closed in
    October 2025, and Skyscanner/Booking.com/Expedia only take big partners.
  - Duffel's free test mode invents its prices (a pretend "Duffel Airways").
  - SerpApi's free plan gives 250 searches a MONTH, renewing every month,
    with live Google prices. Read-only: we show the price and link out to
    book; we never sell tickets.

How we keep inside 250 searches a month:
  1. Every answer is cached for SERPAPI_CACHE_SECONDS (30 min by default),
     keyed on the route/city and dates, so re-planning the same trip, the
     multi-city legs and chat edits do not spend new searches.
  2. Before searching we ask SerpApi's Account API how many searches are
     left (that call is free and not counted). Below SERPAPI_RESERVE we stop
     and the app quietly goes back to its estimates.
  3. Failed searches are not counted by SerpApi, and we never retry in a loop.

What we do NOT trust (lessons listed in the PDF and in SerpApi's own docs):
  - "200 OK" is not "good data": an empty list, an "error" field or a status
    other than Success all mean "no data".
  - Google can quietly change the dates or answer for a different place. We
    check the dates it echoes back, the airports on the flight, and that a
    hotel's map position is really near the destination.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date
from urllib.parse import quote_plus

import cache
import config
from tools import webclient
from tools.geo import haversine_km

SEARCH_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"

# A hotel more than this far from the destination centre is not "in" it:
# Google answered for somewhere else.
MAX_HOTEL_KM = 30
ACCOUNT_CHECK_SECONDS = 30 * 60

_quota = {"checked": 0.0, "left": None}


def enabled() -> bool:
    return bool(config.SERPAPI_API_KEY)


def _key(kind: str, **parts) -> str:
    """Cache key WITHOUT the API key in it."""
    blob = json.dumps({"k": kind, **parts}, sort_keys=True, default=str)
    return "serpapi:" + hashlib.sha256(blob.encode()).hexdigest()[:24]


async def searches_left() -> int | None:
    """
    Searches left this month, from the Account API (free, not counted).
    None when we cannot tell; then we allow the search, because SerpApi
    itself refuses politely when the plan is used up.
    """
    now = time.monotonic()
    if _quota["checked"] and now - _quota["checked"] < ACCOUNT_CHECK_SECONDS:
        return _quota["left"]
    data = await webclient.get_json(ACCOUNT_URL, {"api_key": config.SERPAPI_API_KEY},
                                    label="serpapi_account", ttl=60)
    left = None
    if isinstance(data, dict):
        for field in ("total_searches_left", "plan_searches_left"):
            if isinstance(data.get(field), int):
                left = data[field]
                break
    _quota.update(checked=now, left=left)
    return left


def _spent_one() -> None:
    if isinstance(_quota["left"], int):
        _quota["left"] -= 1


async def _search(params: dict, label: str, cache_key: str) -> dict | None:
    """One SerpApi search, cached, quota-checked and sanity-checked."""
    if not enabled():
        return None
    cached = await cache.get(cache_key)
    if cached is not None:
        return cached
    left = await searches_left()
    if left is not None and left <= config.SERPAPI_RESERVE:
        print(f"[serpapi] only {left} searches left this month - using estimates instead")
        return None
    data = await webclient.get_json(
        SEARCH_URL, {**params, "api_key": config.SERPAPI_API_KEY},
        label=label, ttl=1, timeout=max(config.HTTP_TIMEOUT, 25))
    if not isinstance(data, dict):
        return None
    _spent_one()
    status = (data.get("search_metadata") or {}).get("status")
    if data.get("error") or (status and status != "Success"):
        print(f"[serpapi] {label}: {data.get('error') or status} - using estimates instead")
        return None
    await cache.set(cache_key, data, config.SERPAPI_CACHE_SECONDS)
    return data


def _dates_match(data: dict, **expected) -> bool:
    """Google sometimes quietly 'fixes' dates. If it changed ours, the prices are for other days."""
    echoed = data.get("search_parameters") or {}
    return all(not echoed.get(k) or str(echoed.get(k)) == str(v) for k, v in expected.items())


def _minutes_to_text(minutes) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return ""
    return f"{minutes // 60}h {minutes % 60:02d}m"


def flights_link(origin: str, destination: str, depart_date: str) -> str:
    """A Google Flights search the traveller can open to book (no key needed)."""
    return ("https://www.google.com/travel/flights?q="
            + quote_plus(f"Flights from {origin} to {destination} on {depart_date} one way"))


# ---------------------------------------------------------------- flights
async def search_flights(origin_iata: str, destination_iata: str, depart_date: str,
                         passengers: int) -> list[dict]:
    """
    One-way economy fares for the whole group, cheapest first, in rupees.
    [] when SerpApi is off, out of searches, or the answer fails our checks.
    """
    if not (enabled() and origin_iata and destination_iata):
        return []
    passengers = max(1, int(passengers or 1))
    params = {"engine": "google_flights", "departure_id": origin_iata,
              "arrival_id": destination_iata, "outbound_date": depart_date, "type": "2",
              "adults": passengers, "travel_class": "1", "currency": "INR",
              "hl": "en", "gl": "in"}
    data = await _search(params, "serpapi_flights",
                         _key("flights", o=origin_iata, d=destination_iata,
                              date=depart_date, n=passengers))
    if not data or not _dates_match(data, outbound_date=depart_date):
        return []
    return parse_flights(data, origin_iata, destination_iata, depart_date, passengers)


def parse_flights(data: dict, origin_iata: str, destination_iata: str, depart_date: str,
                  passengers: int) -> list[dict]:
    insights = data.get("price_insights") or {}
    level = insights.get("price_level")
    typical = insights.get("typical_price_range") or []
    insight_note = ""
    if level:
        insight_note = f"Google says this fare is {level} for this route"
        if len(typical) == 2:
            insight_note += f" (usually Rs {typical[0]:,}-{typical[1]:,})"
    link = (data.get("search_metadata") or {}).get("google_flights_url") or \
        flights_link(origin_iata, destination_iata, depart_date)

    offers, seen = [], set()
    for group in (data.get("best_flights") or []) + (data.get("other_flights") or []):
        legs = group.get("flights") or []
        price = group.get("price")
        if not legs or not isinstance(price, (int, float)) or price <= 0:
            continue
        first, last = legs[0], legs[-1]
        # Google may answer with a nearby airport. Then it is not our route.
        if (first.get("departure_airport") or {}).get("id") != origin_iata or \
                (last.get("arrival_airport") or {}).get("id") != destination_iata:
            continue
        depart = str((first.get("departure_airport") or {}).get("time") or "")
        if depart[:10] and depart[:10] != depart_date:
            continue
        airlines = list(dict.fromkeys(leg.get("airline", "") for leg in legs if leg.get("airline")))
        codes = " + ".join(leg.get("flight_number", "") for leg in legs if leg.get("flight_number"))
        if (codes, depart) in seen:
            continue
        seen.add((codes, depart))
        total = int(round(price))
        stops = len(legs) - 1
        offers.append({
            "mode": "flight",
            "provider": "google_flights",
            "carrier": " / ".join(airlines) or "Flight",
            "code": codes,
            "depart": depart[11:16],
            "arrive": str((last.get("arrival_airport") or {}).get("time") or "")[11:16],
            "duration": _minutes_to_text(group.get("total_duration")),
            "stops": "Non-stop" if stops == 0 else f"{stops} stop" + ("s" if stops > 1 else ""),
            "per_person_inr": round(total / passengers),
            "total_inr": total,
            "currency": "INR",
            "price_is_estimate": False,
            "price_level": level or "",
            "typical_price_range": typical if len(typical) == 2 else [],
            "price_insight": insight_note,
            "book_url": link,
            "book_label": "Check and book on Google Flights",
            "source": "Google Flights via SerpApi (live fare, checked "
                      + date.today().isoformat() + ")",
        })
    offers.sort(key=lambda o: o["total_inr"])
    return offers[:8]


# ---------------------------------------------------------------- hotels
async def search_hotels(city: str, lat: float, lon: float, check_in: str, check_out: str,
                        adults: int = 2) -> list[dict]:
    """
    Live nightly rates for hotels in `city`, for ONE room (2 adults, or 1 if
    travelling alone). price_for_group multiplies by the rooms needed.
    """
    if not enabled():
        return []
    room_adults = 1 if int(adults or 1) <= 1 else 2
    params = {"engine": "google_hotels", "q": f"hotels in {city}, India",
              "check_in_date": check_in, "check_out_date": check_out,
              "adults": room_adults, "currency": "INR", "hl": "en", "gl": "in"}
    data = await _search(params, "serpapi_hotels",
                         _key("hotels", c=city.lower().strip(), i=check_in, o=check_out,
                              a=room_adults))
    if not data or not _dates_match(data, check_in_date=check_in, check_out_date=check_out):
        return []
    return parse_hotels(data, city, lat, lon)


def _extracted(rate: dict | None) -> int | None:
    rate = rate or {}
    for field in ("extracted_lowest", "extracted_before_taxes_fees", "extracted_display_price"):
        value = rate.get(field)
        if isinstance(value, (int, float)) and value > 0:
            return int(round(value))
    return None


def parse_hotels(data: dict, city: str, lat: float, lon: float) -> list[dict]:
    out = []
    for prop in data.get("properties") or []:
        name = (prop.get("name") or "").strip()
        nightly = _extracted(prop.get("rate_per_night"))
        gps = prop.get("gps_coordinates") or {}
        plat, plon = gps.get("latitude"), gps.get("longitude")
        if not name or not nightly or not isinstance(plat, (int, float)) or not isinstance(plon, (int, float)):
            continue
        km = haversine_km(lat, lon, plat, plon)
        if km > MAX_HOTEL_KM:
            # Google answered for another place (it does this silently).
            continue
        stars = prop.get("extracted_hotel_class")
        kind = "hotel"
        text = f"{prop.get('type', '')} {name}".lower()
        if "hostel" in text:
            kind = "hostel"
        elif re.search(r"vacation rental|apartment|villa|homestay", text):
            kind = "apartment"
        elif "resort" in text:
            kind = "resort"
        elif re.search(r"guest ?house|inn\b|lodge", text):
            kind = "guest_house"
        out.append({
            "name": name,
            "kind": kind.replace("_", " "),
            "area": city.title(),
            "address": "",
            "website": prop.get("link") or "",
            "stars": int(stars) if isinstance(stars, (int, float)) and stars else 3,
            "stars_tagged": isinstance(stars, (int, float)) and bool(stars),
            "rating": prop.get("overall_rating"),
            "reviews": prop.get("reviews"),
            "source_count": 1,
            "lat": plat,
            "lon": plon,
            "price_per_night_inr": nightly,
            "price_is_estimate": False,
            "live_rate": True,
            "book_url": prop.get("link") or maps_link(name, city),
            "book_label": "Check rooms and book",
            "source": "Google Hotels via SerpApi (live rate for your dates, checked "
                      + date.today().isoformat() + ")",
        })
    return out


def maps_link(name: str, city: str) -> str:
    """Google Maps search for a property (official Maps URLs format, no key)."""
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(f"{name}, {city}")
