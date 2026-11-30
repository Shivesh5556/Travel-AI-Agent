"""
Multi-city trips: Delhi -> Agra -> Jaipur -> Delhi on ONE budget.

The single-city agent (agent/loop.py) is good at one thing: given a trip and
a budget, find transport, a stay and days that fit, or say honestly that
they cannot. A multi-city trip is a chain of those, so this module does not
re-implement any planning. It is a coordinator:

  1. Price the ride HOME first (last city -> home) and set that money aside,
     so the last city cannot spend it.
  2. Split the rest between the cities by how much each one will need:
     nights x (daily costs in that city + an estimated hotel night there).
     Expensive Mumbai nights get more than cheap Varanasi nights.
  3. Plan city 1 with its share (home -> city 1), then city 2 (city 1 ->
     city 2) and so on. Each leg is an ordinary TripRequest through the full
     agent - notes, critic, repair, tickets, road times, everything.
  4. Each leg was priced as a round trip (that is how the single-city
     solver thinks); we keep only the one-way fare, and whatever a leg did
     not spend rolls over to the cities after it.
  5. Add it all up into one budget that the same critic checks.

If a city cannot fit even its share, the whole trip stops with a reason and
the amount that city needed - the same honesty as a single-city trip.
"""

from __future__ import annotations

import math
import time

from agent import events
from schemas import MultiCityRequest
from tools import budget as budget_tool
from tools import stays, transport

LINE_BETWEEN = "Getting between cities"
LINE_HOME = "Getting home"
SINGLE_LEG_LINE = "Getting there and back"


def leg_weight(city: str, nights: int, travelers: int) -> float:
    """Roughly what one city will cost: nights x (people's daily costs + rooms)."""
    rooms = math.ceil(travelers / 2)
    nightly_room = stays.estimate_price("hotel", 3, city)
    return nights * (budget_tool.per_day("normal", city) * travelers + nightly_room * rooms)


def choose_home_ride(options: list[dict], style: str) -> dict | None:
    """Same spirit as the single-city styles: budget = cheapest, comfort = fly."""
    if not options:
        return None
    cheapest = min(options, key=lambda o: o["total_inr"])
    flights = [o for o in options if o.get("mode") == "flight"]
    if style == "comfort" and flights:
        return min(flights, key=lambda o: o["total_inr"])
    if style == "balanced" and flights:
        best_flight = min(flights, key=lambda o: o["total_inr"])
        if best_flight["total_inr"] <= cheapest["total_inr"] * 1.3:
            return best_flight
    return cheapest


def _retotal(result: dict) -> dict:
    """Work out subtotal, buffer, total and fit again after a line changed."""
    lines = result["lines"]
    pct = float(result.get("buffer_percent", budget_tool.BUFFER_PERCENT))
    subtotal = sum(int(l["amount_inr"]) for l in lines if not l["label"].startswith("Buffer"))
    buffer = int(subtotal * pct / 100)
    for line in lines:
        if line["label"].startswith("Buffer"):
            line["amount_inr"] = buffer
    total = subtotal + buffer
    budget_inr = int(result["budget_inr"])
    result.update(subtotal_inr=subtotal, buffer_inr=buffer, total_inr=total,
                  fits=total <= budget_inr, over_by_inr=max(0, total - budget_inr),
                  left_over_inr=max(0, budget_inr - total),
                  per_person_inr=round(total / max(1, int(result.get("travelers") or 1))),
                  per_day_inr=round(total / max(1, int(result.get("days") or 1))))
    return result


def to_one_way(plan: dict) -> None:
    """
    A leg's plan counts its fare twice ("there and back"). In a chain of
    cities you only go there; the next leg is the next journey. Keep the
    one-way fare and re-add the budget.
    """
    ride = plan.get("transport")
    result = plan.get("budget")
    if not ride or not result:
        return
    one_way = int(ride.get("one_way_total_inr", ride.get("total_inr", 0)))
    people = max(1, int(ride.get("travelers") or 1))
    ride.update(return_total_inr=one_way, return_per_person_inr=round(one_way / people),
                one_way_leg=True, return_price_is_estimate=False,
                return_fare_note="One way: the next city's journey is planned separately.")
    for option in plan.get("transport_options") or []:
        if option and "one_way_total_inr" in option:
            option.update(return_total_inr=option["one_way_total_inr"], one_way_leg=True)
    result["lines"][0].update(label="Getting there", amount_inr=one_way)
    _retotal(result)
    plan["fits"] = result["fits"]


