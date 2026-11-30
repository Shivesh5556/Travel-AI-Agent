"""
Measure the WHOLE agent with numbers: 50 trips in, a scorecard out.

    python eval_agent.py                 # offline, ~1 minute, no keys, no internet
    python eval_agent.py --live          # real APIs and the model (uses your keys)
    python eval_agent.py --n 20 --out results.json
    python eval_agent.py --multi 10     # also run 10 multi-city trips (v33)

eval_recommendations.py checks one part (are the picked places good?). This
checks the promise the whole product makes: give it a trip and a budget, and
it either returns a plan that is correct and fits, or says honestly that it
cannot. Every trip is run through the real agent (agent/loop.plan_trip).

The 50 trips are a fixed, seeded mix of destinations, trip lengths, group
sizes, spending styles and budgets - from generous to deliberately
impossible - so two runs of the offline mode give the same numbers.

The scorecard:
  crashed            the agent raised instead of answering          (want 0)
  planned            returned a plan                                 (share)
  refused honestly   no plan, with a reason, and the budget really was
                     below what the agent said is the minimum       (share of refusals)
  fits budget        planned trips whose total <= budget            (want 100%)
  contract errors    critic.validate_plan failures on returned plans (want 0)
  budget used        total / budget on planned trips (median)
  overlong days      days longer than their free hours + 30 min
  traveller notes    issues shown to the traveller, per plan
  tickets known      share of stops with a confirmed entry price
  time               median and 95th percentile planning time
"""

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from datetime import date, timedelta

DESTINATIONS = ["Jaipur", "Goa", "Manali", "Varanasi", "Agra", "Udaipur", "Rishikesh",
                "Mumbai", "Darjeeling", "Delhi"]
ORIGINS = ["Delhi", "Mumbai", "Bengaluru", "Dehradun", "Kolkata", "Chennai"]
STYLES = ["budget", "balanced", "comfort"]
# rupees per person per day - the last one is deliberately impossible
BUDGET_LEVELS = [("generous", 6000), ("comfortable", 3500), ("tight", 2000), ("impossible", 300)]


