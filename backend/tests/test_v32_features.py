"""
v32: Postgres URLs, share links, calendar files, chat edits, entry tickets,
real road times, seasonal hotel prices, the tips search and the agent scorecard.
"""

import asyncio
import json
from datetime import date, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import calendar_export
import config
import main
from agent import critic, editor
from database import init_db
from tools import budget, city_prices, routing, stays, tickets


# ---------------------------------------------------------------------------
# A small, valid plan to work on (no network, no agent)
# ---------------------------------------------------------------------------
def _stop(name, lat, lon, hours=1.5, score=50, must=False, fee="unknown", kind="monument"):
    return {"name": name, "kind": kind, "lat": lat, "lon": lon, "visit_hours": hours,
            "score": score, "must_see": must, "fee": fee, "leg_km": 2.0}


def small_plan():
    days = [
        {"day_number": 1, "date": "2027-01-10", "start_hour": 9.0, "available_hours": 9.0,
         "stops": [_stop("Amer Fort", 26.9855, 75.8513, 3, 80, True),
                   _stop("Jal Mahal", 26.9535, 75.8462, 1, 30)],
         "lunch": {"name": "Local Dhaba"}, "extra_ideas": [], "notes": [], "hours": 5.0,
         "total_km": 20, "description": "Forts.", "travel_note": ""},
        {"day_number": 2, "date": "2027-01-11", "start_hour": 9.0, "available_hours": 9.0,
         "stops": [_stop("Hawa Mahal", 26.9239, 75.8267, 1, 70),
                   _stop("City Palace", 26.9258, 75.8237, 2, 40),
                   _stop("Jantar Mantar, Jaipur", 26.9248, 75.8246, 1, 20)],
         "lunch": None, "extra_ideas": [], "notes": [], "hours": 4.5, "total_km": 6,
         "description": "Old city.", "travel_note": ""},
        {"day_number": 3, "date": "2027-01-12", "start_hour": 9.0, "available_hours": 2.0,
         "stops": [_stop("Albert Hall Museum", 26.9116, 75.8195, 1.5, 30)],
         "lunch": None, "extra_ideas": [], "notes": [], "hours": 1.8, "total_km": 4,
         "description": "Museum, then home.", "travel_note": "Leave by noon."},
    ]
    result = budget.compute(4000, 6000, days=3, travelers=2, budget_inr=40000, city="Jaipur")
    return {"ok": True, "days": days, "budget": result, "fits": result["fits"],
            "stay": {"name": "Hotel", "lat": 26.92, "lon": 75.82},
            "destination": {"lat": 26.91, "lon": 75.79},
            "transport": {"total_inr": 2000}, "preferences": {}}


def a_request(**changes):
    start = date.today() + timedelta(days=30)
    body = {"source_city": "Delhi", "destination_city": "Jaipur",
            "start_date": start.isoformat(), "end_date": (start + timedelta(days=2)).isoformat(),
            "travelers": 2, "budget_inr": 30000, "interests": ["Food"],
            "travel_style": "balanced", "notes": ""}
    body.update(changes)
    return body


# ---------------------------------------------------------------------------
# 1. Postgres URLs
# ---------------------------------------------------------------------------
class TestDatabaseUrl:
    def test_neon_style_url(self):
        url, args = config.normalise_database_url(
            "postgresql://u:p@ep-x.neon.tech/ghumi?sslmode=require&channel_binding=require")
        assert url == "postgresql+asyncpg://u:p@ep-x.neon.tech/ghumi"
        assert args == {"ssl": True}

    def test_heroku_style_url(self):
        url, args = config.normalise_database_url("postgres://u:p@host:5432/db")
        assert url == "postgresql+asyncpg://u:p@host:5432/db" and args == {}

    def test_other_query_params_survive(self):
        url, _ = config.normalise_database_url("postgresql://h/db?sslmode=disable&application_name=gg")
        assert url.endswith("?application_name=gg")

    def test_sqlite_and_empty_are_untouched(self):
        assert config.normalise_database_url("sqlite+aiosqlite:///./x.db") == ("sqlite+aiosqlite:///./x.db", {})
        assert config.normalise_database_url("")[0].startswith("sqlite+aiosqlite")


