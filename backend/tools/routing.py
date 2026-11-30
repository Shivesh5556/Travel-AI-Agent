"""
Real road travel time between the stops of each day.

The day planner groups and orders places with straight-line distances,
which is the right tool for that job (fast, no API calls). But it then
TIMES the day with a guess - about 20 km/h through town on the straight
line. In a hill town that is badly wrong: 5 km on the map can be 40 minutes
of hairpin bends, so days looked lighter than they really were.

After the days are built, this asks Geoapify's routing API (the same free
key the attractions search already uses) for the real driving route of each
day - hotel -> stop 1 -> stop 2 -> ... -> hotel - one request per day, and
writes the real minutes onto every stop:

    stop["drive_min"]  = 23        minutes from the previous point
    stop["road_km"]    = 8.4       road kilometres, not straight-line
    stop["drive_from"] = "Amer Fort"   the point it was measured from
    day["drive_minutes"], day["drive_source"] = "road route (Geoapify)"

If a day turns out longer than its free hours once the real driving is
counted, the least important stop (never a must-see) moves to the day's
"if you have time" list. With no key, or if the API fails, nothing changes:
the day keeps the planner's own estimate and says so.
"""

import asyncio

import config
import dayplanner
from tools import webclient
from tools.geo import haversine_km

ROUTING_URL = "https://api.geoapify.com/v1/routing"
SOURCE_LIVE = "road route (Geoapify)"
SOURCE_ESTIMATE = "estimated from distance"
SLACK_HOURS = 0.5        # the same half-hour tolerance the planner uses
MAX_TRIMS_PER_DAY = 2


async def road_legs(points: list[tuple[float, float]]) -> list[dict] | None:
    """
    [(lat, lon), ...] in visiting order -> one {"km", "minutes"} per leg,
    or None when we have no key or the service did not answer properly.
    """
    if not config.GEOAPIFY_ENABLED or len(points) < 2:
        return None
    waypoints = "|".join(f"{lat:.6f},{lon:.6f}" for lat, lon in points)
    data = await webclient.get_json(
        ROUTING_URL,
        params={"waypoints": waypoints, "mode": "drive", "format": "json",
                "units": "metric", "apiKey": config.GEOAPIFY_API_KEY},
        label="geoapify_routing", ttl=7 * 24 * 3600, timeout=12.0)
    try:
        legs = data["results"][0]["legs"]
    except (TypeError, KeyError, IndexError):
        return None
    if len(legs) != len(points) - 1:
        return None
    out = []
    for leg in legs:
        try:
            out.append({"km": round(float(leg["distance"]) / 1000, 1),
                        "minutes": max(1, round(float(leg["time"]) / 60))})
        except (KeyError, TypeError, ValueError):
            return None
    return out


def _estimate_legs(points: list[tuple[float, float]]) -> list[dict]:
    """The planner's own model, written out leg by leg (used without a key)."""
    out = []
    for (a_lat, a_lon), (b_lat, b_lon) in zip(points, points[1:]):
        straight = haversine_km(a_lat, a_lon, b_lat, b_lon)
        factor, hours = 1.3, straight / 20.0
        if straight > 3:
            factor, speed = dayplanner.road_params((a_lat, a_lon), [{"lat": b_lat, "lon": b_lon}])
            hours = straight * factor / speed
        out.append({"km": round(straight * factor, 1), "minutes": max(1, round(hours * 60))})
    return out


async def _measure_day(day: dict, hotel: tuple[float, float]) -> None:
    stops = day.get("stops") or []
    if not stops:
        return
    for _ in range(MAX_TRIMS_PER_DAY + 1):
        points = [hotel] + [(s["lat"], s["lon"]) for s in stops] + [hotel]
        legs = await road_legs(points)
        live = legs is not None
        if not live:
            legs = _estimate_legs(points)
        previous = "__stay__"
        for stop, leg in zip(stops, legs):
            stop["drive_min"] = leg["minutes"]
            stop["road_km"] = leg["km"]
            stop["drive_live"] = live
            # Which point this time is measured FROM. If the traveller later
            # reorders the day in the browser, the time no longer applies and
            # the page falls back to its own estimate (lib/itinerary.js).
            stop["drive_from"] = previous
            previous = stop.get("name", "")
        drive_minutes = sum(leg["minutes"] for leg in legs)
        day["drive_minutes"] = drive_minutes
        day["return_drive_min"] = legs[-1]["minutes"]
        day["return_drive_from"] = stops[-1].get("name", "")
        day["drive_source"] = SOURCE_LIVE if live else SOURCE_ESTIMATE
        if not live:
            return          # keep the planner's own hours; nothing new learned

        visits = sum(float(s.get("visit_hours", 1.5)) for s in stops)
        hours = round(visits + drive_minutes / 60.0, 1)
        day["hours"] = hours
        day["total_km"] = round(sum(leg["km"] for leg in legs), 1)
        day["return_km"] = legs[-1]["km"]

        available = day.get("available_hours")
        if available is None or hours <= float(available) + SLACK_HOURS or len(stops) <= 1:
            return
        # Too long once real roads are counted: move the least important stop.
        removable = [s for s in stops if not s.get("must_see")]
        if not removable:
            return
        drop = min(removable, key=lambda s: s.get("score") or 0)
        stops = [s for s in stops if s is not drop]
        day["stops"] = stops
        day.setdefault("extra_ideas", [])
        if drop["name"] not in day["extra_ideas"]:
            day["extra_ideas"].insert(0, drop["name"])
        day.setdefault("notes", [])
        if isinstance(day["notes"], list):
            day["notes"].append(f"Moved {drop['name']} to 'if you have time': with real road "
                                f"times this day was {hours:g}h for {float(available):g} free hours.")


async def attach_drive_times(days: list[dict], hotel: tuple[float, float]) -> dict:
    """Measure every day (in parallel). Returns a short summary for the event log."""
    await asyncio.gather(*(_measure_day(day, hotel) for day in days or []))
    live = sum(1 for d in days or [] if d.get("drive_source") == SOURCE_LIVE)
    moved = sum(1 for d in days or [] for n in (d.get("notes") or [])
                if isinstance(n, str) and n.startswith("Moved ") and "real road" in n)
    return {"days_routed": live, "days": len(days or []), "stops_moved": moved}