def scenarios(n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    out = []
    start = date.today() + timedelta(days=21)
    while len(out) < n:
        dest = DESTINATIONS[len(out) % len(DESTINATIONS)]
        origin = rng.choice([o for o in ORIGINS if o != dest])
        days = rng.choice([2, 3, 4, 5])
        people = rng.choice([1, 2, 2, 3, 4])
        level, per_day = BUDGET_LEVELS[rng.randrange(len(BUDGET_LEVELS))]
        out.append({
            "source_city": origin, "destination_city": dest,
            "start_date": (start + timedelta(days=rng.randrange(0, 120))).isoformat(),
            "days": days, "travelers": people, "travel_style": rng.choice(STYLES),
            "budget_inr": max(1000, per_day * days * people), "budget_level": level,
            "interests": rng.sample(["Culture & Heritage", "Food", "Nature", "Photography",
                                     "Spiritual", "Relaxation"], 2),
        })
    return out


MULTI_CHAINS = [["Agra", "Jaipur"], ["Jaipur", "Udaipur"], ["Rishikesh", "Manali"],
                ["Varanasi", "Agra", "Jaipur"], ["Goa", "Mumbai"], ["Darjeeling", "Varanasi"]]


def multi_scenarios(n: int, seed: int = 11) -> list[dict]:
    rng = random.Random(seed)
    out = []
    start = date.today() + timedelta(days=25)
    while len(out) < n:
        chain = MULTI_CHAINS[len(out) % len(MULTI_CHAINS)]
        nights = [rng.choice([1, 2, 3]) for _ in chain]
        people = rng.choice([1, 2, 3, 4])
        level, per_day = BUDGET_LEVELS[rng.randrange(len(BUDGET_LEVELS))]
        out.append({"source_city": "Delhi" if chain[0] != "Delhi" else "Mumbai",
                    "stops": [{"city": c, "nights": n_} for c, n_ in zip(chain, nights)],
                    "start_date": (start + timedelta(days=rng.randrange(0, 90))).isoformat(),
                    "travelers": people, "travel_style": rng.choice(STYLES),
                    "budget_inr": max(1000, per_day * (sum(nights) + 1) * people), "budget_level": level,
                    "destination_city": " → ".join(chain), "days": sum(nights) + 1,
                    "interests": ["Culture & Heritage", "Food"]})
    return out


async def run_multi(index: int, spec: dict) -> dict:
    """One multi-city trip: the whole plan AND every city must pass the checks."""
    from agent import critic, multicity
    from schemas import MultiCityRequest

    req = MultiCityRequest(source_city=spec["source_city"], stops=spec["stops"],
                           start_date=date.fromisoformat(spec["start_date"]),
                           travelers=spec["travelers"], budget_inr=spec["budget_inr"],
                           interests=spec["interests"], travel_style=spec["travel_style"])
    began = time.perf_counter()
    row = {"i": index, "multi": True, **spec}
    try:
        plan = await multicity.plan_multi(f"eval-multi-{index}", req)
    except Exception as e:
        row.update(outcome="crashed", error=f"{type(e).__name__}: {e}",
                   ms=round((time.perf_counter() - began) * 1000))
        return row
    row["ms"] = round((time.perf_counter() - began) * 1000)
    if not plan.get("ok"):
        row.update(outcome="refused", reason=(plan.get("reason") or "")[:160],
                   honest=bool(plan.get("reason")))
        return row
    budget = plan["budget"]
    errors = len(critic.validate_plan(plan, {}))
    errors += sum(len(critic.validate_plan(leg["plan"], leg["plan"].get("preferences")))
                  for leg in plan["legs"])
    days = [d for leg in plan["legs"] for d in leg["plan"].get("days") or []]
    stops = [s for d in plan["days"] for s in d.get("stops") or []]
    overlong = sum(1 for d in days if d.get("stops") and d.get("available_hours") is not None
                   and float(d.get("hours") or 0) > float(d["available_hours"]) + 0.5)
    row.update(outcome="planned",
               fits=bool(budget["fits"]) and budget["total_inr"] <= spec["budget_inr"],
               used=round(budget["total_inr"] / spec["budget_inr"], 3),
               contract_errors=errors, overlong_days=overlong, days_planned=len(plan["days"]),
               stops=len(stops), traveller_notes=len(plan.get("issues") or []),
               tickets_known=sum(1 for s in stops if s.get("ticket_status") in {"verified", "free"}),
               style=budget.get("style"))
    return row


async def run_one(index: int, spec: dict) -> dict:
    from agent import critic
    from agent.loop import plan_trip
    from schemas import TripRequest

    start = date.fromisoformat(spec["start_date"])
    req = TripRequest(source_city=spec["source_city"], destination_city=spec["destination_city"],
                      start_date=start, end_date=start + timedelta(days=spec["days"] - 1),
                      travelers=spec["travelers"], budget_inr=spec["budget_inr"],
                      interests=spec["interests"], travel_style=spec["travel_style"])
    began = time.perf_counter()
    row = {"i": index, **spec}
    try:
        plan = await plan_trip(f"eval-{index}", req)
    except Exception as e:
        row.update(outcome="crashed", error=f"{type(e).__name__}: {e}",
                   ms=round((time.perf_counter() - began) * 1000))
        return row
    row["ms"] = round((time.perf_counter() - began) * 1000)

    if not plan.get("ok"):
        minimum = plan.get("minimum_needed_inr") or 0
        row.update(outcome="refused", reason=(plan.get("reason") or "")[:160],
                   honest=bool(plan.get("reason")) and
                   (minimum == 0 or spec["budget_inr"] < minimum))
        return row

    budget = plan.get("budget") or {}
    days = plan.get("days") or []
    stops = [s for d in days for s in d.get("stops") or []]
    overlong = sum(1 for d in days if d.get("stops") and d.get("available_hours") is not None
                   and float(d.get("hours") or 0) > float(d["available_hours"]) + 0.5)
    row.update(
        outcome="planned",
        fits=bool(budget.get("fits")) and budget.get("total_inr", 0) <= spec["budget_inr"],
        used=round(budget.get("total_inr", 0) / spec["budget_inr"], 3),
        contract_errors=len(critic.validate_plan(plan, plan.get("preferences"))),
        overlong_days=overlong, days_planned=len(days),
        stops=len(stops), traveller_notes=len(plan.get("issues") or []),
        tickets_known=sum(1 for s in stops if s.get("ticket_status") in {"verified", "free"}),
        style=budget.get("style"))
    return row


def scorecard(rows: list[dict]) -> dict:
    planned = [r for r in rows if r["outcome"] == "planned"]
    refused = [r for r in rows if r["outcome"] == "refused"]
    crashed = [r for r in rows if r["outcome"] == "crashed"]
    times = sorted(r["ms"] for r in rows)

    def share(part, whole):
        return round(len(part) / len(whole), 3) if whole else None

    stops = sum(r["stops"] for r in planned)
    return {
        "trips": len(rows),
        "crashed": len(crashed),
        "planned": share(planned, rows),
        "refused": share(refused, rows),
        "refused_honestly": share([r for r in refused if r.get("honest")], refused),
        "fits_budget": share([r for r in planned if r["fits"]], planned),
        "contract_errors": sum(r["contract_errors"] for r in planned),
        "budget_used_median": statistics.median([r["used"] for r in planned]) if planned else None,
        "overlong_days": sum(r["overlong_days"] for r in planned),
        "days_planned": sum(r["days_planned"] for r in planned),
        "traveller_notes_per_plan": round(sum(r["traveller_notes"] for r in planned) / len(planned), 2)
        if planned else None,
        "tickets_known_share": round(sum(r["tickets_known"] for r in planned) / stops, 3) if stops else None,
        "ms_median": statistics.median(times) if times else None,
        "ms_p95": times[min(len(times) - 1, int(len(times) * 0.95))] if times else None,
        "by_budget_level": {
            level: {"trips": len(group),
                    "planned": share([r for r in group if r["outcome"] == "planned"], group)}
            for level in [b[0] for b in BUDGET_LEVELS]
            if (group := [r for r in rows if r["budget_level"] == level])
        },
    }


def print_card(card: dict) -> None:
    pct = lambda v: "-" if v is None else f"{v * 100:.0f}%"      # noqa: E731
    print("\nGhumi Ghumi agent scorecard")
    print("=" * 44)
    print(f"trips run              {card['trips']}")
    print(f"crashed                {card['crashed']}   (want 0)")
    print(f"planned                {pct(card['planned'])}")
    print(f"refused                {pct(card['refused'])}   honest: {pct(card['refused_honestly'])}")
    print(f"fits budget            {pct(card['fits_budget'])}   (of planned; want 100%)")
    print(f"contract errors        {card['contract_errors']}   (want 0)")
    print(f"budget used (median)   {pct(card['budget_used_median'])}")
    print(f"overlong days          {card['overlong_days']} of {card['days_planned']}")
    print(f"traveller notes/plan   {card['traveller_notes_per_plan']}")
    print(f"tickets known          {pct(card['tickets_known_share'])} of stops")
    print(f"time                   median {card['ms_median']} ms, p95 {card['ms_p95']} ms")
    print("by budget level:", ", ".join(f"{k} {pct(v['planned'])} planned ({v['trips']})"
                                        for k, v in card["by_budget_level"].items()))


async def run(n: int, live: bool, quiet: bool = True, multi: int = 0) -> tuple[list[dict], dict]:
    import contextlib
    import io
    rows = []
    jobs = [(run_one, i, spec) for i, spec in enumerate(scenarios(n))]
    jobs += [(run_multi, i, spec) for i, spec in enumerate(multi_scenarios(multi))]
    for runner, i, spec in jobs:
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink) if quiet else contextlib.nullcontext():
            rows.append(await runner(i, spec))
        if not quiet:
            print(rows[-1]["outcome"], rows[-1]["destination_city"])
    card = scorecard([r for r in rows if not r.get("multi")])
    if multi:
        card["multi_city"] = scorecard([r for r in rows if r.get("multi")])
    return rows, card