# ---------------------------------------------------------------------------
# 2. Calendar files
# ---------------------------------------------------------------------------
class TestCalendar:
    def test_one_all_day_event_per_day_and_one_per_stop(self):
        ics = calendar_export.build_ics(small_plan(), "Jaipur, Rajasthan", "t1")
        assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
        assert ics.count("BEGIN:VEVENT") == 3 + 6
        assert "DTSTART;VALUE=DATE:20270110" in ics

    def test_times_are_utc(self):
        # Day 1 starts 09:00 IST; first stop after a 2 km hop (~6 min) -> 03:36 UTC
        ics = calendar_export.build_ics(small_plan(), "Jaipur", "t1")
        assert "DTSTART:20270110T0336" in ics

    def test_lines_are_folded_and_text_escaped(self):
        plan = small_plan()
        plan["days"][0]["description"] = "Long; text, with commas " * 10
        ics = calendar_export.build_ics(plan, "Jaipur", "t1")
        assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
        assert "\\;" in ics and "\\," in ics

    def test_nothing_after_ten_pm(self):
        plan = small_plan()
        plan["days"][0]["start_hour"] = 20.5
        for stop, start, end in calendar_export.stop_times(plan["days"][0]):
            assert end <= 22.0


# ---------------------------------------------------------------------------
# 3. Entry tickets
# ---------------------------------------------------------------------------
class TestTickets:
    def test_aliases_and_city_specific_names(self):
        assert tickets.lookup("Amber Fort")["inr"] == 200
        assert tickets.lookup("Humayun's Tomb")["inr"] == 40
        assert tickets.lookup("Jantar Mantar", "Jaipur, Rajasthan")["inr"] == 100
        assert tickets.lookup("Jantar Mantar", "Delhi") is None     # different place, no verified price

    def test_unknown_stays_unknown_and_osm_free_is_free(self):
        assert tickets.fee_for({"name": "Some Bazaar"})["inr"] is None
        assert tickets.fee_for({"name": "A Ghat", "fee": "no"})["inr"] == 0

    def test_children_free_only_where_the_source_says(self):
        days = [{"day_number": 1, "stops": [{"name": "Taj Mahal"}, {"name": "Hawa Mahal"}]}]
        result = tickets.trip_tickets(days, "Agra", adults=2, children=1)
        by_name = {i["name"]: i for i in result["items"]}
        assert by_name["Taj Mahal"]["total_inr"] == 100          # under-15s free at ASI sites
        assert by_name["Hawa Mahal"]["total_inr"] == 300         # no such rule found: all pay

    def test_budget_uses_the_larger_of_allowance_and_tickets(self):
        base = budget.compute(0, 0, 2, 2, 100000)
        allowance = next(l for l in base["lines"] if l["label"] == budget.TICKETS_LABEL)["amount_inr"]
        same = budget.with_tickets(base, allowance - 100)
        assert same["total_inr"] == base["total_inr"]
        more = budget.with_tickets(base, allowance + 1000)
        assert more["subtotal_inr"] == base["subtotal_inr"] + 1000
        assert budget.with_tickets(more, allowance + 1000)["total_inr"] == more["total_inr"]  # idempotent

    def test_tickets_can_tip_a_trip_over_budget_and_lines_still_add_up(self):
        base = budget.compute(0, 0, 2, 2, 0)
        base = {**base, "budget_inr": base["total_inr"], "fits": True, "over_by_inr": 0}
        over = budget.with_tickets(base, 99999)
        assert over["fits"] is False and over["over_by_inr"] > 0
        plan = {"budget": over, "fits": over["fits"], "days": [], "transport": None}
        assert not [v for v in critic.validate_plan(plan, {}) if v["kind"] == "budget_inconsistent"]

    def test_finish_money_writes_tickets_onto_the_plan(self):
        from agent.loop import finish_money
        from schemas import TripRequest
        plan = small_plan()
        finish_money(plan, TripRequest(**a_request()))
        assert plan["tickets"]["known_total_inr"] == (200 + 100 + 100 + 100) * 2
        assert plan["days"][0]["stops"][0]["ticket_inr"] == 200
        assert plan["tickets"]["unknown_count"] == 2              # Jal Mahal, City Palace
        assert "no published price" in plan["tickets"]["note"]


