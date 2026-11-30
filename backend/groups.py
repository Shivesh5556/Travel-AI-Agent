"""
Group trips: the maths and the rules, with no database and no web code, so
every number here is easy to test (tests/test_v33_features.py).

What a group can do with a plan (main.py has the endpoints):
  * vote thumbs up / down on each stop
  * log what was actually spent, who paid, and who shares it
  * see who owes whom, in the fewest payments
  * see real spending against the PLANNED budget, line by line - the
    budget-first idea of the whole app, carried into the trip itself
  * turn the votes into notes ("must visit X, skip Y") and plan again
"""

import re

# Expense categories, each tied to the budget line(s) it is measured against.
CATEGORIES = {
    "Travel": ("Getting there", "Getting between cities", "Getting home"),
    "Stay": ("Stay",),
    "Food": ("Food",),
    "Local transport": ("Local transport",),
    "Tickets & activities": ("Entry tickets and activities",),
    "Other": (),
}

MAX_MEMBERS = 20
MAX_EXPENSES = 500
MAX_EXPENSE_INR = 1_000_000


def stop_key(name: str) -> str:
    """A stable key for a stop: its name, lowercased, punctuation removed."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())).strip()[:120]


def plan_stops(plan: dict) -> list[dict]:
    """Every stop in the plan, with its day and city, in plan order."""
    out, seen = [], set()
    for day in plan.get("days") or []:
        for stop in day.get("stops") or []:
            key = stop_key(stop.get("name", ""))
            if key and key not in seen:
                seen.add(key)
                out.append({"key": key, "name": stop.get("name", ""), "day": day.get("day_number"),
                            "city": day.get("city"), "must_see": bool(stop.get("must_see"))})
    return out


def split_amount(amount: int, people: list[str]) -> dict[str, int]:
    """
    Split whole rupees fairly: Rs 100 among 3 is 34 + 33 + 33, never 33.33.
    The leftover rupees go to the first people in the list, so the parts
    always add up to exactly the amount.
    """
    if not people:
        return {}
    base, extra = divmod(int(amount), len(people))
    return {person: base + (1 if i < extra else 0) for i, person in enumerate(people)}


def balances(expenses: list[dict], member_ids: list[str]) -> dict[str, int]:
    """
    For each member: what they paid minus their share of everything.
    Positive = the group owes them; negative = they owe the group.
    The balances always sum to zero.
    """
    out = {m: 0 for m in member_ids}
    for expense in expenses:
        out[expense["payer_id"]] = out.get(expense["payer_id"], 0) + int(expense["amount_inr"])
        sharers = [m for m in expense.get("split_ids") or [] if m in out] or list(member_ids)
        for member, share in split_amount(expense["amount_inr"], sharers).items():
            out[member] = out.get(member, 0) - share
    return out


def settle_up(balance: dict[str, int]) -> list[dict]:
    """
    Who pays whom, in few payments. Greedy: the person who owes the most pays
    the person owed the most, as much as one of them needs, and repeat. With n
    people this needs at most n - 1 payments.
    """
    owes = sorted(([m, -v] for m, v in balance.items() if v < 0), key=lambda x: -x[1])
    owed = sorted(([m, v] for m, v in balance.items() if v > 0), key=lambda x: -x[1])
    payments, i, j = [], 0, 0
    while i < len(owes) and j < len(owed):
        amount = min(owes[i][1], owed[j][1])
        if amount > 0:
            payments.append({"from": owes[i][0], "to": owed[j][0], "amount_inr": amount})
        owes[i][1] -= amount
        owed[j][1] -= amount
        if owes[i][1] == 0:
            i += 1
        if owed[j][1] == 0:
            j += 1
    return payments


def spent_vs_plan(expenses: list[dict], budget: dict | None) -> list[dict]:
    """Real spending next to the planned budget line(s), per category."""
    lines = (budget or {}).get("lines") or []
    rows = []
    for category, prefixes in CATEGORIES.items():
        planned = sum(int(l["amount_inr"]) for l in lines
                      if prefixes and any(l["label"].startswith(p) for p in prefixes))
        spent = sum(int(e["amount_inr"]) for e in expenses if e.get("category") == category)
        if planned or spent:
            rows.append({"category": category, "planned_inr": planned, "spent_inr": spent,
                         "over": bool(planned) and spent > planned})
    return rows


def vote_summary(votes: list[dict], me: str | None = None) -> dict[str, dict]:
    """{stop_key: {"up": 3, "down": 1, "mine": 1}}"""
    out: dict[str, dict] = {}
    for vote in votes:
        row = out.setdefault(vote["stop_key"], {"up": 0, "down": 0, "mine": 0})
        row["up" if vote["value"] > 0 else "down"] += 1
        if me and vote["member_id"] == me:
            row["mine"] = vote["value"]
    return out


def group_notes(stops: list[dict], summary: dict[str, dict], members: int) -> str:
    """
    The group's verdict as planner notes. A stop is a must-see when more
    people liked it than disliked it AND at least half the group liked it;
    it is skipped when more people disliked it than liked it. The notes
    reader (preferences.py) already understands "must visit" and "skip".
    """
    must, skip = [], []
    for stop in stops:
        row = summary.get(stop["key"]) or {}
        up, down = row.get("up", 0), row.get("down", 0)
        if up > down and up * 2 >= max(1, members):
            must.append(stop["name"])
        elif down > up:
            skip.append(stop["name"])
    # One sentence per place: the notes reader picks up each "Must visit X"
    # and each "Skip the place X" on its own, and "skip the place" removes
    # just that place (a bare "skip ... museum" would remove every museum).
    parts = [f"Must visit {name}." for name in must[:6]]
    parts += [f"Skip the place {name}." for name in skip[:6]]
    return " ".join(parts)
