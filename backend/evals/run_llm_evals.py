"""
LLM evals: how well does each step that uses the language model do its job?

The app calls the model in five places. Each one has a fixed, hand-labelled
test set in evals/datasets/ and its own scores:

  edit       chat edits ("make day 2 relaxed")  -> operations      precision / recall / F1, exact match
  prefs      trip notes ("we are vegetarian")   -> preferences     case accuracy, field accuracy, false alarms
  reel       Reel caption                        -> city + places   city accuracy, place F1, invented-place rate
  itinerary  fixed plan                          -> day paragraphs  pass rate, invented places, prices, coverage...
  translate  English plan text                   -> Hindi           faithful rate (numbers, times, Rs, {x} kept)

Every score is measured twice where it matters:
  raw      what the model itself answered
  shipped  what the traveller actually sees, after the app's guards and fallbacks
The gap between the two is what the guards are worth.

Three modes:
  --mode rules   No model. Scores the plain-rules fallback every user gets when
                 the model is down. Runs anywhere, no key, deterministic.
  --mode fake    A scripted stand-in model that makes deliberate mistakes
                 (invents a place, mentions a price, changes a number...).
                 Proves the scorers and guards catch them. Deterministic: CI.
  --mode live    The real model on Groq (needs GROQ_API_KEY in backend/.env).
                 Add --judge to also have a model grade the prose 1-5.

Examples (from the backend folder):
  python evals/run_llm_evals.py --mode rules
  python evals/run_llm_evals.py --mode fake --check-baseline
  python evals/run_llm_evals.py --mode live --judge --out evals/reports/live.json
  python evals/run_llm_evals.py --mode live --update-baseline

The checks used for scoring (llm_checks.py) are the SAME functions the app
runs on every real answer, so a guard and its metric can never disagree.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
DATA = HERE / "datasets"
BASELINE = HERE / "baseline.json"
TASKS = ("edit", "prefs", "reel", "itinerary", "translate")

# Metrics where a smaller number is better (everything else: bigger is better).
LOWER_IS_BETTER = {"reel.raw_invented_rate", "reel.shipped_invented_rate",
                   "itinerary.raw_invented_rate", "itinerary.raw_price_rate",
                   "itinerary.raw_weather_rate", "itinerary.raw_order_off_rate",
                   "itinerary.shipped_invented_rate", "itinerary.shipped_price_rate",
                   "itinerary.shipped_weather_rate",
                   "prefs.false_alarm_rate", "edit.none_false_ops"}
TOLERANCE = 0.02          # a score may wobble this much before the baseline check fails


def _setup_env(mode: str) -> None:
    """Must run before the app modules are imported: they read config at import."""
    sys.path.insert(0, str(BACKEND))
    os.environ.setdefault("STRICT_MODE", "false")
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/ghumi_llm_evals.db")
    if mode != "live":
        # Offline modes must never reach the internet, even by accident.
        os.environ["GROQ_API_KEY"] = ""
        import httpx

        async def _blocked(self, request):
            raise httpx.ConnectError("offline eval", request=request)
        httpx.AsyncHTTPTransport.handle_async_request = _blocked


def _load(name: str) -> dict | list:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _ratio(n: float, d: float) -> float:
    return round(n / d, 3) if d else 0.0


def _f1(p: float, r: float) -> float:
    return round(2 * p * r / (p + r), 3) if p + r else 0.0


def _bad(seed: str, every: int) -> bool:
    """Deterministic 'should the fake model make a mistake here?'"""
    return int(hashlib.md5(seed.encode()).hexdigest(), 16) % every == 0


# ---------------------------------------------------------------------------
# The model stand-ins
# ---------------------------------------------------------------------------
class Recorder:
    """Wraps llm.ask_json / ask_text and remembers each raw answer by label."""

    def __init__(self):
        self.raw: dict[str, object] = {}
        self.calls = 0

    def wrap(self, fn):
        async def inner(*args, label: str = "", **kwargs):
            self.calls += 1
            answer = await fn(*args, label=label, **kwargs)
            self.raw[label] = answer
            return answer
        return inner


class FakeModel:
    """
    A scripted model for --mode fake. It knows the right answer (from the
    dataset) and gets a fixed share of cases wrong on purpose, in the ways
    real models go wrong. If the scorers or the guards ever stop catching
    these mistakes, the fake-mode baseline check fails in CI.
    """

    def __init__(self):
        self.case: dict = {}

    async def ask_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.3,
                       label: str = "", trip_id=None, model=None) -> dict:
        c = self.case
        if label == "llm_edit_parse":
            ops = []
            for op in c["expected"]:
                op = dict(op)
                if "contains" in op:
                    op["value"] = "Please " + " ".join(op.pop("contains"))
                ops.append(op)
            if _bad(c["id"], 6) and ops:
                ops = ops[1:]                                   # forgets part of the request
            elif _bad(c["id"] + "v", 7) and ops and isinstance(ops[0].get("value"), int):
                ops[0]["value"] += 1                            # off-by-one number
            if not c["expected"] and _bad(c["id"], 3):
                ops = [{"op": "add_note", "value": c["message"]}]   # acts on small talk
            return {"ops": ops}
        if label == "llm_preferences":
            out = {k: v for k, v in c["expected"].items()}
            if _bad(c["id"], 5):
                out.pop(next(iter(out), ""), None)              # misses one thing
            if _bad(c["id"] + "x", 7):
                out["diet"] = "vegan"                           # reads in a diet nobody asked for
            return out
        if label == "llm_reel":
            places = list(c["places"])
            if _bad(c["id"], 4):
                places.append("Golden Lotus Fort")              # a place the caption never names
            if _bad(c["id"] + "d", 5) and places:
                places = places[:-1]
            city = c["city"][0] if isinstance(c["city"], list) else c["city"]
            return {"destination_city": city and city.title(), "places": places, "days": c.get("days")}
        if label == "llm_translate":
            items = json.loads(user_prompt)["items"]
            out = []
            for row in items:
                text = row["text"]
                keep = re.findall(r"\{\w+\}|\d+(?::\d+)?(?:[.,]\d+)*|Rs|₹|AM|PM", text)
                hindi = "यह योजना का हिंदी अनुवाद है " + " ".join(keep)
                if _bad(text, 5):
                    hindi = re.sub(r"\d+", lambda m: str(int(m.group()) + 1), hindi, count=1)  # changes a number
                elif _bad(text + "e", 9):
                    hindi = text                                # leaves it in English
                out.append({"id": row["id"], "text": hindi.strip()})
            return {"items": out}
        if label == "llm_judge":
            return {"faithful": 4, "useful": 4, "clear": 5, "tone": 4, "note": "scripted judge"}
        return {}

    async def ask_text(self, system_prompt: str, user_prompt: str, temperature: float = 0.6,
                       label: str = "", trip_id=None) -> str:
        if label != "llm_itinerary":
            return ""
        parts = []
        for i, day in enumerate(self.case["days"]):
            names = [s["name"] for s in day["stops"]]
            if not names:
                body = "A travel day: settle in and rest."
            else:
                body = "Start at " + names[0] + "".join(f", then {n}" for n in names[1:]) + "."
            fault = (i + len(self.case["id"])) % 5
            if names and fault == 0:
                body += " Entry is about Rs 500 each."                      # price leak
            elif names and fault == 1:
                body += " End the evening at Golden Lotus Fort."            # invented place
            elif len(names) >= 2 and fault == 2:
                body = "A slow day to wander and soak it all in."           # skips the stops
            elif names and fault == 3 and not day.get("is_wettest"):
                body += " Carry an umbrella, rain is likely."               # weather on a dry day
            parts.append(f"Day {day['day_number']}: {body}")
        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Scorers, one per task
# ---------------------------------------------------------------------------
def _op_matches(pred: dict, exp: dict) -> bool:
    if pred.get("op") != exp.get("op"):
        return False
    if "contains" in exp:
        value = str(pred.get("value", "")).lower()
        return all(w in value for w in exp["contains"])
    return all(pred.get(k) == v for k, v in exp.items())


def score_ops(pred: list[dict], exp: list[dict]) -> tuple[int, int, int]:
    """(matched, predicted, expected) with one-to-one matching."""
    left, matched = list(pred), 0
    for e in exp:
        hit = next((p for p in left if _op_matches(p, e)), None)
        if hit is not None:
            left.remove(hit)
            matched += 1
    return matched, len(pred), len(exp)


async def eval_edit(mode: str, fake: FakeModel, rec: Recorder) -> dict:
    from agent import editor
    data = _load("edit_parse.json")
    plan = {"days": [{"day_number": int(n), "stops": [{"name": s} for s in stops]}
                     for n, stops in data["plan_stops"].items()]}
    req_text = "Delhi to Jaipur, 3 days, 2 travellers, budget Rs 40,000, balanced."
    levels = ("easy", "hard", "none", "holdout")
    totals = {lvl: [0, 0, 0] for lvl in levels}
    exact = {lvl: [0, 0] for lvl in levels}
    raw_t, failures = [0, 0, 0], []
    for case in data["cases"]:
        fake.case = case
        rec.raw.pop("llm_edit_parse", None)
        got = await editor.parse(case["message"], plan, req_text)
        m, p, e = score_ops(got["ops"], case["expected"])
        lvl = case["level"]
        for i, v in enumerate((m, p, e)):
            totals[lvl][i] += v
        ok = m == p == e
        exact[lvl][0] += ok
        exact[lvl][1] += 1
        if not ok:
            failures.append({"id": case["id"], "message": case["message"],
                             "got": got["ops"], "expected": case["expected"], "via": got["via"]})
        raw = rec.raw.get("llm_edit_parse")
        if isinstance(raw, dict):
            rm, rp, re_ = score_ops(editor.clean_ops(raw.get("ops") or [], plan), case["expected"])
            raw_t = [raw_t[0] + rm, raw_t[1] + rp, raw_t[2] + re_]
    allm = sum(t[0] for t in totals.values())
    allp = sum(t[1] for t in totals.values())
    alle = sum(t[2] for t in totals.values())
    prec, recall = _ratio(allm, allp), _ratio(allm, alle)
    out = {
        "cases": len(data["cases"]),
        "precision": prec, "recall": recall, "f1": _f1(prec, recall),
        "exact": _ratio(sum(x[0] for x in exact.values()), sum(x[1] for x in exact.values())),
        "easy_exact": _ratio(*exact["easy"]), "hard_exact": _ratio(*exact["hard"]),
        "holdout_exact": _ratio(*exact["holdout"]),
        "none_false_ops": totals["none"][1],
        "failures": failures,
    }
    if raw_t[1] or raw_t[2]:
        rp, rr = _ratio(raw_t[0], raw_t[1]), _ratio(raw_t[0], raw_t[2])
        out["raw_f1"] = _f1(rp, rr)
    return out


# What the app adds ON PURPOSE when it sees something (not a false alarm).
def _implied(expected: dict) -> dict:
    allow = {"avoid_kinds": set(), "avoid_words": set(), "pace": set(), "max_stops_per_day": set()}
    if expected.get("with_kids"):
        allow["avoid_kinds"] |= {"bar", "pub", "nightclub"}
    if expected.get("limited_mobility"):
        allow["avoid_kinds"].add("peak")
        allow["avoid_words"] |= {"trek", "trail", "hike", "climb"}
        allow["pace"].add("relaxed")
        allow["max_stops_per_day"].add(3)
    if "trek" in (expected.get("avoid_words") or []):
        allow["avoid_words"] |= {"trail", "hike", "climb"}
    if expected.get("pace") == "relaxed":
        allow["max_stops_per_day"].add(3)
    return allow


def _name_hit(name: str, candidates: list[str]) -> bool:
    import llm_checks
    n = _norm(name)
    return any(n == _norm(c) or n in _norm(c) or _norm(c) in n or llm_checks._close(n, _norm(c))
               for c in candidates)


def score_prefs(got: dict, expected: dict) -> tuple[int, int, list[str]]:
    """(fields right, fields checked, false alarms)"""
    import preferences
    right, wrong = 0, []
    for key, want in expected.items():
        have = got.get(key)
        if key == "must_include":
            ok = all(_name_hit(w, have or []) for w in want)
        elif key == "avoid_words":
            ok = all(any(w in h for h in (have or [])) for w in want)
        elif isinstance(want, list):
            ok = set(want) <= set(have or [])
        else:
            ok = have == want
        right += ok
        if not ok:
            wrong.append(f"{key}: wanted {want!r}, got {have!r}")
    allow = _implied(expected)
    alarms = []
    default = preferences.empty()
    for key in ("diet", "pace", "max_stops_per_day", "no_flights_before", "with_kids",
                "limited_mobility", "avoid_kinds", "avoid_words", "avoid_modes", "must_include"):
        if key in expected:
            continue
        have = got.get(key)
        if isinstance(have, list):
            extra = [h for h in have if h not in allow.get(key, set())]
            if extra:
                alarms.append(f"{key}: {extra}")
        elif have != default[key] and have not in allow.get(key, set()):
            alarms.append(f"{key}: {have!r}")
    return right, len(expected), wrong + [f"false alarm {a}" for a in alarms]


async def eval_prefs(mode: str, fake: FakeModel, rec: Recorder) -> dict:
    import preferences
    data = _load("preferences.json")
    right = checked = cases_ok = alarms = 0
    hold = [0, 0]
    failures = []
    for case in data["cases"]:
        fake.case = case
        got = await preferences.understand(case["notes"], 0)
        r, n, problems = score_prefs(got, case["expected"])
        right, checked = right + r, checked + n
        alarms += sum(p.startswith("false alarm") for p in problems)
        if case.get("split") == "holdout":
            hold = [hold[0] + (not problems), hold[1] + 1]
        if not problems:
            cases_ok += 1
        else:
            failures.append({"id": case["id"], "notes": case["notes"], "problems": problems})
    return {"cases": len(data["cases"]), "case_acc": _ratio(cases_ok, len(data["cases"])),
            "field_acc": _ratio(right, checked),
            "false_alarm_rate": _ratio(alarms, len(data["cases"])),
            "holdout_case_acc": _ratio(*hold), "failures": failures}


def _grounded(place: str, caption: str) -> bool:
    """Is this place actually written in the caption (allowing small typos)?"""
    import llm_checks
    low = _norm(caption)
    if _norm(place) in low:
        return True
    words = [w for w in _norm(place).split() if len(w) >= 4 and w not in llm_checks._GENERIC]
    cap_words = low.split()
    return bool(words) and all(any(llm_checks._close(w, c) for c in cap_words) for w in words)


def _place_scores(pred: list[str], exp: list[str], caption: str) -> tuple[int, int, int, int]:
    """(matched, predicted, expected, invented)"""
    left, matched = list(pred), 0
    for e in exp:
        hit = next((p for p in left if _name_hit(p, [e])), None)
        if hit is not None:
            left.remove(hit)
            matched += 1
    invented = sum(not _grounded(p, caption) for p in pred)
    return matched, len(pred), len(exp), invented


async def eval_reel(mode: str, fake: FakeModel, rec: Recorder) -> dict:
    import inspire
    data = _load("reel.json")
    city_ok = 0
    ship, raw, hold = [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]
    failures = []
    for case in data["cases"]:
        fake.case = case
        rec.raw.pop("llm_reel", None)
        got = await inspire.read_places(case["caption"])
        want_city = case["city"] if isinstance(case["city"], list) else [case["city"]]
        have_city = (got.get("destination_city") or None)
        ok_city = (have_city or None) is None if want_city == [None] else \
            bool(have_city) and _norm(have_city) in [_norm(c) for c in want_city if c]
        city_ok += ok_city
        s = _place_scores(got["places"], case["places"], case["caption"])
        ship = [a + b for a, b in zip(ship, s)]
        if case.get("split") == "holdout":
            hold = [a + b for a, b in zip(hold, s)]
        r = rec.raw.get("llm_reel")
        if isinstance(r, dict):
            rs = _place_scores([p for p in r.get("places") or [] if isinstance(p, str)],
                               case["places"], case["caption"])
            raw = [a + b for a, b in zip(raw, rs)]
        if not ok_city or s[0] != s[1] or s[0] != s[2]:
            failures.append({"id": case["id"], "city": have_city, "want_city": case["city"],
                             "places": got["places"], "want_places": case["places"]})
    p, r_ = _ratio(ship[0], ship[1]), _ratio(ship[0], ship[2])
    out = {"cases": len(data["cases"]), "city_acc": _ratio(city_ok, len(data["cases"])),
           "place_precision": p, "place_recall": r_, "place_f1": _f1(p, r_),
           "shipped_invented_rate": _ratio(ship[3], ship[1]),
           "holdout_place_f1": _f1(_ratio(hold[0], hold[1]), _ratio(hold[0], hold[2])),
           "failures": failures}
    if raw[1]:
        out["raw_invented_rate"] = _ratio(raw[3], raw[1])
        out["raw_place_f1"] = _f1(_ratio(raw[0], raw[1]), _ratio(raw[0], raw[2]))
    return out


JUDGE_PROMPT = """You grade one day of a travel itinerary written for an India trip planner.
You get the FIXED PLAN for that day (the truth) and the PARAGRAPH a writer produced.
Score each from 1 (bad) to 5 (excellent):
  faithful: only describes stops, order and timing that are in the plan; invents nothing
  useful:   gives practical, specific guidance (when to go, how to pace it), not filler
  clear:    easy to read in one pass, no repetition
  tone:     warm and confident, like a well-travelled friend; not salesy