# ---------------------------------------------------------------------------
# 4. Seasons
# ---------------------------------------------------------------------------
class TestSeasons:
    def test_known_peaks(self):
        assert city_prices.season_factor("Goa", "2026-12-28", "2027-01-01")["factor"] == 1.5
        assert city_prices.season_factor("Manali", "2027-05-10", "2027-05-13")["factor"] == 1.3
        assert city_prices.season_factor("Varanasi, UP", "2026-11-07", "2026-11-09")["label"] == "Diwali week"

    def test_ordinary_dates_are_unchanged(self):
        assert city_prices.season_factor("Varanasi", "2027-02-02", "2027-02-05")["factor"] == 1.0

    def test_only_estimated_prices_move(self):
        quoted = {"price_per_night_inr": 3000, "total_inr": 9000, "price_is_estimate": False}
        guessed = {"price_per_night_inr": 3000, "total_inr": 9000, "price_is_estimate": True}
        stays.apply_season([quoted, guessed], "Goa", "2026-12-28", "2026-12-31")
        assert quoted["price_per_night_inr"] == 3000
        assert guessed["price_per_night_inr"] == 4500 and guessed["total_inr"] == 13500
        stays.apply_season([guessed], "Goa", "2026-12-28", "2026-12-31")     # never twice
        assert guessed["price_per_night_inr"] == 4500


# ---------------------------------------------------------------------------
# 5. Road times
# ---------------------------------------------------------------------------
class TestRouting:
    def test_without_a_key_hours_are_left_alone(self, monkeypatch):
        monkeypatch.setattr(config, "GEOAPIFY_ENABLED", False)
        plan = small_plan()
        before = [d["hours"] for d in plan["days"]]
        summary = asyncio.run(routing.attach_drive_times(plan["days"], (26.92, 75.82)))
        assert summary["days_routed"] == 0
        assert [d["hours"] for d in plan["days"]] == before
        assert plan["days"][0]["drive_source"] == routing.SOURCE_ESTIMATE
        assert all("drive_min" in s for d in plan["days"] for s in d["stops"])

    def test_real_roads_update_the_day_and_trim_an_overlong_one(self, monkeypatch):
        monkeypatch.setattr(config, "GEOAPIFY_ENABLED", True)
        monkeypatch.setattr(config, "GEOAPIFY_API_KEY", "test")
        calls = []

        async def fake_get_json(url, params=None, **kw):
            calls.append(params["waypoints"])
            legs = params["waypoints"].count("|")
            # 50 minutes and 12 km per leg: slow hill roads
            return {"results": [{"legs": [{"distance": 12000, "time": 3000}] * legs}]}

        monkeypatch.setattr(routing.webclient, "get_json", fake_get_json)
        plan = small_plan()
        asyncio.run(routing.attach_drive_times(plan["days"], (26.92, 75.82)))
        day1, day3 = plan["days"][0], plan["days"][2]
        assert day1["drive_source"] == routing.SOURCE_LIVE
        assert day1["stops"][0]["drive_min"] == 50 and day1["stops"][0]["road_km"] == 12.0
        assert day1["hours"] == round(4 + 150 / 60, 1)
        # Day 3 has 2 free hours: one stop + 100 min of driving does not fit,
        # but it is the only stop, so it stays.
        assert len(day3["stops"]) == 1
        # Day 2: 4 visit-hours + 4 legs x 50 min = 7.3h <= 9h free, nothing moved
        assert len(plan["days"][1]["stops"]) == 3

    def test_an_overlong_day_loses_its_least_important_stop(self, monkeypatch):
        monkeypatch.setattr(config, "GEOAPIFY_ENABLED", True)

        async def fake_get_json(url, params=None, **kw):
            legs = params["waypoints"].count("|")
            return {"results": [{"legs": [{"distance": 30000, "time": 5400}] * legs}]}

        monkeypatch.setattr(routing.webclient, "get_json", fake_get_json)
        plan = small_plan()
        day = plan["days"][1]                      # 3 stops, 9 free hours, 4 legs x 1.5h
        asyncio.run(routing.attach_drive_times([day], (26.92, 75.82)))
        names = [s["name"] for s in day["stops"]]
        assert "Jantar Mantar, Jaipur" not in names          # lowest score went first
        assert day["extra_ideas"][0] in {"Jantar Mantar, Jaipur", "City Palace"}
        assert any("real road" in n for n in day["notes"])

    def test_a_bad_answer_falls_back(self, monkeypatch):
        monkeypatch.setattr(config, "GEOAPIFY_ENABLED", True)

        async def broken(url, params=None, **kw):
            return {"results": [{"legs": []}]}

        monkeypatch.setattr(routing.webclient, "get_json", broken)
        assert asyncio.run(routing.road_legs([(1, 1), (2, 2)])) is None