def _offline() -> None:
    """No keys, no network: every tool falls back to its offline data."""
    os.environ.update(STRICT_MODE="false", GROQ_API_KEY="", DUFFEL_API_KEY="",
                      GEOAPIFY_API_KEY="", DATABASE_URL="sqlite+aiosqlite:///./eval_agent.db")
    import httpx

    async def blocked(self, request):
        raise httpx.ConnectError("offline evaluation", request=request)

    httpx.AsyncHTTPTransport.handle_async_request = blocked


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--n", type=int, default=50, help="how many trips (default 50)")
    parser.add_argument("--live", action="store_true", help="use real APIs and the model")
    parser.add_argument("--multi", type=int, default=0, help="also run this many multi-city trips")
    parser.add_argument("--out", help="write every row and the scorecard to this JSON file")
    parser.add_argument("--verbose", action="store_true", help="show the agent's own logs")
    args = parser.parse_args()
    if not args.live:
        _offline()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    rows, card = asyncio.run(run(args.n, args.live, quiet=not args.verbose, multi=args.multi))
    print_card(card)
    if card.get("multi_city"):
        print("\nMulti-city trips (whole trip AND every city checked)")
        print_card(card["multi_city"])
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"scorecard": card, "rows": rows}, f, indent=2, default=str)
        print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