def hand_over(day: dict, next_city: str, next_first_day: dict) -> list[str]:
    """
    The day you move between cities appears in BOTH legs: as the last day of
    city A and the first day of city B. City B's plan already times your
    arrival as if you left A that morning (6 AM by road or rail, the flight's
    time, or overnight the evening before). City A's plan, on its own, thought
    you would sightsee there and leave in the evening. Both cannot be true, so
    A's last day becomes a travel morning and its stops move to "if you have
    time" - one consistent story. Returns the names that were moved.
    """
    moved = [stop.get("name", "") for stop in day.get("stops") or []]
    day["extra_ideas"] = moved + [n for n in day.get("extra_ideas") or [] if n not in moved]
    day.update(stops=[], hours=0, elapsed_hours=0, total_km=0, return_km=0, day_trip=None,
               lunch=None, available_hours=0.0, travel_day=True)
    arrival = (next_first_day.get("travel_note") or "").strip()
    day["travel_note"] = f"Travel day: check out and head to {next_city}. {arrival}".strip()
    day["description"] = (f"Check out and travel to {next_city}."
                          + (f" If your ride leaves later, {', '.join(moved[:2])} could fit in first."
                             if moved else ""))
    return moved


def fit_last_day_to_home_ride(day: dict, home: dict, num_days: int, base: dict) -> list[str]:
    """
    The last city's plan timed its final day for a ride back to the PREVIOUS
    city. The real journey is the ride home. Re-time that day for it and move
    the least important stops out until the day fits - measured with the day
    planner's own clock, the same one the critic checks with.
    """
    import dayplanner
    window = dayplanner.day_windows(num_days, home)[-1]
    day["travel_note"] = window["travel_note"]
    available = min(float(day.get("available_hours") or 0), window["available_hours"]) \
        if window["available_hours"] < float(day.get("available_hours") or 0) else window["available_hours"]
    day["available_hours"] = available
    lat, lon = base.get("lat"), base.get("lon")
    stops = list(day.get("stops") or [])
    if lat is None or not stops:
        return []

    def elapsed(current):
        ordered = dayplanner.order_for_the_day(current, lat, lon)
        return ordered, dayplanner.day_elapsed_hours(
            ordered, lat, lon, day.get("start_hour", dayplanner.DAY_START_HOUR), bool(day.get("lunch")))

    moved = []
    ordered, hours = elapsed(stops)
    while stops and hours > available:
        removable = [st for st in stops if not st.get("must_see")] or stops
        drop = min(removable, key=lambda st: st.get("score") or 0)
        stops = [st for st in stops if st is not drop]
        moved.append(drop.get("name", ""))
        ordered, hours = elapsed(stops) if stops else ([], 0.0)
    if moved:
        day["stops"] = ordered
        day["extra_ideas"] = moved + [n for n in day.get("extra_ideas") or [] if n not in moved]
        if ordered:
            dayplanner.refresh_day(day, lat, lon)
            day["lunch"] = day.get("lunch")
        else:
            day.update(hours=0, total_km=0, return_km=0, day_trip=None, lunch=None)
        day["elapsed_hours"] = round(hours, 2)
    return moved


