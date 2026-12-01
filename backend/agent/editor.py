"""
Change a finished plan by chatting: "make day 2 relaxed", "budget 40k",
"add one more day", "skip Jal Mahal", "swap day 1 and day 3".

How it works, in three steps (same rule as the rest of the project: the LLM
understands words, code does everything else):

1. UNDERSTAND - the message becomes a short list of operations from a FIXED
   menu (OPS below). The model may only pick from that menu, and every value
   is checked and clipped, so it can never invent an action the code cannot
   carry out. With no model (or if it fails) a set of plain regex rules
   understands the common requests.

2. DECIDE - some operations only touch the finished plan ("lighten day 2",
   "swap day 1 and 3", "remove Jal Mahal"). Those are done instantly, in
   place. Anything that changes the TRIP itself (budget, dates, people,
   style, interests, notes) needs the whole agent again, because a new budget
   can change the train, the hotel and every day.

3. APPLY - plan edits re-measure the changed days and run the critic's hard
   checks; a change that would break the plan (a closed monument on the new
   day, a day too long for an arrival afternoon) is refused and undone.
   Trip edits produce a new TripRequest, validated by the same schema as the
   original form, and go back through the full agent.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import config
import llm
from schemas import INTEREST_CHOICES, TRAVEL_STYLES, TripRequest

# ---------------------------------------------------------------------------
# The menu
# ---------------------------------------------------------------------------
REQUEST_OPS = {"set_budget", "change_budget", "set_days", "change_days", "set_travelers",
               "set_style", "add_interest", "remove_interest", "add_note"}
PLAN_OPS = {"swap_days", "lighten_day", "remove_stop"}
OPS = REQUEST_OPS | PLAN_OPS

MAX_TRIP_DAYS = 22             # schemas.py refuses trips longer than 21 nights
MAX_NOTES_CHARS = 500          # TripRequest.notes max_length

WORD_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

STYLE_WORDS = {
    "budget": r"cheap(?:er|est)?|budget|low[- ]cost|save (?:some )?money|spend less|less expensive|economical",
    "comfort": r"comfort(?:able)?|luxur(?:y|ious)|premium|fancy|nicer hotels?|better hotels?|upgrade",
    "balanced": r"balanced|normal|standard|mid[- ]range",
}


def _num(token: str) -> int | None:
    token = (token or "").lower().strip()
    if token.isdigit():
        return int(token)
    return WORD_NUMBERS.get(token)


def _money(amount: str, suffix: str | None) -> int:
    value = float(amount.replace(",", ""))
    suffix = (suffix or "").lower()
    if suffix in {"k", "thousand"}:
        value *= 1000
    elif suffix in {"l", "lakh", "lakhs", "lac"}:
        value *= 100000
    return int(value)


MONEY = r"(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(k|thousand|l|lakhs?|lac)?\b"
NUMBER = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)"
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
            "seventh": 7, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5, "6th": 6, "7th": 7}
_ORD = r"(first|second|third|fourth|fifth|sixth|seventh|1st|2nd|3rd|4th|5th|6th|7th)"
# v34 (found by the LLM evals): ways people say a day is TOO MUCH.
HEAVY_DAY = (r"exhaust\w*|tiring|tired|draining|overloaded|intense|"
             r"too (?:much|long|full|packed|hectic|rushed|many)")
# v34: "I'd rather not see X", "not keen on X" = leave that stop out.
NOT_WANTED = (r"remove|skip|drop|cancel|don'?t (?:want to )?(?:go to|visit|see)|"
              r"(?:i'?d |we'?d |would )?rather (?:not (?:see|visit|go to|do)|skip)|"
              r"not (?:keen on|interested in|a fan of|bothered about)")


# ---------------------------------------------------------------------------
# 1a. Understanding with plain rules (always available, also the fallback)
# ---------------------------------------------------------------------------
def parse_rules(message: str, plan: dict | None = None) -> list[dict]:
    """Deterministic reading of the common requests. Never raises."""
    text = (message or "").strip()
    low = text.lower()
    ops: list[dict] = []

    # --- budget ---
    m = re.search(rf"\b(?:increase|raise|add|up)\b[^.]*?\bbudget\b[^.]*?\bby\s+{MONEY}", low) or \
        re.search(rf"\badd\s+{MONEY}\s+(?:more\s+)?(?:to\s+(?:the\s+|my\s+)?)?budget", low)
    if m:
        ops.append({"op": "change_budget", "value": _money(m.group(1), m.group(2))})
    else:
        m = re.search(rf"\b(?:reduce|cut|lower|decrease)\b[^.]*?\bbudget\b[^.]*?\bby\s+{MONEY}", low)
        if m:
            ops.append({"op": "change_budget", "value": -_money(m.group(1), m.group(2))})
        else:
            m = re.search(rf"\bbudget\b[^.\d]{{0,25}}{MONEY}", low) or \
                re.search(rf"{MONEY}\s+budget\b", low) or \
                re.search(rf"\b(?:spend|afford|total of|max(?:imum)?(?: of)?|up to|under|within|"
                          rf"no more than|at most)\s+(?:only\s+|about\s+|around\s+)?{MONEY}", low) or \
                re.search(rf"{MONEY}\s+(?:in\s+)?(?:total|overall|all in|max)\b", low)
            # v34: "We can only spend 30,000", "say 50 thousand total". A
            # number under Rs 1,000 here is not a trip budget, so it is ignored.
            if m and _money(m.group(1), m.group(2)) >= 1000:
                ops.append({"op": "set_budget", "value": _money(m.group(1), m.group(2))})

    # --- trip length ---
    # v34: people count NIGHTS as often as days ("4 nights" = a 5-day trip),
    # and say "one day shorter" / "two more nights". Found by the LLM evals.
    m = re.search(rf"\b(?:add|one more|extend(?: (?:it|the trip))? by)\s+{NUMBER}?\s*(?:more\s+|extra\s+)?(?:days?|nights?)\b", low) or \
        re.search(rf"\b{NUMBER}\s+(?:more|extra)\s+(?:days?|nights?)\b", low) or \
        re.search(rf"\b(?:one more|another)\s+()(?:day|night)\b", low)
    longer = re.search(rf"\b{NUMBER}\s+(?:days?|nights?)\s+(?:longer|more)\b", low)
    shorter = re.search(rf"\b{NUMBER}\s+(?:days?|nights?)\s+(?:shorter|less|fewer)\b|"
                        rf"\bshorten(?: (?:it|the trip))? by\s+{NUMBER}\s+(?:days?|nights?)\b", low)
    nights = re.search(rf"\b(?:to|for|make it|do|change (?:it )?to|only|just)\s+{NUMBER}\s+nights?\b", low)
    if m:
        ops.append({"op": "change_days", "value": _num(m.group(1)) or 1})
    elif longer:
        ops.append({"op": "change_days", "value": _num(longer.group(1)) or 1})
    elif shorter:
        ops.append({"op": "change_days", "value": -(_num(shorter.group(1) or shorter.group(2)) or 1)})
    elif nights and _num(nights.group(1)):
        ops.append({"op": "set_days", "value": _num(nights.group(1)) + 1})
    else:
        m = re.search(rf"\b(?:remove|cut|drop|reduce by|shorten(?: it)?(?: by)?)\s+{NUMBER}\s+days?\b", low)
        if m:
            ops.append({"op": "change_days", "value": -(_num(m.group(1)) or 1)})
        else:
            m = re.search(rf"\b(?:make it|change (?:it )?to|only|just)\s+{NUMBER}[- ]days?\b", low)
            if m:
                ops.append({"op": "set_days", "value": _num(m.group(1))})

    # --- travellers ---
    m = re.search(rf"\b(?:we are|we're|for|now|make it)\s+{NUMBER}\s+(?:people|persons|travell?ers|adults|of us)\b", low) or \
        re.search(rf"\b{NUMBER}\s+(?:people|persons|travell?ers)\s+(?:now|instead)\b", low) or \
        re.search(rf"\b(?:so|now|total|be|makes?)\s+{NUMBER}\s+of\s+us\b", low)
    if m and _num(m.group(1)):
        ops.append({"op": "set_travelers", "value": _num(m.group(1))})

    # --- swap days ---
    m = re.search(r"\b(?:swap|switch|exchange)\s+day\s*(\d+)\s+(?:and|with|&)\s+(?:day\s*)?(\d+)", low)
    o = re.search(rf"\b(?:swap|switch|exchange)\s+(?:the\s+)?{_ORD}(?:\s+day)?\s+(?:and|with|&)\s+"
                  rf"(?:the\s+)?{_ORD}\s+days?\b", low)
    if m:
        ops.append({"op": "swap_days", "a": int(m.group(1)), "b": int(m.group(2))})
    elif o:
        ops.append({"op": "swap_days", "a": ORDINALS[o.group(1)], "b": ORDINALS[o.group(2)]})

    # --- lighter day ---
    light = r"relax(?:ed|ing)?|lighter|light|easier|easy|less (?:packed|hectic|rushed)|fewer (?:stops|places)|slower|chill"
    m = re.search(rf"\bday\s*(\d+)\b[^.]{{0,30}}\b(?:{light})\b", low) or \
        re.search(rf"\b(?:{light})\b[^.]{{0,30}}\bday\s*(\d+)\b", low) or \
        re.search(rf"\bday\s*(\d+)\b[^.]{{0,30}}\b(?:{HEAVY_DAY})\b", low)
    if m:
        ops.append({"op": "lighten_day", "day": int(m.group(1))})
    elif re.search(rf"\b(?:{light})\b|\bslow(?:er)? pace\b|\btoo (?:packed|hectic|rushed|much)\b", low) \
            and not any(o["op"] in {"set_style"} for o in ops):
        ops.append({"op": "add_note", "value": "relaxed pace, not too hectic"})

    # --- remove a named stop ---
    m = re.search(rf"\b(?:{NOT_WANTED})\s+(?:the\s+)?"
                  r"([a-z][\w'’ \-]{2,60}?)(?:\s+from\s+day\s*(\d+))?\s*(?:please\s*)?(?:[.,!?]|$)", low)
    if m and not re.match(r"(?:\w+\s+)?days?\b|budget|\d", m.group(1)):
        target = m.group(1).strip()
        stop = find_stop(plan, target) if plan else None
        if stop:
            ops.append({"op": "remove_stop", "name": stop[1]["name"],
                        "day": int(m.group(2)) if m.group(2) else stop[0]})
        else:
            # Not a stop in the plan. A capitalised name in the original
            # message ("skip Jal Mahal") is ONE place: "skip the place X"
            # removes just it. Otherwise it is a kind of place ("skip
            # museums"), which the notes reader (preferences.py) knows.
            original = re.search(re.escape(target), text, re.IGNORECASE)
            named = original.group(0) if original else target
            if named[:1].isupper():
                ops.append({"op": "add_note", "value": f"Skip the place {named}"})
            else:
                ops.append({"op": "add_note", "value": f"skip {target}"})

    # --- style ---
    if not any(o["op"] in {"set_budget", "change_budget"} for o in ops) or \
            re.search(r"\b(?:hotel|stay|style)\b", low):
        for style, pattern in STYLE_WORDS.items():
            if re.search(rf"\b(?:{pattern})\b", low) and not re.search(r"\bbudget\s+(?:to|of|is)\b", low):
                ops.append({"op": "set_style", "value": style})
                break

    # --- interests ---
    for interest in INTEREST_CHOICES:
        word = interest.split(" ")[0].lower()
        if re.search(rf"\b(?:no|less|fewer|skip|drop|remove)\s+(?:\w+\s+)?{re.escape(word)}", low):
            ops.append({"op": "remove_interest", "value": interest})
        elif re.search(rf"\b(?:more|add|include|also)\s+(?:\w+\s+){{0,2}}{re.escape(word)}\b", low):
            ops.append({"op": "add_interest", "value": interest})

    # --- add a named place: "add Nahargarh Fort" (v34) ---
    # Capitalised words after add/include/visit, read from the ORIGINAL text.
    # The notes reader turns "Must visit X" into a must-include stop.
    m = re.search(r"\b(?i:add|include|squeeze in|fit in|also (?:visit|see))\s+(?i:the\s+)?"
                  r"([A-Z][\w'’\-]*(?:\s+(?:[A-Z][\w'’\-]*|ka|ki|ke|of|the|de))*)", text)
    if m and not re.match(r"(?i)day|budget|more|one|another|\d", m.group(1)) \
            and not any(o["op"] == "add_note" for o in ops):
        ops.append({"op": "add_note", "value": f"Must visit {m.group(1).strip()}."})

    # --- things the notes reader understands (diet, no flights, must-see...) ---
    if re.search(r"\b(?:veg(?:etarian)?|vegan|jain|no flights?|don'?t fly|no early flights?|"
                 r"no (?:long )?bus(?:es)?|kids?|children|wheel ?chair|elderly|parents|"
                 r"(?:less|not much|minimal|little) walking|walk(?:ing)? less|"
                 r"must (?:see|visit)|want to (?:see|visit)|include)\b", low) \
            and not any(o["op"] == "add_note" for o in ops):
        ops.append({"op": "add_note", "value": text[:200]})

    # Last chance: if the notes reader understands the message on its own
    # ("no temples", "avoid treks"), pass it on as a note.
    if not ops:
        import preferences
        if preferences.parse_rules(text)["understood"]:
            ops.append({"op": "add_note", "value": text[:200]})

    return clean_ops(ops)


# ---------------------------------------------------------------------------
# 1b. Understanding with the model
# ---------------------------------------------------------------------------
LLM_PROMPT = """You turn a traveller's request to CHANGE an existing India trip plan into
operations. Return ONLY JSON: {"ops": [ ... ]}. Use only these operations:

