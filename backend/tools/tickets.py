"""
Entry tickets: what the places in the plan actually charge.

Before v32 every place had fee "unknown" and the budget only had a flat daily
"entry tickets and activities" allowance. Now the plan adds up the REAL
ticket prices we know, and the budget uses whichever is larger: the
allowance or the real tickets.

The house rule (recommend.py) still holds: never a made-up rupee value.
  * VERIFIED_FEES - prices copied from an official or clearly sourced page,
    with where they came from and when we checked. Indian adult rate.
  * OpenStreetMap's own fee=no tag - a place mapped as free is free.
  * Everything else is counted as "fee not known" and stays covered by the
    daily activities allowance. We say so; we do not guess a number.

Prices change (Jaipur's monuments doubled on 1 Jan 2026), so every entry
carries "checked". Update this table, not the code, when prices move.
"""

import re

CHECKED = "2026-11"

_AGRA = "tajmahal.gov.in/ticketing.aspx (ASI + ADA fee, Indian visitors)"
_ASI_DELHI = "asimustsee.nic.in (ASI Category A rate: Rs 35 online, Rs 40 cash)"
_RAJ_2026 = "Rajasthan Gazette rates from 1 Jan 2026 (reported by Pink City Post)"

# name -> {inr: Indian adult entry, children_free: under-15s free?, note, source}
VERIFIED_FEES = {
    # Agra - Archaeological Survey of India + Agra Development Authority
    "taj mahal": {"inr": 50, "children_free": True, "source": _AGRA,
                  "note": "Rs 200 more to enter the main mausoleum (optional). Closed Fridays."},
    "agra fort": {"inr": 50, "children_free": True, "source": _AGRA},
    "fatehpur sikri": {"inr": 50, "children_free": True, "source": _AGRA},
    "itimad ud daulah": {"inr": 30, "children_free": True, "source": _AGRA},
    "akbars tomb": {"inr": 30, "children_free": True, "source": _AGRA},
    "mehtab bagh": {"inr": 25, "children_free": True, "source": _AGRA},
    "ram bagh": {"inr": 25, "children_free": True, "source": _AGRA},
    # Delhi - ASI Category A (cash price; Rs 5 less when paid online)
    "qutub minar": {"inr": 40, "children_free": True, "source": _ASI_DELHI},
    "red fort": {"inr": 40, "children_free": True, "source": _ASI_DELHI},
    "humayuns tomb": {"inr": 40, "children_free": True, "source": _ASI_DELHI},
    # Jaipur - Rajasthan Department of Archaeology and Museums
    "amer fort": {"inr": 200, "children_free": False, "source": _RAJ_2026},
    "hawa mahal": {"inr": 100, "children_free": False, "source": _RAJ_2026},
    "albert hall museum": {"inr": 100, "children_free": False, "source": _RAJ_2026},
    "jantar mantar jaipur": {"inr": 100, "children_free": False, "source": _RAJ_2026},
    "nahargarh fort": {"inr": 100, "children_free": False, "source": _RAJ_2026},
}

# Other names for the same places.
ALIASES = {
    "amber fort": "amer fort", "amber palace": "amer fort", "amer palace": "amer fort",
    "amber fort and palace": "amer fort", "amer fort and palace": "amer fort",
    "lal qila": "red fort", "red fort complex": "red fort",
    "qutb minar": "qutub minar", "qutub minar complex": "qutub minar",
    "qutb complex": "qutub minar", "qutub complex": "qutub minar",
    "humayun tomb": "humayuns tomb",
    "itmad ud daulah": "itimad ud daulah", "itimad ud daula": "itimad ud daulah",
    "tomb of itimad ud daulah": "itimad ud daulah", "baby taj": "itimad ud daulah",
    "akbar tomb": "akbars tomb", "sikandra": "akbars tomb", "akbars tomb sikandra": "akbars tomb",
    "agra red fort": "agra fort",
    "albert hall": "albert hall museum", "central museum": "albert hall museum",
    "nahargarh": "nahargarh fort",
}

# Jantar Mantar exists in Delhi AND Jaipur at very different prices.
CITY_SPECIFIC = {"jantar mantar": {"jaipur": "jantar mantar jaipur"}}


def _key(name: str) -> str:
    name = re.sub(r"\(.*?\)", " ", (name or "").lower())
    name = name.replace("’", "'").replace("'s", "s").replace("'", "")
    name = re.sub(r"[^a-z0-9 ]+", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def lookup(name: str, city: str = "") -> dict | None:
    """The verified fee entry for a place, or None."""
    key = _key(name)
    key = ALIASES.get(key, key)
    if key in CITY_SPECIFIC:
        city_key = _key(city).split(" ")[0] if city else ""
        key = CITY_SPECIFIC[key].get(city_key, "")
    entry = VERIFIED_FEES.get(key)
    return {**entry, "key": key} if entry else None


def fee_for(stop: dict, city: str = "") -> dict:
    """
    What one stop costs ONE Indian adult, and how sure we are.
        {"inr": 200, "status": "verified", "source": "..."}
        {"inr": 0,   "status": "free",     "source": "OpenStreetMap fee=no"}
        {"inr": None,"status": "unknown"}
    """
    entry = lookup(stop.get("name", ""), city)
    if entry:
        return {"inr": entry["inr"], "status": "verified", "source": entry["source"],
                "children_free": entry.get("children_free", False),
                "note": entry.get("note", ""), "checked": CHECKED}
    fee = str(stop.get("fee") or "").strip().lower()
    if fee in {"no", "free", "0", "none"}:
        return {"inr": 0, "status": "free", "source": "OpenStreetMap: fee=no",
                "children_free": True}
    return {"inr": None, "status": "unknown"}


def trip_tickets(days: list[dict], city: str, adults: int, children: int = 0) -> dict:
    """
    Add up the tickets for every stop in the plan, for the whole group.
    Also writes ticket_inr / ticket_status onto each stop for the UI.
    """
    items, known, unknown = [], 0, 0
    for day in days or []:
        for stop in day.get("stops") or []:
            info = fee_for(stop, city)
            stop["ticket_status"] = info["status"]
            if info["inr"] is None:
                stop.pop("ticket_inr", None)
                unknown += 1
                continue
            stop["ticket_inr"] = info["inr"]
            paying = adults + (0 if info.get("children_free") else children)
            total = info["inr"] * paying
            known += total
            items.append({"day": day.get("day_number"), "name": stop.get("name"),
                          "per_person_inr": info["inr"], "people_paying": paying,
                          "total_inr": total, "status": info["status"],
                          "source": info.get("source", ""), "note": info.get("note", "")})
    return {"known_total_inr": known, "items": items, "unknown_count": unknown,
            "checked": CHECKED}
