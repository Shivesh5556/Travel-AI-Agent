"""
v33: multi-city trips, group trips (votes + expense splitting), plan from a Reel.
"""

import asyncio
from datetime import date, timedelta

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import config
import groups
import inspire
import main
import preferences
from agent import critic, editor, multicity
from database import init_db
from schemas import MultiCityRequest


def multi_body(**changes):
    start = date.today() + timedelta(days=30)
    body = {"source_city": "Delhi", "stops": [{"city": "Agra", "nights": 1}, {"city": "Jaipur", "nights": 2}],
            "start_date": start.isoformat(), "travelers": 2, "budget_inr": 60000,
            "interests": ["Culture & Heritage"], "travel_style": "balanced"}
    body.update(changes)
    return body


# ---------------------------------------------------------------------------
# 1. Multi-city: the request
# ---------------------------------------------------------------------------
class TestMultiCityRequest:
    def test_legs_chain_from_city_to_city(self):
        req = MultiCityRequest(**multi_body())
        assert req.total_nights == 3 and req.route_text == "Delhi → Agra → Jaipur → Delhi"
        first, second = req.leg_request(0, 20000), req.leg_request(1, 30000)
        assert (first.source_city, first.destination_city) == ("Delhi", "Agra")
        assert (second.source_city, second.destination_city) == ("Agra", "Jaipur")
        assert first.end_date == second.start_date           # the day you change cities
        assert second.end_date == req.end_date

    @pytest.mark.parametrize("change, message", [
        ({"stops": [{"city": "Agra", "nights": 1}, {"city": "agra", "nights": 2}]}, "same"),
        ({"stops": [{"city": "Delhi", "nights": 1}, {"city": "Agra", "nights": 2}]}, "same"),
        ({"stops": [{"city": "Agra", "nights": 14}, {"city": "Jaipur", "nights": 8}]}, "21"),
        ({"stops": [{"city": "Agra", "nights": 2}]}, "at least 2"),
    ])
    def test_bad_routes_are_refused(self, change, message):
        with pytest.raises(Exception) as err:
            MultiCityRequest(**multi_body(**change))
        assert message in str(err.value)


# ---------------------------------------------------------------------------
# 2. Multi-city: the pieces
# ---------------------------------------------------------------------------
class TestMultiCityPieces:
    def test_costlier_cities_weigh_more(self):
        assert multicity.leg_weight("Mumbai", 2, 2) > multicity.leg_weight("Varanasi", 2, 2)
        assert multicity.leg_weight("Jaipur", 3, 2) > multicity.leg_weight("Jaipur", 1, 2)

    def test_home_ride_follows_the_style(self):
        options = [{"mode": "train", "total_inr": 1000}, {"mode": "flight", "total_inr": 1250},
                   {"mode": "bus", "total_inr": 900}]
        assert multicity.choose_home_ride(options, "budget")["mode"] == "bus"
        assert multicity.choose_home_ride(options, "comfort")["mode"] == "flight"
        assert multicity.choose_home_ride(options, "balanced")["mode"] == "bus"   # 1250 > 1.3 x 900
        assert multicity.choose_home_ride([], "comfort") is None

    def test_one_way_keeps_the_budget_consistent(self):
        from tools import budget
        result = budget.compute(4000, 6000, 3, 2, 40000, city="Agra")
        plan = {"budget": result, "fits": result["fits"],
                "transport": {"total_inr": 2000, "one_way_total_inr": 2000, "travelers": 2,
                              "return_total_inr": 4000}}
        before = result["total_inr"]
        multicity.to_one_way(plan)
        assert plan["budget"]["lines"][0] == {"label": "Getting there", "amount_inr": 2000}
        assert plan["budget"]["total_inr"] < before
        assert not critic.validate_plan(plan, {})

    def test_hand_over_turns_the_last_day_into_a_travel_morning(self):
        day = {"day_number": 2, "stops": [{"name": "Taj Mahal"}, {"name": "Agra Fort"}],
               "extra_ideas": ["Mehtab Bagh"], "hours": 5, "available_hours": 7}
        moved = multicity.hand_over(day, "Jaipur", {"travel_note": "Leave around 6 AM by train"})
        assert moved == ["Taj Mahal", "Agra Fort"]
        assert day["stops"] == [] and day["available_hours"] == 0.0
        assert day["extra_ideas"][:2] == ["Taj Mahal", "Agra Fort"]
        assert "Jaipur" in day["travel_note"] and "6 AM" in day["travel_note"]