{"op":"set_budget","value":<total rupees>}
{"op":"change_budget","value":<rupees to add, negative to cut>}
{"op":"set_days","value":<total days>}
{"op":"change_days","value":<days to add, negative to remove>}
{"op":"set_travelers","value":<number of people>}
{"op":"set_style","value":"budget"|"balanced"|"comfort"}   (cheaper / normal / more comfortable)
{"op":"add_interest","value":<one of %s>}
{"op":"remove_interest","value":<one of the same>}
{"op":"add_note","value":"<short instruction for the planner: diet, pace, places to include or avoid, no flights...>"}
{"op":"swap_days","a":<day number>,"b":<day number>}
{"op":"lighten_day","day":<day number>}      (fewer stops on that day)
{"op":"remove_stop","name":"<exact stop name from the plan>"}

Rules: "40k" = 40000, "1.5 lakh" = 150000. Only include what the traveller asked for.
If the request is not about changing the trip, return {"ops": []}."""


async def parse(message: str, plan: dict, req_text: str, trip_id: str | None = None) -> dict:
    """{"ops": [...], "via": "model" | "rules"}"""
    rules = parse_rules(message, plan)
    if not config.LLM_ENABLED:
        return {"ops": rules, "via": "rules"}
    days_text = "; ".join(
        f"Day {d.get('day_number')}: " + ", ".join(s.get("name", "") for s in d.get("stops") or [])
        for d in plan.get("days") or [])
    try:
        raw = await llm.ask_json(
            LLM_PROMPT % ", ".join(INTEREST_CHOICES),
            f"TRIP: {req_text}\nCURRENT PLAN: {days_text}\nREQUEST: {message}",
            temperature=0.1, label="llm_edit_parse", trip_id=trip_id)
        model_ops = clean_ops((raw or {}).get("ops") or [], plan)
    except Exception as e:      # model down, rate limited, bad JSON
        print(f"[editor] model could not read the request ({type(e).__name__}), using rules")
        return {"ops": rules, "via": "rules"}
    # The model understands more phrasings; the rules are the safety net.
    if not model_ops:
        return {"ops": rules, "via": "rules"}
    return {"ops": reconcile(model_ops, rules, plan), "via": "model"}


# Operations whose values the rules read straight off the message ("40k",
# "day 2", "4 of us"). When the rules found one, its number is the right one.
_EXACT_OPS = {"set_budget", "change_budget", "set_days", "change_days", "set_travelers",
              "swap_days", "lighten_day", "remove_stop"}


def reconcile(model_ops: list[dict], rule_ops: list[dict], plan: dict | None = None) -> list[dict]:
    """
    v34 (found by the LLM evals): the model sometimes gets a NUMBER wrong
    ("budget 40k" -> 40001, "add one more day" -> +2) or forgets half of a
    two-part request. The rules never guess a number: they only fire when the
    number is written in the message. So:
      - same kind of change in both: keep the model's op, with the rules' numbers
      - a change only the rules found: add it (the model forgot it)
      - a change only the model found: keep it (that is what the model is for)
    """
    by_kind = {o["op"]: o for o in rule_ops if o["op"] in _EXACT_OPS}
    out = []
    for op in model_ops:
        rule = by_kind.pop(op["op"], None)
        out.append(rule if rule is not None else op)
    out += [o for o in rule_ops if o["op"] in by_kind and by_kind.get(o["op"]) is o]
    return clean_ops(out, plan)


def clean_ops(ops: list, plan: dict | None = None) -> list[dict]:
    """Keep only known operations with sane, clipped values. Drops duplicates."""
    out, seen = [], set()
    for op in ops if isinstance(ops, list) else []:
        if not isinstance(op, dict) or op.get("op") not in OPS:
            continue
        kind = op["op"]
        try:
            if kind in {"set_budget"}:
                clean = {"op": kind, "value": int(min(10_000_000, max(1000, float(op["value"]))))}
            elif kind == "change_budget":
                clean = {"op": kind, "value": int(max(-10_000_000, min(10_000_000, float(op["value"]))))}
            elif kind == "set_days":
                clean = {"op": kind, "value": int(min(MAX_TRIP_DAYS, max(1, int(op["value"]))))}
            elif kind == "change_days":
                value = int(op["value"])
                if value == 0:
                    continue
                clean = {"op": kind, "value": max(-MAX_TRIP_DAYS, min(MAX_TRIP_DAYS, value))}
            elif kind == "set_travelers":
                clean = {"op": kind, "value": int(min(20, max(1, int(op["value"]))))}
            elif kind == "set_style":
                if op.get("value") not in TRAVEL_STYLES:
                    continue
                clean = {"op": kind, "value": op["value"]}
            elif kind in {"add_interest", "remove_interest"}:
                match = next((i for i in INTEREST_CHOICES
                              if i.lower() == str(op.get("value", "")).lower()), None)
                if not match:
                    continue
                clean = {"op": kind, "value": match}
            elif kind == "add_note":
                value = re.sub(r"\s+", " ", str(op.get("value") or "")).strip()[:200]
                if len(value) < 3:
                    continue
                clean = {"op": kind, "value": value}
            elif kind == "swap_days":
                a, b = int(op["a"]), int(op["b"])
                if a == b or min(a, b) < 1:
                    continue
                clean = {"op": kind, "a": min(a, b), "b": max(a, b)}
            elif kind == "lighten_day":
                clean = {"op": kind, "day": max(1, int(op["day"]))}
            else:  # remove_stop
                name = str(op.get("name") or "").strip()[:80]
                if len(name) < 2:
                    continue
                if plan is not None:
                    found = find_stop(plan, name)
                    if not found:
                        # The model named something that is not in the plan:
                        # tell the planner to leave out that one place.
                        out.append({"op": "add_note", "value": f"Skip the place {name}"})
                        continue
                    name = found[1]["name"]
                clean = {"op": kind, "name": name}
                if op.get("day") is not None:
                    clean["day"] = int(op["day"])
        except (KeyError, TypeError, ValueError):
            continue
        key = tuple(sorted(clean.items()))
        if key not in seen:
            seen.add(key)
            out.append(clean)
    return out


# ---------------------------------------------------------------------------
# 2. Decide
# ---------------------------------------------------------------------------
def needs_replan(ops: list[dict]) -> bool:
    return any(o["op"] in REQUEST_OPS for o in ops)


def find_stop(plan: dict | None, name: str) -> tuple[int, dict] | None:
    """(day_number, stop) for the stop whose name best matches `name`."""
    target = _norm(name)
    if not plan or len(target) < 3:
        return None
    best = None
    for day in plan.get("days") or []:
        for stop in day.get("stops") or []:
            have = _norm(stop.get("name", ""))
            if not have:
                continue
            if have == target:
                return day.get("day_number"), stop
            if target in have or (len(have) >= 4 and have in target):
                score = len(have)
                if best is None or score > best[0]:
                    best = (score, day.get("day_number"), stop)
    return (best[1], best[2]) if best else None


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).replace("  ", " ").strip()


# ---------------------------------------------------------------------------
# 3a. Apply trip-level changes -> a new, validated TripRequest
# ---------------------------------------------------------------------------
def apply_to_request(request: dict, ops: list[dict]) -> tuple[TripRequest, list[str]]:
    """
    Returns (new TripRequest, human-readable lines). Raises ValueError with a
    friendly message when the result would not be a valid trip.
    """
    data = dict(request)
    said = []
    start = date.fromisoformat(str(data["start_date"]))
    end = date.fromisoformat(str(data["end_date"]))
    interests = list(data.get("interests") or [])
    notes = str(data.get("notes") or "")

    for op in ops:
        kind = op["op"]
        if kind == "set_budget":
            data["budget_inr"] = op["value"]
            said.append(f"Budget set to Rs {op['value']:,}")
        elif kind == "change_budget":
            data["budget_inr"] = max(1000, int(data["budget_inr"]) + op["value"])
            said.append(f"Budget {'raised' if op['value'] > 0 else 'cut'} by "
                        f"Rs {abs(op['value']):,} to Rs {data['budget_inr']:,}")
        elif kind in {"set_days", "change_days"}:
            current = (end - start).days + 1
            days = op["value"] if kind == "set_days" else current + op["value"]
            days = max(1, min(MAX_TRIP_DAYS, days))
            end = start + timedelta(days=days - 1)
            said.append(f"Trip is now {days} day{'s' if days != 1 else ''} "
                        f"({start:%d %b} to {end:%d %b})")
        elif kind == "set_travelers":
            children = int(data.get("children") or 0)
            if op["value"] <= children:
                raise ValueError("That is fewer people than the children already on the trip.")
            data["travelers"] = op["value"]
            if data.get("adults") is not None:
                data["adults"] = op["value"] - children
            said.append(f"Now planning for {op['value']} traveller(s)")
        elif kind == "set_style":
            data["travel_style"] = op["value"]
            said.append({"budget": "Cheaper choices first", "balanced": "Balanced spending",
                         "comfort": "More comfortable choices"}[op["value"]])
        elif kind == "add_interest" and op["value"] not in interests:
            interests.append(op["value"])
            said.append(f"Added interest: {op['value']}")
        elif kind == "remove_interest" and op["value"] in interests:
            interests.remove(op["value"])
            said.append(f"Removed interest: {op['value']}")
        elif kind == "add_note":
            notes = (notes + ". " + op["value"]).strip(" .") if notes else op["value"]
            said.append(f"Noted: {op['value']}")

    if len(notes) > MAX_NOTES_CHARS:
        notes = notes[-MAX_NOTES_CHARS:]          # keep the newest instructions
    data.update(start_date=start.isoformat(), end_date=end.isoformat(),
                interests=interests, notes=notes)
    try:
        return TripRequest(**data), said
    except Exception as e:                        # pydantic ValidationError
        message = str(e).splitlines()
        detail = next((line.strip() for line in message if "Value error" in line), "")
        raise ValueError(detail.replace("Value error, ", "") or
                         "That change would not make a valid trip.") from e


# ---------------------------------------------------------------------------
# 3b. Apply plan-level changes in place
# ---------------------------------------------------------------------------
# Fields that belong to the PLACES of a day and move with them on a swap.
# Date, weather and the arrival/departure window stay with the calendar day.
_MOVES_WITH_STOPS = ("stops", "lunch", "extra_ideas", "total_km", "hours", "elapsed_hours",
                     "indoor_share", "return_km", "day_trip", "description", "drive_minutes",
                     "drive_source")


def apply_to_plan(plan: dict, ops: list[dict]) -> tuple[list[str], list[str]]:
    """
    Carry out plan-only operations. Returns (done, refused) as sentences.
    Every operation is checked by the critic's hard rules and undone if it
    breaks the plan.
    """
    from copy import deepcopy

    import dayplanner
    from agent import critic
    from agent.loop import _template_description

    done, refused = [], []
    days = {d.get("day_number"): d for d in plan.get("days") or []}
    base = plan.get("stay") or plan.get("destination") or {}
    hotel = (base.get("lat"), base.get("lon"))
    prefs = plan.get("preferences") or {}

    def refresh(day: dict):
        if hotel[0] is not None and day.get("stops"):
            keep_lunch = day.get("lunch")
            dayplanner.refresh_day(day, hotel[0], hotel[1])
            day["lunch"] = day.get("lunch") or keep_lunch
        elif not day.get("stops"):
            day.update(total_km=0, hours=0, return_km=0, day_trip=None)
        day["description"] = _template_description(day)
        day.pop("drive_source", None)

    for op in ops:
        if op["op"] not in PLAN_OPS:
            continue
        snapshot = deepcopy(plan.get("days"))
        if op["op"] == "swap_days":
            a, b = days.get(op["a"]), days.get(op["b"])
            if not a or not b:
                refused.append(f"There is no day {op['a'] if not a else op['b']} in this plan.")
                continue
            for field in _MOVES_WITH_STOPS:
                a[field], b[field] = b.get(field), a.get(field)
            # The arrival or departure day has fewer free hours.
            too_long = [d for d in (a, b)
                        if d.get("available_hours") is not None
                        and float(d.get("hours") or 0) > float(d["available_hours"]) + 0.5
                        and d.get("stops")]
            if too_long:
                plan["days"] = snapshot
                days = {d.get("day_number"): d for d in plan["days"]}
                refused.append(f"Day {too_long[0]['day_number']} has only "
                               f"{too_long[0]['available_hours']:g} free hours (travel that day), "
                               f"so those places do not fit there.")
                continue
            for d in (a, b):
                d["description"] = _template_description(d)
            done_text = f"Swapped the places on day {op['a']} and day {op['b']}"
        elif op["op"] == "lighten_day":
            day = days.get(op["day"])
            if not day:
                refused.append(f"There is no day {op['day']} in this plan.")
                continue
            stops = day.get("stops") or []
            if len(stops) <= 1:
                refused.append(f"Day {op['day']} already has just {len(stops)} stop.")
                continue
            removable = [s for s in stops if not s.get("must_see")] or stops
            drop = min(removable, key=lambda s: s.get("score") or 0)
            day["stops"] = [s for s in stops if s is not drop]
            day.setdefault("extra_ideas", [])
            if drop["name"] not in day["extra_ideas"]:
                day["extra_ideas"].insert(0, drop["name"])
            refresh(day)
            done_text = (f"Day {op['day']} is lighter: moved {drop['name']} to "
                         f"'if you have time'")
        else:  # remove_stop
            found = find_stop(plan, op["name"])
            if not found:
                refused.append(f"I could not find {op['name']} in the plan.")
                continue
            day = days.get(found[0])
            day["stops"] = [s for s in day.get("stops") or [] if s is not found[1]]
            refresh(day)
            done_text = f"Removed {found[1]['name']} from day {found[0]}"

        problems = critic.validate_plan(plan, prefs)
        if problems:
            plan["days"] = snapshot
            days = {d.get("day_number"): d for d in plan["days"]}
            refused.append(f"Could not do that: {problems[0].get('issue', 'it breaks the plan')}")
            continue
        done.append(done_text)

    if done:
        plan["total_km"] = round(sum(float(d.get("total_km") or 0) for d in plan.get("days") or []), 1)
    return done, refused