# ---------------------------------------------------------------------------
# 6. Chat editor
# ---------------------------------------------------------------------------
class TestEditorParsing:
    @pytest.mark.parametrize("message, expected", [
        ("make day 2 relaxed", [{"op": "lighten_day", "day": 2}]),
        ("budget 40k", [{"op": "set_budget", "value": 40000}]),
        ("increase budget by 5000", [{"op": "change_budget", "value": 5000}]),
        ("add 5000 to budget", [{"op": "change_budget", "value": 5000}]),
        ("budget 60k and add one more day", [{"op": "set_budget", "value": 60000},
                                             {"op": "change_days", "value": 1}]),
        ("reduce budget by 1 lakh", [{"op": "change_budget", "value": -100000}]),
        ("add one more day", [{"op": "change_days", "value": 1}]),
        ("make it 5 days", [{"op": "set_days", "value": 5}]),
        ("swap day 1 and day 3", [{"op": "swap_days", "a": 1, "b": 3}]),
        ("cheaper hotel", [{"op": "set_style", "value": "budget"}]),
        ("we are 4 people now", [{"op": "set_travelers", "value": 4}]),
        ("more food please", [{"op": "add_interest", "value": "Food"}]),
        ("skip museums", [{"op": "add_note", "value": "skip museums"}]),
        ("no temples", [{"op": "add_note", "value": "no temples"}]),
    ])
    def test_rules(self, message, expected):
        assert editor.parse_rules(message, small_plan()) == expected

    def test_a_named_stop_is_found_in_the_plan(self):
        assert editor.parse_rules("remove jal mahal", small_plan()) == \
            [{"op": "remove_stop", "name": "Jal Mahal", "day": 1}]

    def test_small_talk_is_not_a_change(self):
        assert editor.parse_rules("hello there", small_plan()) == []

    def test_model_output_is_clipped_and_filtered(self):
        ops = editor.clean_ops([
            {"op": "set_budget", "value": 5}, {"op": "delete_everything"},
            {"op": "set_style", "value": "royal"}, {"op": "set_days", "value": 99},
            {"op": "remove_stop", "name": "Not In The Plan"}, "junk",
            {"op": "swap_days", "a": 2, "b": 2}], small_plan())
        assert ops == [{"op": "set_budget", "value": 1000}, {"op": "set_days", "value": 22},
                       {"op": "add_note", "value": "Skip the place Not In The Plan"}]

    def test_model_is_used_when_on(self, monkeypatch):
        monkeypatch.setattr(config, "LLM_ENABLED", True)

        async def fake(system, user, **kw):
            return {"ops": [{"op": "set_style", "value": "comfort"}]}

        monkeypatch.setattr(editor.llm, "ask_json", fake)
        out = asyncio.run(editor.parse("treat ourselves a bit", small_plan(), "trip"))
        assert out == {"ops": [{"op": "set_style", "value": "comfort"}], "via": "model"}

    def test_rules_take_over_when_the_model_fails(self, monkeypatch):
        monkeypatch.setattr(config, "LLM_ENABLED", True)

        async def down(*a, **k):
            raise RuntimeError("rate limited")

        monkeypatch.setattr(editor.llm, "ask_json", down)
        out = asyncio.run(editor.parse("budget 40k", small_plan(), "trip"))
        assert out["via"] == "rules" and out["ops"][0]["value"] == 40000