def combine_budget(legs: list[dict], home: dict | None, home_buffer: int,
                   budget_inr: int, travelers: int, days: int) -> dict:
    """One budget for the whole trip, built only from the legs' own numbers."""
    def line_sum(prefix: str) -> int:
        return sum(int(l["amount_inr"]) for leg in legs for l in leg["plan"]["budget"]["lines"]
                   if l["label"].startswith(prefix))

    nights = sum(leg["nights"] for leg in legs)
    lines = [
        {"label": LINE_BETWEEN, "amount_inr": line_sum("Getting there")},
        {"label": f"Stay ({nights} nights)", "amount_inr": line_sum("Stay")},
        {"label": "Food", "amount_inr": line_sum("Food")},
        {"label": "Local transport", "amount_inr": line_sum("Local transport")},
        {"label": budget_tool.TICKETS_LABEL, "amount_inr": line_sum(budget_tool.TICKETS_LABEL)},
    ]
    if home:
        lines.insert(1, {"label": LINE_HOME, "amount_inr": int(home["total_inr"])})
    subtotal = sum(l["amount_inr"] for l in lines)
    buffer = line_sum("Buffer") + home_buffer
    pct = round(buffer * 100 / subtotal, 1) if subtotal else 0
    lines.append({"label": f"Buffer ({pct:g}%)", "amount_inr": buffer})
    total = subtotal + buffer
    styles = {leg["plan"]["budget"].get("style") for leg in legs}
    return {
        "style": styles.pop() if len(styles) == 1 else "mixed",
        "lines": lines, "subtotal_inr": subtotal, "buffer_inr": buffer, "buffer_percent": pct,
        "total_inr": total, "budget_inr": budget_inr, "fits": total <= budget_inr,
        "over_by_inr": max(0, total - budget_inr), "left_over_inr": max(0, budget_inr - total),
        "per_person_inr": round(total / max(1, travelers)), "per_day_inr": round(total / max(1, days)),
        "travelers": travelers, "days": days,
        "daily_basis": {"note": "Daily costs follow each city's own price level."},
        "by_city": [{"city": leg["city"], "nights": leg["nights"],
                     "total_inr": leg["plan"]["budget"]["total_inr"],
                     "share_inr": leg["share_inr"]} for leg in legs],
    }


def _failed(reason: str, legs: list[dict], minimum: int | None, started: float) -> dict:
    return {"ok": False, "multi_city": True, "reason": reason,
            "minimum_needed_inr": minimum,
            "legs": [{k: v for k, v in leg.items() if k != "plan"} for leg in legs],
            "meta": {"ms": round((time.perf_counter() - started) * 1000, 1)}}


