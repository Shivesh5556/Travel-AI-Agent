"""
v34: LLM guardrails and the LLM eval harness.

The guards (llm_checks.py, editor.reconcile, preferences.ground, the Reel
place merge, loop.check_paragraph) run on every real model answer. The eval
harness (evals/run_llm_evals.py) uses the same functions as its scorers.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import inspire
import llm_checks
import preferences
from agent import editor, loop

BACKEND = Path(__file__).resolve().parent.parent

DAY = {
    "day_number": 1, "is_wettest": False, "lunch": {"name": "Laxmi Misthan Bhandar"},
    "extra_ideas": [], "total_km": 12, "hours": 6,
    "stops": [{"name": "Amer Fort", "kind": "fort", "visit_hours": 2.5},
              {"name": "Panna Meena ka Kund", "kind": "stepwell", "visit_hours": 0.5},
              {"name": "Jal Mahal", "kind": "palace", "visit_hours": 0.5}],
}


# ---------------------------------------------------------------- llm_checks
def test_audit_accepts_a_faithful_paragraph_with_a_spelling_variant():
    text = "Begin at Amber Fort early, walk down to Panna Meena ka Kund, and end at Jal Mahal."
    audit = llm_checks.audit_paragraph(text, DAY, ["Jaipur"])
    assert audit["ok"], audit["problems"]
    assert audit["coverage"] == 1.0 and audit["order_kept"]


def test_audit_catches_price_invented_place_and_low_coverage():
    assert "mentions a price" in llm_checks.audit_paragraph(
        "Amer Fort, Panna Meena ka Kund and Jal Mahal. Tickets are Rs 200.", DAY)["problems"]
    invented = llm_checks.audit_paragraph(
        "Amer Fort, Panna Meena ka Kund, Jal Mahal, then Golden Lotus Fort.", DAY)
    assert invented["invented"] == ["Golden Lotus Fort"]
    assert not llm_checks.audit_paragraph("A slow day to wander.", DAY)["ok"]


def test_weather_on_a_dry_day_is_flagged_but_not_fatal():
    audit = llm_checks.audit_paragraph(
        "Amer Fort, Panna Meena ka Kund, Jal Mahal. Carry an umbrella, rain is likely.", DAY)
    assert audit["ok"] and audit["weather"]
    wet = {**DAY, "is_wettest": True}
    assert not llm_checks.audit_paragraph("Amer Fort, Jal Mahal. Rain is likely.", wet)["weather"]


def test_repair_drops_only_the_bad_sentence():
    text = ("Start at Amer Fort before the crowds. Entry is about Rs 500. "
            "Then Panna Meena ka Kund and Jal Mahal at sunset.")
    fixed, dropped = llm_checks.repair_paragraph(text, DAY)
    assert "Rs" not in fixed and "Amer Fort" in fixed and "Jal Mahal" in fixed
    assert dropped == ["a price"]


def test_check_paragraph_keeps_repairs_or_gives_up():
    good = "Amer Fort first, then Panna Meena ka Kund, then Jal Mahal."
    assert loop.check_paragraph(good, DAY) == (good, [])
    text, dropped = loop.check_paragraph(good + " End at Golden Lotus Fort.", DAY)
    assert text == good and dropped == ["a place not in the plan"]
    # Every sentence is bad -> nothing left -> template.
    assert loop.check_paragraph("Golden Lotus Fort costs Rs 300.", DAY) == (None, [])


def test_translation_checks():
    src = "Leave by 6 AM; tickets come to Rs 1,000 for {count} people."
    good = "सुबह 6 AM तक निकलें; {count} लोगों के लिए टिकट Rs 1,000 के हैं।"
    assert llm_checks.translation_problems(src, good, "hi") == []
    assert "numbers changed" in llm_checks.translation_problems(
        src, good.replace("1,000", "1,200"), "hi")
    assert "placeholders changed" in llm_checks.translation_problems(
        src, good.replace("{count}", "चार"), "hi")
    assert "not in the target script" in llm_checks.translation_problems(src, src, "hi")


# ---------------------------------------------------------------- chat edits
PLAN = {"days": [{"day_number": 1, "stops": [{"name": "Amer Fort"}, {"name": "Jal Mahal"}]},
                 {"day_number": 2, "stops": [{"name": "Hawa Mahal"}, {"name": "Jantar Mantar, Jaipur"}]},
                 {"day_number": 3, "stops": [{"name": "Albert Hall Museum"}]}]}


@pytest.mark.parametrize("message,expected", [
    ("can we stretch it to 4 nights?", [{"op": "set_days", "value": 5}]),
    ("two more nights in Jaipur please", [{"op": "change_days", "value": 2}]),
    ("make the trip one day shorter", [{"op": "change_days", "value": -1}]),
    ("We can only spend 30,000", [{"op": "set_budget", "value": 30000}]),
    ("switch the first and second day", [{"op": "swap_days", "a": 1, "b": 2}]),
    ("day 2 looks exhausting", [{"op": "lighten_day", "day": 2}]),
    ("add Nahargarh Fort", [{"op": "add_note", "value": "Must visit Nahargarh Fort."}]),
])
def test_rules_understand_everyday_phrasings(message, expected):
    assert editor.parse_rules(message, PLAN) == expected


def test_rules_remove_a_stop_said_politely():
    ops = editor.parse_rules("I'd rather not see the Albert Hall", PLAN)
    assert ops[0]["op"] == "remove_stop" and ops[0]["name"] == "Albert Hall Museum"


def test_small_amounts_are_not_a_budget():
    assert editor.parse_rules("we can spend 500 on snacks", PLAN) == []


def test_reconcile_trusts_written_numbers_and_keeps_model_only_ops():
    model = [{"op": "set_budget", "value": 40001}, {"op": "add_interest", "value": "Food"}]
    rules = [{"op": "set_budget", "value": 40000}, {"op": "change_days", "value": 1}]
    out = editor.reconcile(model, rules, PLAN)
    assert {"op": "set_budget", "value": 40000} in out          # rules' number wins
    assert {"op": "add_interest", "value": "Food"} in out       # model-only op kept
    assert {"op": "change_days", "value": 1} in out             # forgotten op added back
    assert len(out) == 3


# ---------------------------------------------------------------- preferences
def test_dont_miss_is_not_a_skip():
    assert preferences.parse_rules("don't miss the temples")["avoid_kinds"] == []
    assert preferences.parse_rules("no temples")["avoid_kinds"] == ["place of worship"]


@pytest.mark.parametrize("notes,key,value", [
    ("hum shakahari hain", "diet", "vegetarian"),
    ("religious places aren't really our thing", "avoid_kinds", ["place of worship"]),
    ("I don't do well with heights or long hikes", "avoid_kinds", ["peak"]),
    ("our toddler naps after lunch so keep afternoons light", "pace", "relaxed"),
    ("we'd love to catch the Ganga aarti at Dashashwamedh Ghat", "must_include", ["Dashashwamedh Ghat"]),
])
def test_notes_reader_new_phrasings(notes, key, value):
    assert preferences.parse_rules(notes)[key] == value


def test_ground_drops_what_the_notes_do_not_say():
    model = {**preferences.empty(), "diet": "vegan", "must_include": ["Amer Fort", "Taj Mahal"]}
    out = preferences.ground(model, "We want to see Amer Fort, no museums")
    assert out["diet"] is None and out["must_include"] == ["Amer Fort"]
    assert preferences.ground({**model}, "pure veg food please")["diet"] == "vegan"


# ---------------------------------------------------------------- Reel reader
def test_reel_rules_read_place_first_names_and_new_words():
    found = inspire.parse_rules("Mumbai: Marine Drive at night, Gateway of India, boat on Lake "
                                "Pichola and Laxman Jhula #mumbai")
    for name in ("Marine Drive", "Gateway of India", "Lake Pichola", "Laxman Jhula"):
        assert name in found["places"]


@pytest.mark.asyncio
async def test_reel_keeps_rule_places_the_model_dropped(monkeypatch):
    import config
    import llm

    async def fake(*a, **k):
        return {"destination_city": "Jaipur", "places": ["Amer Fort", "Golden Lotus Fort"], "days": 2}
    monkeypatch.setattr(config, "LLM_ENABLED", True)
    monkeypatch.setattr(llm, "ask_json", fake)
    got = await inspire.read_places("Jaipur in 2 days: Amer Fort and Jal Mahal #jaipur")
    assert got["places"] == ["Amer Fort", "Jal Mahal"]     # invented one filtered, dropped one added


# ---------------------------------------------------------------- the harness
def test_eval_scorers():
    sys.path.insert(0, str(BACKEND))
    from evals import run_llm_evals as ev
    assert ev.score_ops([{"op": "add_note", "value": "Skip museums please"}],
                        [{"op": "add_note", "contains": ["museum"]}]) == (1, 1, 1)
    assert ev.score_ops([{"op": "set_days", "value": 6}], [{"op": "set_days", "value": 5}]) == (0, 1, 1)
    right, n, problems = ev.score_prefs({**preferences.empty(), "diet": "vegan"}, {})
    assert n == 0 and problems == ["false alarm diet: 'vegan'"]


def test_datasets_are_well_formed():
    data = BACKEND / "evals" / "datasets"
    assert len(json.loads((data / "edit_parse.json").read_text())["cases"]) >= 40
    assert len(json.loads((data / "preferences.json").read_text())["cases"]) >= 25
    assert len(json.loads((data / "reel.json").read_text())["cases"]) >= 15
    assert len(json.loads((data / "translate.json").read_text())["cases"]) >= 20
    assert len(json.loads((data / "itinerary_plans.json").read_text())) == 6


@pytest.mark.parametrize("mode", ["rules", "fake"])
def test_llm_evals_meet_the_baseline(mode, tmp_path):
    """Runs in its own process: the harness swaps llm.ask_json for its fake."""
    out = tmp_path / f"{mode}.json"
    run = subprocess.run([sys.executable, "evals/run_llm_evals.py", "--mode", mode,
                          "--check-baseline", "--out", str(out)],
                         cwd=BACKEND, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    report = json.loads(out.read_text())
    assert report["tasks"]["itinerary"]["shipped_pass"] == 1.0
    if mode == "fake":
        it = report["tasks"]["itinerary"]
        # The fake model's planted mistakes are caught...
        assert it["raw_invented_rate"] > 0 and it["raw_price_rate"] > 0
        assert report["tasks"]["reel"]["raw_invented_rate"] > 0
        # ...and none of them reach the traveller.
        assert it["shipped_invented_rate"] == 0 and it["shipped_price_rate"] == 0
        assert report["tasks"]["reel"]["shipped_invented_rate"] == 0
        assert report["tasks"]["translate"]["shipped_faithful"] == 1.0