# ---------------------------------------------------------------------------
# 3. Multi-city: the real agent (offline)
# ---------------------------------------------------------------------------
def test_full_multi_city_plan_is_consistent():
    plan = asyncio.run(multicity.plan_multi("t-multi", MultiCityRequest(**multi_body())))
    assert plan["ok"], plan.get("reason")
    assert plan["multi_city"] and len(plan["legs"]) == 2
    assert plan["budget"]["total_inr"] <= 60000 and plan["fits"]
    assert not critic.validate_plan(plan, {})
    for leg in plan["legs"]:
        assert not critic.validate_plan(leg["plan"], leg["plan"].get("preferences")), leg["city"]
        assert leg["plan"]["transport"]["one_way_leg"]
    # Agra's last day is the travel morning; Jaipur covers that date.
    agra_last = plan["legs"][0]["plan"]["days"][-1]
    assert agra_last["stops"] == [] and "Jaipur" in agra_last["travel_note"]
    dates = [d["date"] for d in plan["days"]]
    assert len(dates) == len(set(dates)) == 4            # 3 nights -> 4 calendar days, no repeats
    labels = [l["label"] for l in plan["budget"]["lines"]]
    assert labels[:2] == [multicity.LINE_BETWEEN, multicity.LINE_HOME]


def test_impossible_multi_city_budget_is_refused_honestly():
    plan = asyncio.run(multicity.plan_multi("t-multi-poor", MultiCityRequest(**multi_body(budget_inr=3000))))
    assert plan["ok"] is False and plan["reason"]
    if plan.get("minimum_needed_inr"):
        assert plan["minimum_needed_inr"] > 3000


# ---------------------------------------------------------------------------
# 4. Groups: the maths
# ---------------------------------------------------------------------------
class TestGroupMaths:
    def test_split_in_whole_rupees_adds_up(self):
        parts = groups.split_amount(100, ["a", "b", "c"])
        assert parts == {"a": 34, "b": 33, "c": 33} and sum(parts.values()) == 100

    def test_balances_sum_to_zero_and_settle_in_few_payments(self):
        members = ["a", "b", "c", "d"]
        expenses = [{"payer_id": "a", "amount_inr": 1200, "split_ids": members},
                    {"payer_id": "b", "amount_inr": 400, "split_ids": ["b", "c"]},
                    {"payer_id": "d", "amount_inr": 301, "split_ids": []}]       # [] = everyone
        balance = groups.balances(expenses, members)
        assert sum(balance.values()) == 0
        payments = groups.settle_up(balance)
        assert len(payments) <= len(members) - 1
        after = dict(balance)
        for pay in payments:
            after[pay["from"]] += pay["amount_inr"]
            after[pay["to"]] -= pay["amount_inr"]
        assert all(v == 0 for v in after.values())

    def test_spending_is_compared_with_the_right_budget_lines(self):
        budget = {"lines": [{"label": "Getting there and back", "amount_inr": 4000},
                            {"label": "Stay (2 nights)", "amount_inr": 6000},
                            {"label": "Food", "amount_inr": 3000}]}
        rows = {r["category"]: r for r in groups.spent_vs_plan(
            [{"category": "Food", "amount_inr": 3500}, {"category": "Other", "amount_inr": 200}], budget)}
        assert rows["Travel"]["planned_inr"] == 4000 and rows["Food"]["over"] is True
        assert rows["Other"] == {"category": "Other", "planned_inr": 0, "spent_inr": 200, "over": False}

    def test_votes_become_notes_the_planner_understands(self):
        stops = [{"key": "amer fort", "name": "Amer Fort"}, {"key": "jal mahal", "name": "Jal Mahal"},
                 {"key": "albert hall museum", "name": "Albert Hall Museum"}]
        votes = [{"member_id": m, "stop_key": "amer fort", "value": 1} for m in "abc"] + \
                [{"member_id": "a", "stop_key": "jal mahal", "value": 1}] + \
                [{"member_id": m, "stop_key": "albert hall museum", "value": -1} for m in "ab"]
        notes = groups.group_notes(stops, groups.vote_summary(votes), members=4)
        assert notes == "Must visit Amer Fort. Skip the place Albert Hall Museum."
        read = preferences.parse_rules(notes)
        assert read["must_include"] == ["Amer Fort"]
        assert read["avoid_words"] == ["albert hall museum"]
        assert "museum" not in read["avoid_kinds"]          # one museum, not all of them

    def test_plain_skip_still_means_the_whole_kind(self):
        assert preferences.parse_rules("skip museums")["avoid_kinds"] == ["museum"]

    def test_editor_uses_the_precise_wording_for_names(self):
        assert editor.parse_rules("skip Nahargarh Fort", {"days": []}) == \
            [{"op": "add_note", "value": "Skip the place Nahargarh Fort"}]