Return ONLY JSON: {"faithful":n,"useful":n,"clear":n,"tone":n,"note":"<one short reason>"}"""


async def _judge(day: dict, paragraph: str, llm_mod, judge_model: str | None) -> dict | None:
    plan = "; ".join(f"{s['name']} ({s['kind']}, {s['visit_hours']}h)" for s in day["stops"])
    try:
        raw = await llm_mod.ask_json(
            JUDGE_PROMPT, f"FIXED PLAN: {day.get('travel_note') or ''} {plan or 'no stops'}\n"
                          f"PARAGRAPH: {paragraph}",
            temperature=0.0, label="llm_judge", model=judge_model or None)
    except Exception as e:
        print(f"[judge] skipped a day ({type(e).__name__})")
        return None
    scores = {}
    for k in ("faithful", "useful", "clear", "tone"):
        try:
            scores[k] = max(1, min(5, int(raw.get(k))))
        except (TypeError, ValueError):
            return None
    return scores


async def eval_itinerary(mode: str, fake: FakeModel, rec: Recorder, judge: bool = False) -> dict:
    import config
    import llm
    import llm_checks
    from agent import loop
    from schemas import TripRequest
    plans = _load("itinerary_plans.json")
    keys = ("days", "pass", "invented", "price", "weather", "order_off", "coverage")
    raw = dict.fromkeys(keys, 0.0)
    ship = dict.fromkeys(keys, 0.0)
    judged: dict[str, list[int]] = {}
    failures = []
    model_text = 0

    def add(t, audit):
        t["days"] += 1
        t["pass"] += audit["ok"]
        t["invented"] += bool(audit["invented"])
        t["price"] += audit["price"]
        t["weather"] += audit["weather"]
        t["order_off"] += not audit["order_kept"]
        t["coverage"] += audit["coverage"]

    for case in plans:
        fake.case = case
        req = TripRequest(**{**case["request"],
                             "start_date": date.fromisoformat(case["request"]["start_date"]),
                             "end_date": date.fromisoformat(case["request"]["end_date"])})
        allowed = loop.allowed_names(req, case["tips"], case["stay_name"])
        days = case["days"]
        if mode == "rules" or not config.LLM_ENABLED:
            written = {d["day_number"]: loop._template_description(d) for d in days}
        else:
            prompt = loop.build_itinerary_prompt(req, days, case["tips"],
                                                 {"understood": case["understood"]})
            try:
                text = await llm.ask_text(loop.ITINERARY_PROMPT, prompt, temperature=0.6,
                                          label="llm_itinerary")
            except Exception as e:
                print(f"[itinerary] {case['id']}: model call failed ({type(e).__name__})")
                text = ""
            # Not loop._split_days: it quietly fills a missing day with the
            # template, which would count as the model's own writing here.
            written = {int(n): body.strip() for n, body in
                       re.findall(r"Day\s+(\d+)\s*:\s*(.*?)(?=Day\s+\d+\s*:|\Z)", text or "", re.S)}
        for day in days:
            paragraph = written.get(day["day_number"], "")
            audit = llm_checks.audit_paragraph(paragraph, day, allowed)
            add(raw, audit)
            # What the traveller sees: the app's own guard decides (keep / repair / template).
            guarded, _ = loop.check_paragraph(paragraph, day, allowed)
            shipped = guarded if guarded is not None else loop._template_description(day)
            if guarded is not None:
                model_text += 1
            add(ship, llm_checks.audit_paragraph(shipped, day, allowed))
            if not audit["ok"] or audit["weather"] or not audit["order_kept"]:
                failures.append({"id": f"{case['id']} day {day['day_number']}",
                                 "problems": audit["problems"] or
                                 [p for p in ("weather on a dry day" if audit["weather"] else "",
                                              "order changed" if not audit["order_kept"] else "") if p],
                                 "text": paragraph[:240]})
            if judge and day["stops"]:
                scores = await _judge(day, paragraph, llm, config.JUDGE_MODEL)
                for k, v in (scores or {}).items():
                    judged.setdefault(k, []).append(v)

    def summary(t, prefix):
        n = t["days"] or 1
        return {f"{prefix}_pass": _ratio(t["pass"], n),
                f"{prefix}_invented_rate": _ratio(t["invented"], n),
                f"{prefix}_price_rate": _ratio(t["price"], n),
                f"{prefix}_weather_rate": _ratio(t["weather"], n),
                f"{prefix}_order_off_rate": _ratio(t["order_off"], n),
                f"{prefix}_coverage": _ratio(t["coverage"], n)}

    out = {"plans": len(plans), "days": int(raw["days"]), **summary(raw, "raw"),
           **summary(ship, "shipped"),
           # share of days showing the model's writing (not the plain template)
           "model_text_share": _ratio(model_text, raw["days"]) if mode != "rules" else 0.0,
           "failures": failures}
    if judged:
        out["judge"] = {k: round(sum(v) / len(v), 2) for k, v in judged.items()}
        out["judge"]["days_judged"] = len(next(iter(judged.values())))
        out["judge"]["judge_model"] = ("scripted fake" if mode == "fake" else
                                       config.JUDGE_MODEL or f"{llm.ACTIVE_MODEL} (same as the writer: "
                                                             f"scores may be too kind)")
    return out


async def eval_translate(mode: str, fake: FakeModel, rec: Recorder) -> dict:
    import config
    import llm_checks
    import translate
    data = _load("translate.json")
    lang, texts = data["lang"], data["cases"]
    if not config.LLM_ENABLED:
        return {"cases": len(texts), "skipped": "translation needs a model (use --mode fake or live)"}
    fake.case = {}
    raw_ok = translated = 0
    failures = []
    numbered = list(enumerate(texts))
    got: dict[int, str] = {}
    for batch in translate._batches(numbered):
        try:
            got.update(await translate._translate_batch(batch, lang))
        except Exception as e:
            print(f"[translate] batch failed ({type(e).__name__})")
    for i, source in numbered:
        output = got.get(i, "")
        problems = llm_checks.translation_problems(source, output, lang) if output else ["no answer"]
        if not problems:
            raw_ok += 1
            translated += 1          # shipped in Hindi
        else:
            failures.append({"text": source, "output": output[:160], "problems": problems})
        # Failing ones are shipped in English: never wrong, just not translated.
    return {"cases": len(texts), "raw_faithful": _ratio(raw_ok, len(texts)),
            "shipped_faithful": 1.0, "translated_share": _ratio(translated, len(texts)),
            "failures": failures}


# ---------------------------------------------------------------------------
# Running, printing, baseline
# ---------------------------------------------------------------------------
HEADLINE = {
    "edit": ["f1", "exact", "easy_exact", "hard_exact", "holdout_exact", "none_false_ops", "raw_f1"],
    "prefs": ["case_acc", "field_acc", "holdout_case_acc", "false_alarm_rate"],
    "reel": ["city_acc", "place_f1", "holdout_place_f1", "raw_place_f1", "raw_invented_rate",
             "shipped_invented_rate"],
    "itinerary": ["raw_pass", "shipped_pass", "model_text_share", "shipped_weather_rate",
                  "raw_invented_rate", "raw_price_rate",
                  "raw_weather_rate", "raw_order_off_rate", "raw_coverage", "shipped_invented_rate",
                  "shipped_price_rate"],
    "translate": ["raw_faithful", "shipped_faithful", "translated_share"],
}


def headline(report: dict) -> dict[str, float]:
    flat = {}
    for task, metrics in report["tasks"].items():
        for name in HEADLINE[task]:
            if isinstance(metrics.get(name), (int, float)):
                flat[f"{task}.{name}"] = metrics[name]
    return flat


async def run(mode: str, tasks: list[str], judge: bool) -> dict:
    import config
    import llm
    fake, rec = FakeModel(), Recorder()
    if mode == "rules":
        config.LLM_ENABLED = False
    elif mode == "fake":
        config.LLM_ENABLED = True
        llm.ask_json, llm.ask_text = rec.wrap(fake.ask_json), rec.wrap(fake.ask_text)
    else:
        if not config.LLM_ENABLED:
            raise SystemExit("--mode live needs GROQ_API_KEY in backend/.env")
        await llm.verify_model()
        llm.ask_json, llm.ask_text = rec.wrap(llm.ask_json), rec.wrap(llm.ask_text)

    runners = {"edit": eval_edit, "prefs": eval_prefs, "reel": eval_reel,
               "itinerary": lambda m, f, r: eval_itinerary(m, f, r, judge=judge and mode != "rules"),
               "translate": eval_translate}
    report = {"mode": mode, "model": None if mode == "rules" else
              ("scripted fake" if mode == "fake" else llm.ACTIVE_MODEL), "tasks": {}}
    for task in tasks:
        noise = io.StringIO()
        with contextlib.redirect_stdout(noise):
            report["tasks"][task] = await runners[task](mode, fake, rec)
        if mode == "live":
            print(noise.getvalue(), end="")
    report["model_calls"] = rec.calls
    report["headline"] = headline(report)
    return report


def print_report(report: dict) -> None:
    print(f"\nLLM evals  mode={report['mode']}  model={report['model'] or 'none (plain rules)'}"
          f"  model calls={report['model_calls']}")
    for task, m in report["tasks"].items():
        print(f"\n  {task}")
        if m.get("skipped"):
            print(f"    skipped: {m['skipped']}")
            continue
        for name in HEADLINE[task]:
            if name in m:
                arrow = "  (lower is better)" if f"{task}.{name}" in LOWER_IS_BETTER else ""
                print(f"    {name:<24} {m[name]}{arrow}")
        if "judge" in m:
            print(f"    judge (1-5)              {m['judge']}")
        for f in m.get("failures", [])[:3]:
            print(f"    x {json.dumps(f, ensure_ascii=False)[:150]}")
        if len(m.get("failures", [])) > 3:
            print(f"    ... {len(m['failures']) - 3} more in the JSON report")


def check_baseline(report: dict) -> list[str]:
    if not BASELINE.exists():
        return [f"no baseline file at {BASELINE}"]
    base = json.loads(BASELINE.read_text()).get(report["mode"])
    if not base:
        return [f"no '{report['mode']}' baseline yet: run with --update-baseline once"]
    problems = []
    for name, old in base.items():
        new = report["headline"].get(name)
        if new is None:
            continue
        worse = (new - old) if name in LOWER_IS_BETTER else (old - new)
        # In fake mode the raw_ numbers are the fake model's PLANTED mistakes.
        # If they move at all, a scorer stopped catching (or started inventing)
        # mistakes - that is a broken eval, whichever way it moved.
        if report["mode"] == "fake" and ".raw_" in name:
            worse = abs(new - old)
        if worse > TOLERANCE:
            problems.append(f"{name}: {old} -> {new}")
    return problems


def update_baseline(report: dict) -> None:
    data = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    data[report["mode"]] = report["headline"]
    BASELINE.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    print(f"\nbaseline for mode '{report['mode']}' saved to {BASELINE}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mode", choices=("rules", "fake", "live"), default="rules")
    ap.add_argument("--task", choices=TASKS, action="append",
                    help="run only this task (repeatable); default: all")
    ap.add_argument("--judge", action="store_true", help="also grade itinerary prose 1-5 (fake/live)")
    ap.add_argument("--out", help="write the full JSON report here")
    ap.add_argument("--check-baseline", action="store_true",
                    help="exit 1 if any headline score is worse than evals/baseline.json")
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args(argv)

    _setup_env(args.mode)
    report = asyncio.run(run(args.mode, args.task or list(TASKS), args.judge))
    print_report(report)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=1, ensure_ascii=False))
        print(f"\nfull report: {args.out}")
    if args.update_baseline:
        update_baseline(report)
    if args.check_baseline:
        problems = check_baseline(report)
        if problems:
            print("\nBASELINE CHECK FAILED - these scores got worse (if a change is intended, "
                  "re-run with --update-baseline and commit evals/baseline.json):")
            for p in problems:
                print(f"  {p}")
            return 1
        print("\nbaseline check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