class TestEditorApplying:
    def test_trip_changes_make_a_valid_request(self):
        req, said = editor.apply_to_request(a_request(), [
            {"op": "change_budget", "value": 10000}, {"op": "change_days", "value": 1},
            {"op": "add_note", "value": "vegetarian"}, {"op": "add_interest", "value": "Nature"}])
        assert req.budget_inr == 40000 and req.num_days == 4
        assert req.notes == "vegetarian" and "Nature" in req.interests
        assert len(said) == 4

    def test_an_invalid_result_is_refused_with_a_reason(self):
        with pytest.raises(ValueError):
            editor.apply_to_request(a_request(children=2, adults=1, travelers=3),
                                    [{"op": "set_travelers", "value": 2}])

    def test_lighten_moves_the_least_important_non_must_see_stop(self):
        plan = small_plan()
        done, refused = editor.apply_to_plan(plan, [{"op": "lighten_day", "day": 2}])
        assert done and not refused
        names = [s["name"] for s in plan["days"][1]["stops"]]
        assert names and "Jantar Mantar, Jaipur" not in names
        assert plan["days"][1]["extra_ideas"][0] == "Jantar Mantar, Jaipur"

    def test_remove_stop(self):
        plan = small_plan()
        done, _ = editor.apply_to_plan(plan, [{"op": "remove_stop", "name": "Jal Mahal"}])
        assert done and [s["name"] for s in plan["days"][0]["stops"]] == ["Amer Fort"]

    def test_swap_is_refused_when_the_short_day_cannot_hold_it(self):
        plan = small_plan()
        before = json.dumps(plan["days"], sort_keys=True)
        done, refused = editor.apply_to_plan(plan, [{"op": "swap_days", "a": 1, "b": 3}])
        assert not done and "free hours" in refused[0]
        assert json.dumps(plan["days"], sort_keys=True) == before        # undone

    def test_swap_moves_places_but_keeps_dates(self):
        plan = small_plan()
        done, _ = editor.apply_to_plan(plan, [{"op": "swap_days", "a": 1, "b": 2}])
        assert done
        assert plan["days"][0]["date"] == "2027-01-10"
        assert plan["days"][0]["stops"][0]["name"] == "Hawa Mahal"

    def test_unknown_day(self):
        _, refused = editor.apply_to_plan(small_plan(), [{"op": "lighten_day", "day": 9}])
        assert "no day 9" in refused[0]


# ---------------------------------------------------------------------------
# 7. API: edit, share, calendar (real agent, offline)
# ---------------------------------------------------------------------------
pytestmark_api = pytest.mark.asyncio


@pytest_asyncio.fixture
async def client(monkeypatch):
    await init_db()
    main._recent_plans.clear()
    main._running_plans.clear()
    monkeypatch.setattr(config, "MAX_EDITS_PER_HOUR", 100)
    monkeypatch.setattr(config, "MAX_SHARES_PER_HOUR", 100)
    transport = ASGITransport(app=main.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.post("/api/session")).status_code == 200
        yield c


async def _wait(client, trip_id):
    for _ in range(100):
        await asyncio.sleep(0.1)
        data = (await client.get(f"/api/trips/{trip_id}")).json()
        if data["status"] in ("done", "failed"):
            return data
    raise AssertionError("planning did not finish")


async def _planned(client, **changes):
    body = a_request(budget_inr=45000, **changes)
    trip_id = (await client.post("/api/trips", json=body)).json()["id"]
    data = await _wait(client, trip_id)
    assert data["status"] == "done", data["plan"].get("reason")
    return trip_id, data


@pytest.mark.asyncio
async def test_plan_has_tickets_season_and_drive_times(client):
    _, data = await _planned(client)
    plan = data["plan"]
    assert plan["tickets"]["known_total_inr"] >= 0 and "note" in plan["tickets"]
    assert "season" in plan
    assert all(d.get("drive_source") for d in plan["days"] if d.get("stops"))
    assert not critic.validate_plan(plan, plan.get("preferences"))


@pytest.mark.asyncio
async def test_local_edit_changes_the_plan_at_once(client):
    trip_id, data = await _planned(client)
    busy = max(data["plan"]["days"], key=lambda d: len(d["stops"]))
    if len(busy["stops"]) < 2:
        pytest.skip("offline plan has no day with two stops")
    response = await client.post(f"/api/trips/{trip_id}/edit",
                                 json={"message": f"make day {busy['day_number']} relaxed"})
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == "local" and response.json()["applied"]
    after = (await client.get(f"/api/trips/{trip_id}")).json()["plan"]
    day = next(d for d in after["days"] if d["day_number"] == busy["day_number"])
    assert len(day["stops"]) == len(busy["stops"]) - 1
    assert after["edits"][-1]["message"].startswith("make day")
    assert not critic.validate_plan(after, after.get("preferences"))