# ---------------------------------------------------------------------------
# 5. Reels
# ---------------------------------------------------------------------------
class TestReelReading:
    @pytest.mark.parametrize("url", [
        "http://www.instagram.com/reel/abc", "https://evil.example.com/reel/abc",
        "https://user:pw@www.instagram.com/reel/abc", "https://www.instagram.com:8443/reel/abc",
        "file:///etc/passwd", "https://169.254.169.254/latest/meta-data"])
    def test_only_https_instagram_and_youtube(self, url):
        with pytest.raises(inspire.InspireError):
            inspire.check_url(url)

    def test_caption_rules(self):
        found = inspire.parse_rules(
            "POV: 3 days in Jaipur 💗 Amer Fort at sunrise, then Panna Meena ka Kund and Jal Mahal. "
            "Nahargarh Fort sunset #jaipur")
        assert found["destination_city"] == "Jaipur" and found["days"] == 3
        assert found["places"] == ["Amer Fort", "Panna Meena ka Kund", "Jal Mahal", "Nahargarh Fort"]

    def test_hashtag_city_and_hinglish(self):
        found = inspire.parse_rules("hidden gems 🏖️ Butterfly Beach aur Chapora Fort. 2D1N #goa")
        assert found == {"destination_city": "Goa", "places": ["Butterfly Beach", "Chapora Fort"], "days": 2}

    def test_notes_are_one_must_visit_per_place(self):
        notes = inspire.as_notes(["Amer Fort", "Panna Meena ka Kund"])
        assert preferences.parse_rules(notes)["must_include"] == ["Amer Fort", "Panna Meena ka Kund"]

    def test_model_may_only_return_names_in_the_caption(self, monkeypatch):
        monkeypatch.setattr(config, "LLM_ENABLED", True)

        async def fake(system, user, **kw):
            return {"destination_city": "Jaipur", "places": ["Amer Fort", "Invented Palace"], "days": 2}

        monkeypatch.setattr(inspire.llm, "ask_json", fake)
        found = asyncio.run(inspire.read_places("Two days in Jaipur at Amer Fort"))
        assert found["places"] == ["Amer Fort"] and found["via"] == "model"

    def test_instagram_login_wall_gives_no_caption(self, monkeypatch):
        page = ('<html><meta property="og:description" content="Log in to Instagram to see this.">')

        def handler(request):
            return httpx.Response(200, text=page)

        _patch_client(monkeypatch, handler)
        assert asyncio.run(inspire.fetch_caption("https://www.instagram.com/reel/abc/")) == ""

    def test_instagram_caption_is_read_and_cleaned(self, monkeypatch):
        page = ('<meta property="og:description" content="1,234 likes, 56 comments - wanderer on '
                'March 3, 2026: &quot;Kasol in 2 days: Evergreen Cafe and Chalal Trek #kasol&quot;">')
        _patch_client(monkeypatch, lambda request: httpx.Response(200, text=page))
        caption = asyncio.run(inspire.fetch_caption("https://www.instagram.com/reel/abc/"))
        assert caption == "Kasol in 2 days: Evergreen Cafe and Chalal Trek #kasol"

    def test_redirects_are_not_followed(self, monkeypatch):
        _patch_client(monkeypatch, lambda request: httpx.Response(
            302, headers={"Location": "http://169.254.169.254/"}))
        assert asyncio.run(inspire.fetch_caption("https://www.instagram.com/reel/abc/")) == ""