async def plan_multi(trip_id: str, req: MultiCityRequest) -> dict:
    """Plan every city, then put the trip together. Returns one plan dict."""
    from agent.loop import _with_return_fare, plan_trip

    started = time.perf_counter()
    events.open_stream(trip_id)
    await events.emit(trip_id, "start",
                      f"Planning a {len(req.stops)}-city trip: {req.route_text}, "
                      f"{req.total_nights} nights, budget Rs {req.budget_inr:,}")

    # ---------- 1: the ride home, priced first and set aside ----------
    home, home_reserved = None, 0
    if req.return_home:
        last = req.stops[-1].city
        options = await transport.all_transport_options(
            last, req.source_city, req.end_date.isoformat(), req.travelers)
        home = choose_home_ride(options, req.travel_style)
        if home is None:
            return _failed(f"Could not find any way back from {last} to {req.source_city}.",
                           [], None, started)
        home = dict(home)
        home_reserved = int(home["total_inr"] * (1 + budget_tool.full_buffer_percent(last) / 100))
        await events.emit(trip_id, "home_ride",
                          f"Ride home from {last}: {home.get('carrier')} ({home.get('mode')}), "
                          f"Rs {home['total_inr']:,} for the group - set aside first",
                          kind="tool", data={"total_inr": home["total_inr"]})

    remaining = req.budget_inr - home_reserved
    # The cheapest one-way fare INTO each city, priced up front (the results
    # are cached, so the legs reuse them). A city reached by an expensive
    # ride needs a bigger share, so the fare is part of its weight.
    fares = []
    for i, s in enumerate(req.stops):
        source = req.stops[i - 1].city if i else req.source_city
        start = req.leg_request(i, 1000).start_date.isoformat()
        rides = await transport.all_transport_options(source, s.city, start, req.travelers)
        fares.append(int(min((r["total_inr"] for r in rides), default=0)))
    weights = [leg_weight(s.city, s.nights, req.travelers) + fares[i] for i, s in enumerate(req.stops)]
    legs: list[dict] = []
    leg_requests = []

    # ---------- 2: each city in turn ----------
    for i, stop in enumerate(req.stops):
        share = int(remaining * weights[i] / sum(weights[i:])) if remaining > 0 else 0
        # The single-city solver prices a RETURN fare; we keep only one way.
        # So hand it the share PLUS that phantom return (the cheapest one-way
        # fare), or every city would be planned with less money than it has.
        phantom = fares[i]
        # What the cities after this one need at the very least (no fares, no
        # hotel): the most this city may ever borrow from them.
        later_floor = sum(budget_tool.cheapest_possible(s.nights + 1, req.travelers, s.city)
                          for s in req.stops[i + 1:])
        leg_req = req.leg_request(i, max(1000, share + phantom))
        await events.emit(trip_id, "leg",
                          f"City {i + 1} of {len(req.stops)}: {leg_req.source_city} → "
                          f"{stop.city}, {stop.nights} night(s), up to Rs {share:,}",
                          kind="think", data={"leg": i, "share_inr": share})
        leg_plan = await plan_trip(trip_id, leg_req)
        needed = leg_plan.get("minimum_needed_inr")
        if not leg_plan.get("ok") and needed and int(needed) - phantom <= remaining - later_floor:
            # Its share was too small, but the trip as a whole has room:
            # give this city what it needs and let the later cities share less.
            grant = int(int(needed) * 1.02)
            await events.emit(trip_id, "leg_retry",
                              f"{stop.city} needs about Rs {int(needed) - phantom:,}; the trip "
                              f"has room, so planning it again with that", kind="think")
            leg_req = req.leg_request(i, grant)
            leg_plan = await plan_trip(trip_id, leg_req)
        if not leg_plan.get("ok") and needed and legs:
            # Still short. An earlier city may have used spare money on extra
            # comfort that this city now needs: plan the earlier city that
            # spent the most again with a little less, then retry this one.
            deficit = int((int(needed) - phantom - (remaining - later_floor)) * 1.03) + 1
            j = max(range(len(legs)), key=lambda k: legs[k]["plan"]["budget"]["total_inr"])
            old_spent = int(legs[j]["plan"]["budget"]["total_inr"])
            if deficit > 0 and old_spent - deficit > 1000:
                await events.emit(trip_id, "rebalance",
                                  f"{stop.city} is Rs {deficit:,} short; planning "
                                  f"{legs[j]['city']} again with that much less", kind="think")
                smaller = req.leg_request(j, old_spent - deficit + fares[j])
                again = await plan_trip(trip_id, smaller)
                if again.get("ok"):
                    to_one_way(again)
                    new_spent = int(again["budget"]["total_inr"])
                    if new_spent < old_spent:
                        legs[j]["plan"] = again
                        leg_requests[j] = smaller
                        remaining += old_spent - new_spent
                        if int(needed) - phantom <= remaining - later_floor:
                            leg_req = req.leg_request(i, int(int(needed) * 1.02))
                            leg_plan = await plan_trip(trip_id, leg_req)
        leg_requests.append(leg_req)
        leg = {"index": i, "city": stop.city, "from": leg_req.source_city,
               "nights": stop.nights, "start_date": leg_req.start_date.isoformat(),
               "end_date": leg_req.end_date.isoformat(), "share_inr": share}
        if not leg_plan.get("ok"):
            # A floor we can stand behind: the ride home plus every city's
            # bare-minimum daily costs (no transport, no hotel). Only shown
            # when it really is above the budget.
            floor = home_reserved + sum(
                budget_tool.cheapest_possible(s.nights + 1, req.travelers, s.city) for s in req.stops)
            minimum = floor if floor > req.budget_inr else None
            reason = f"{stop.city} does not fit its share of the budget (Rs {share:,}). " + \
                     (leg_plan.get("reason") or "")
            needed = leg_plan.get("minimum_needed_inr")
            if needed and legs:
                # Earlier cities are already planned (at their cheapest after
                # any rebalancing), so we can say what the WHOLE trip needs.
                spent = sum(int(l["plan"]["budget"]["total_inr"]) for l in legs)
                whole = spent + (int(needed) - phantom) + home_reserved + later_floor
                if whole > req.budget_inr:
                    minimum = whole
                    reason = (f"The whole trip needs about Rs {whole:,} and the budget is "
                              f"Rs {req.budget_inr:,}: the cities before {stop.city} come to "
                              f"Rs {spent:,}, {stop.city} needs about Rs {int(needed) - phantom:,}"
                              + (f" and the ride home about Rs {home_reserved:,}" if home_reserved else "")
                              + ". Raise the budget, drop a night, or remove a city.")
            return _failed(reason.strip(), legs + [leg], minimum, started)

        to_one_way(leg_plan)
        leg["plan"] = leg_plan
        legs.append(leg)
        spent = int(leg_plan["budget"]["total_inr"])
        remaining -= spent
        await events.emit(trip_id, "leg_done",
                          f"{stop.city} planned for Rs {spent:,}"
                          + (f"; Rs {share - spent:,} carried to the next city" if share > spent
                             and i + 1 < len(req.stops) else ""),
                          kind="info")

    # ---------- 3: make the travel days agree ----------
    from agent.loop import finish_money
    for before, after in zip(legs, legs[1:]):
        moved = hand_over(before["plan"]["days"][-1], after["city"], after["plan"]["days"][0])
        if moved:
            await events.emit(trip_id, "hand_over",
                              f"Travel day {before['city']} → {after['city']}: you leave in the "
                              f"morning, so {', '.join(moved)} moved to 'if you have time'",
                              kind="think")
    if home and legs:
        last_leg = legs[-1]
        moved = fit_last_day_to_home_ride(last_leg["plan"]["days"][-1], home,
                                          len(last_leg["plan"]["days"]),
                                          last_leg["plan"].get("stay") or last_leg["plan"].get("destination") or {})
        if moved:
            await events.emit(trip_id, "home_day",
                              f"Last day re-timed for the ride home: moved {', '.join(moved)} "
                              f"to 'if you have time'", kind="think")
    for leg, leg_req in zip(legs, leg_requests):
        finish_money(leg["plan"], leg_req)          # fewer stops can mean fewer tickets
        leg["spent_inr"] = int(leg["plan"]["budget"]["total_inr"])

    # ---------- 4: put the trip together ----------
    home_item = None
    home_buffer = 0
    if home:
        home_item = _with_return_fare(home, req.travelers)
        one_way = int(home_item["one_way_total_inr"])
        home_item.update(return_total_inr=one_way, return_per_person_inr=round(one_way / req.travelers),
                         one_way_leg=True, return_fare_note="One way home.")
        home_buffer = home_reserved - one_way
    total_days = req.total_nights + 1
    combined = combine_budget(legs, home_item, home_buffer, req.budget_inr, req.travelers, total_days)

    days, offset = [], 0
    for position, leg in enumerate(legs):
        leg_days = leg["plan"].get("days") or []
        for j, day in enumerate(leg_days):
            if position + 1 < len(legs) and j == len(leg_days) - 1:
                day["trip_day_number"] = offset + int(day.get("day_number") or 1)
                continue      # the travel morning: the next city's Day covers this date
            merged = dict(day)
            merged["leg_day_number"] = day.get("day_number")
            merged["day_number"] = offset + int(day.get("day_number") or 1)
            merged["city"] = leg["city"]
            days.append(merged)
            leg_day = day                       # the leg keeps trip-wide numbering too
            leg_day["trip_day_number"] = merged["day_number"]
        offset += leg["nights"]

    tickets_total = sum((leg["plan"].get("tickets") or {}).get("known_total_inr", 0) for leg in legs)
    plan = {
        "ok": True, "multi_city": True, "route": req.route_text,
        "legs": legs, "return_home": home_item, "budget": combined, "fits": combined["fits"],
        "days": days, "transport": None,
        "tickets": {"known_total_inr": tickets_total,
                    "note": f"Known entry tickets across all cities: Rs {tickets_total:,}."},
        "issues": [dict(issue, city=leg["city"]) for leg in legs
                   for issue in (leg["plan"].get("issues") or [])],
        "total_km": round(sum(float(leg["plan"].get("total_km") or 0) for leg in legs), 1),
        "meta": {"ms": round((time.perf_counter() - started) * 1000, 1)},
    }
    await events.emit(trip_id, "done",
                      f"{len(legs)} cities planned. Total Rs {combined['total_inr']:,} of "
                      f"Rs {req.budget_inr:,}" + (" - fits" if combined["fits"] else " - over budget"),
                      kind="info")
    return plan