@pytest.mark.asyncio
async def test_trip_edit_replans_and_keeps_history(client):
    trip_id, _ = await _planned(client)
    response = await client.post(f"/api/trips/{trip_id}/edit",
                                 json={"message": "budget 60k and add one more day"})
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == "replan"
    data = await _wait(client, trip_id)
    assert data["status"] == "done"
    assert data["budget_inr"] == 60000 and len(data["plan"]["days"]) == 4
    assert data["plan"]["edits"][-1]["applied"]


@pytest.mark.asyncio
async def test_meaningless_edit_is_422_with_examples(client):
    trip_id, _ = await _planned(client)
    response = await client.post(f"/api/trips/{trip_id}/edit", json={"message": "hello there"})
    assert response.status_code == 422 and response.json()["examples"]


@pytest.mark.asyncio
async def test_share_link_is_public_read_only_and_private_bits_are_left_out(client):
    trip_id, _ = await _planned(client, notes="my wife is pregnant, go easy")
    first = (await client.post(f"/api/trips/{trip_id}/share")).json()
    again = (await client.post(f"/api/trips/{trip_id}/share")).json()
    assert first["token"] == again["token"]                   # same plan, same link
    assert first["url"].endswith(f"/?share={first['token']}")

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as stranger:
        shared = await stranger.get(f"/api/shared/{first['token']}")       # no session at all
        assert shared.status_code == 200
        data = shared.json()
        assert data["read_only"] and data["plan"]["days"]
        text = json.dumps(data)
        assert "pregnant" not in text and "preferences" not in data["plan"]
        ics = await stranger.get(f"/api/shared/{first['token']}/calendar.ics")
        assert ics.status_code == 200 and ics.headers["content-type"].startswith("text/calendar")
        assert (await stranger.get("/api/shared/not-a-real-token-123456")).status_code == 404
        # the stranger cannot touch the original trip
        assert (await stranger.get(f"/api/trips/{trip_id}")).status_code == 401


@pytest.mark.asyncio
async def test_expired_share_is_gone(client, monkeypatch):
    from datetime import datetime, timezone
    from database import SessionLocal
    from db_models import SharedTrip
    trip_id, _ = await _planned(client)
    token = (await client.post(f"/api/trips/{trip_id}/share")).json()["token"]
    async with SessionLocal() as session:
        shared = await session.get(SharedTrip, token)
        shared.expires_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        await session.commit()
    assert (await client.get(f"/api/shared/{token}")).status_code == 404
    import monitor
    assert await monitor.purge_expired_shares() >= 1


@pytest.mark.asyncio
async def test_owner_calendar_download(client):
    trip_id, _ = await _planned(client)
    response = await client.get(f"/api/trips/{trip_id}/calendar.ics")
    assert response.status_code == 200
    assert "BEGIN:VCALENDAR" in response.text and "attachment" in response.headers["content-disposition"]


# ---------------------------------------------------------------------------
# 8. Measurement harnesses
# ---------------------------------------------------------------------------
def test_new_search_beats_the_old_one():
    from rag import eval_retrieval
    old = eval_retrieval.relevance_scores("tfidf")
    new = eval_retrieval.relevance_scores("bm25")
    assert new["recall@5"] > old["recall@5"] and new["mrr"] >= old["mrr"]
    city = eval_retrieval.city_scores("bm25")
    assert city["cities_found"] == city["cities"]


def test_city_picker_names_find_local_tips():
    from rag.retriever import retriever
    results = retriever.search("Culture & Heritage", city="Jaipur, Rajasthan", top_k=3)
    assert results and all(r["city"] == "jaipur" for r in results)


@pytest.mark.asyncio
async def test_agent_scorecard_small_run():
    import eval_agent
    rows, card = await eval_agent.run(8, live=False)
    assert card["crashed"] == 0
    assert card["contract_errors"] == 0
    assert card["fits_budget"] in (None, 1.0)