def _patch_client(monkeypatch, handler):
    real = httpx.AsyncClient

    class Fake(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(inspire.httpx, "AsyncClient", Fake)


# ---------------------------------------------------------------------------
# 6. API
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def client(monkeypatch):
    await init_db()
    main._recent_plans.clear()
    main._running_plans.clear()
    for name in ("MAX_EDITS_PER_HOUR", "MAX_SHARES_PER_HOUR", "MAX_GROUP_ACTIONS_PER_HOUR",
                 "MAX_INSPIRE_PER_HOUR", "MAX_TRIPS_PER_HOUR"):
        monkeypatch.setattr(config, name, 1000)
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as c:
        assert (await c.post("/api/session")).status_code == 200
        yield c


async def _wait(client, trip_id):
    for _ in range(150):
        await asyncio.sleep(0.1)
        data = (await client.get(f"/api/trips/{trip_id}")).json()
        if data["status"] in ("done", "failed"):
            return data
    raise AssertionError("planning did not finish")


async def _single_trip(client):
    start = date.today() + timedelta(days=30)
    body = {"source_city": "Delhi", "destination_city": "Jaipur", "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=2)).isoformat(), "travelers": 2, "budget_inr": 45000,
            "interests": ["Culture & Heritage"], "notes": "my wife is pregnant, go easy"}
    trip_id = (await client.post("/api/trips", json=body)).json()["id"]
    data = await _wait(client, trip_id)
    assert data["status"] == "done"
    return trip_id, data


@pytest.mark.asyncio
async def test_api_multi_city_trip(client):
    response = await client.post("/api/trips/multi", json=multi_body())
    assert response.status_code == 202, response.text
    trip = response.json()
    assert trip["destination_city"] == "Agra → Jaipur"
    data = await _wait(client, trip["id"])
    assert data["status"] == "done" and data["plan"]["multi_city"]
    # chat edits are refused with a clear message, sharing and calendars work
    edit = await client.post(f"/api/trips/{trip['id']}/edit", json={"message": "budget 80k"})
    assert edit.status_code == 422 and "multi-city" in edit.json()["detail"]
    share = (await client.post(f"/api/trips/{trip['id']}/share")).json()
    shared = (await client.get(f"/api/shared/{share['token']}")).json()
    assert shared["plan"]["legs"] and all("preferences" not in leg["plan"] for leg in shared["plan"]["legs"])
    ics = (await client.get(f"/api/trips/{trip['id']}/calendar.ics")).text
    assert "in Agra" in ics and "in Jaipur" in ics


@pytest.mark.asyncio
async def test_api_group_trip_end_to_end(client):
    trip_id, data = await _single_trip(client)
    made = (await client.post(f"/api/trips/{trip_id}/group")).json()
    again = (await client.post(f"/api/trips/{trip_id}/group")).json()
    assert made["token"] == again["token"] and made["url"].endswith(f"?group={made['token']}")
    token = made["token"]

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as friend:
        await friend.post("/api/session")
        page = (await friend.get(f"/api/groups/{token}")).json()
        assert "pregnant" not in str(page)                       # notes never reach the group
        stops = page["stops"]
        assert stops and page["me"] is None

        # joining, and names must be unique
        priya = (await friend.post(f"/api/groups/{token}/members", json={"name": "Priya"})).json()
        rahul = (await client.post(f"/api/groups/{token}/members", json={"name": "Rahul"})).json()
        dup = await friend.post(f"/api/groups/{token}/members", json={"name": "priya"})
        assert dup.status_code == 409
        pk, rk = {"X-Member-Key": priya["member_key"]}, {"X-Member-Key": rahul["member_key"]}

        # votes: need a key, must be a real stop, can be changed and taken back
        assert (await friend.post(f"/api/groups/{token}/votes",
                                  json={"stop_key": stops[0]["key"], "value": 1})).status_code == 401
        assert (await friend.post(f"/api/groups/{token}/votes", headers=pk,
                                  json={"stop_key": "not a stop", "value": 1})).status_code == 422
        for value in (1, -1, 1):
            assert (await friend.post(f"/api/groups/{token}/votes", headers=pk,
                                      json={"stop_key": stops[0]["key"], "value": value})).status_code == 200
        await client.post(f"/api/groups/{token}/votes", headers=rk, json={"stop_key": stops[0]["key"], "value": 1})

        # expenses
        bad = await friend.post(f"/api/groups/{token}/expenses", headers=pk,
                                json={"amount_inr": 500, "payer_id": "nobody", "category": "Food"})
        assert bad.status_code == 422
        first = (await friend.post(f"/api/groups/{token}/expenses", headers=pk,
                                   json={"amount_inr": 1000, "payer_id": priya["member_id"],
                                         "category": "Food", "note": "Dinner"})).json()
        await client.post(f"/api/groups/{token}/expenses", headers=rk,
                          json={"amount_inr": 301, "payer_id": rahul["member_id"], "category": "Travel",
                                "split_ids": [rahul["member_id"], priya["member_id"]]})
        # only the person who added an expense can remove it
        assert (await client.delete(f"/api/groups/{token}/expenses/{first['id']}",
                                    headers=rk)).status_code == 403

        view = (await friend.get(f"/api/groups/{token}", headers=pk)).json()
        assert view["me"] == priya["member_id"]
        assert view["stops"][0]["votes"] == {"up": 2, "down": 0, "mine": 1}
        assert view["total_spent_inr"] == 1301
        assert sum(b["balance_inr"] for b in view["balances"]) == 0
        # Priya paid 1000 (500 each); Rahul paid 301 split Rahul-first: 151 + 150.
        # Priya: +1000 - 500 - 150 = +350, Rahul: +301 - 500 - 151 = -350.
        assert view["settle_up"] == [{"from": rahul["member_id"], "to": priya["member_id"],
                                      "amount_inr": 350, "from_name": "Rahul", "to_name": "Priya"}]
        assert view["group_notes"].startswith(f"Must visit {view['stops'][0]['name']}.")


@pytest.mark.asyncio
async def test_expired_group_is_gone_and_purged(client):
    from datetime import datetime, timezone
    import monitor
    from database import SessionLocal
    from db_models import GroupMember, TripGroup
    trip_id, _ = await _single_trip(client)
    token = (await client.post(f"/api/trips/{trip_id}/group")).json()["token"]
    await client.post(f"/api/groups/{token}/members", json={"name": "Asha"})
    async with SessionLocal() as session:
        group = await session.get(TripGroup, token)
        group.expires_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        await session.commit()
    assert (await client.get(f"/api/groups/{token}")).status_code == 404
    assert await monitor.purge_expired_groups() >= 1
    from sqlalchemy import select
    async with SessionLocal() as session:
        left = (await session.execute(select(GroupMember).where(GroupMember.group_token == token))).all()
    assert left == []


@pytest.mark.asyncio
async def test_api_inspire(client):
    ok = await client.post("/api/inspire", json={"text": "3 days in Jaipur: Amer Fort and Hawa Mahal"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["destination_city"] == "Jaipur" and body["notes"] == "Must visit Amer Fort. Must visit Hawa Mahal."
    assert (await client.post("/api/inspire", json={})).status_code == 422
    bad = await client.post("/api/inspire", json={"url": "https://evil.example.com/x"})
    assert bad.status_code == 422
    nothing = await client.post("/api/inspire", json={"text": "best biryani ever"})
    assert nothing.status_code == 422 and "could not spot" in nothing.json()["detail"]


@pytest.mark.asyncio
async def test_agent_scorecard_includes_multi_city():
    import eval_agent
    rows, card = await eval_agent.run(2, live=False, multi=4)
    assert card["multi_city"]["crashed"] == 0
    assert card["multi_city"]["contract_errors"] == 0
    assert card["multi_city"]["fits_budget"] in (None, 1.0)
