"""
v35: live flight fares and hotel rates (Google Flights / Google Hotels via
SerpApi), honest labels for Duffel test-mode fares, quota protection, and
links to check and book on the official site.

No test touches the network: SerpApi answers are built from the response
shape in SerpApi's documentation (serpapi.com/google-flights-api,
serpapi.com/google-hotels-api, serpapi.com/account-api).
"""
from datetime import date

import pytest

import cache
import config
from tools import serpapi, stays, transport


def flight_group(price, legs, minutes=95):
    return {"flights": legs, "total_duration": minutes, "price": price, "type": "One way"}


def leg(dep, arr, dep_time, arr_time, airline="IndiGo", number="6E 2131"):
    return {"departure_airport": {"name": dep, "id": dep, "time": dep_time},
            "arrival_airport": {"name": arr, "id": arr, "time": arr_time},
            "duration": 95, "airline": airline, "flight_number": number}


FLIGHTS = {
    "search_metadata": {"status": "Success",
                        "google_flights_url": "https://www.google.com/travel/flights?tfs=abc"},
    "search_parameters": {"engine": "google_flights", "outbound_date": "2026-12-20"},
    "best_flights": [
        flight_group(9400, [leg("DEL", "JAI", "2026-12-20 06:15", "2026-12-20 07:20")], 65),
        # Google answered with a nearby airport (JDH, not JAI): not our route.
        flight_group(5000, [leg("DEL", "JDH", "2026-12-20 08:00", "2026-12-20 09:30")]),
    ],
    "other_flights": [
        flight_group(12800, [leg("DEL", "BOM", "2026-12-20 10:00", "2026-12-20 12:10", "Air India", "AI 101"),
                             leg("BOM", "JAI", "2026-12-20 14:00", "2026-12-20 15:45", "Air India", "AI 612")], 345),
        # A different day: Google quietly moved the date.
        flight_group(4000, [leg("DEL", "JAI", "2026-12-21 06:15", "2026-12-21 07:20", number="6E 9")]),
        flight_group(0, [leg("DEL", "JAI", "2026-12-20 20:00", "2026-12-20 21:05", number="6E 7")]),
    ],
    "price_insights": {"lowest_price": 9400, "price_level": "typical",
                       "typical_price_range": [8000, 11000]},
}

HOTELS = {
    "search_metadata": {"status": "Success"},
    "search_parameters": {"check_in_date": "2026-12-20", "check_out_date": "2026-12-23"},
    "properties": [
        {"type": "hotel", "name": "Hotel Pearl Palace", "link": "https://hotelpearlpalace.com",
         "gps_coordinates": {"latitude": 26.9196, "longitude": 75.7900},
         "rate_per_night": {"lowest": "₹2,450", "extracted_lowest": 2450},
         "extracted_hotel_class": 3, "overall_rating": 4.6, "reviews": 3100},
        {"type": "hotel", "name": "Zostel Jaipur",
         "gps_coordinates": {"latitude": 26.9260, "longitude": 75.8200},
         "rate_per_night": {"extracted_lowest": 850}},
        # Google answered for another city: 230 km away.
        {"type": "hotel", "name": "Far Away Inn",
         "gps_coordinates": {"latitude": 28.61, "longitude": 77.21},
         "rate_per_night": {"extracted_lowest": 1500}},
        # No price for these dates.
        {"type": "hotel", "name": "Sold Out Hotel",
         "gps_coordinates": {"latitude": 26.92, "longitude": 75.80}, "rate_per_night": {}},
    ],
}

JAIPUR = (26.9124, 75.7873)


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(config, "SERPAPI_API_KEY", "test-key")
    monkeypatch.setattr(serpapi, "_quota", {"checked": 0.0, "left": None})


@pytest.fixture
def fake_http(monkeypatch):
    """Serves the account and search answers; records every call."""
    calls = []
    answers = {"account": {"total_searches_left": 200}, "search": FLIGHTS}

    async def get_json(url, params=None, label="", headers=None, ttl=None, timeout=None):
        calls.append((label, dict(params or {})))
        return answers["account"] if "account" in url else answers["search"]
    monkeypatch.setattr(serpapi.webclient, "get_json", get_json)
    return calls, answers


# ---------------------------------------------------------------- parsing
def test_flights_keep_only_our_route_and_day():
    offers = serpapi.parse_flights(FLIGHTS, "DEL", "JAI", "2026-12-20", 2)
    assert [o["total_inr"] for o in offers] == [9400, 12800]
    first = offers[0]
    assert first["per_person_inr"] == 4700 and first["price_is_estimate"] is False
    assert first["depart"] == "06:15" and first["stops"] == "Non-stop" and first["duration"] == "1h 05m"
    assert "typical" in first["price_insight"] and "8,000-11,000" in first["price_insight"]
    assert first["book_url"].startswith("https://www.google.com/travel/flights")
    assert offers[1]["carrier"] == "Air India" and offers[1]["stops"] == "1 stop"


def test_hotels_drop_other_cities_and_unpriced():
    found = serpapi.parse_hotels(HOTELS, "jaipur", *JAIPUR)
    assert [h["name"] for h in found] == ["Hotel Pearl Palace", "Zostel Jaipur"]
    assert found[0]["price_per_night_inr"] == 2450 and found[0]["live_rate"]
    assert found[1]["kind"] == "hotel" and found[1]["book_url"].startswith("https://www.google.com/maps/")


def test_changed_dates_are_rejected():
    assert serpapi._dates_match(HOTELS, check_in_date="2026-12-20", check_out_date="2026-12-23")
    assert not serpapi._dates_match(HOTELS, check_in_date="2026-12-21", check_out_date="2026-12-23")


# ---------------------------------------------------------------- quota + cache
@pytest.mark.asyncio
async def test_no_key_means_no_calls(monkeypatch, fake_http):
    monkeypatch.setattr(config, "SERPAPI_API_KEY", "")
    assert await serpapi.search_flights("DEL", "JAI", "2026-12-20", 1) == []
    assert fake_http[0] == []


@pytest.mark.asyncio
async def test_same_search_is_cached(key, fake_http):
    calls, _ = fake_http
    first = await serpapi.search_flights("DEL", "JAI", "2026-12-20", 2)
    again = await serpapi.search_flights("DEL", "JAI", "2026-12-20", 2)
    assert first == again and first
    assert [label for label, _ in calls].count("serpapi_flights") == 1
    # The API key never ends up inside our own cache key.
    assert "test-key" not in serpapi._key("flights", o="DEL", d="JAI", date="2026-12-20", n=2)


@pytest.mark.asyncio
async def test_stops_before_the_monthly_limit(key, fake_http, monkeypatch):
    calls, answers = fake_http
    answers["account"] = {"total_searches_left": config.SERPAPI_RESERVE}
    assert await serpapi.search_flights("DEL", "GOI", "2026-12-24", 1) == []
    assert [label for label, _ in calls] == ["serpapi_account"]


@pytest.mark.asyncio
async def test_error_answer_is_not_data(key, fake_http):
    _, answers = fake_http
    answers["search"] = {"search_metadata": {"status": "Error"}, "error": "Run out of searches."}
    assert await serpapi.search_flights("DEL", "BLR", "2026-12-25", 1) == []


# ---------------------------------------------------------------- transport
@pytest.mark.asyncio
async def test_live_fares_come_first(monkeypatch, key):
    async def live(*a):
        return serpapi.parse_flights(FLIGHTS, "DEL", "JAI", "2026-12-20", 1)
    monkeypatch.setattr(serpapi, "search_flights", live)
    monkeypatch.setattr(config, "STRICT_MODE", False)
    offers = await transport.search_flights("Delhi", "Mumbai", "2026-12-20", 1)
    assert offers[0]["provider"] == "google_flights"


@pytest.mark.asyncio
async def test_duffel_test_fares_are_labelled_samples(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"offers": [{
                "owner": {"name": "Duffel Airways"}, "total_currency": "GBP", "total_amount": "80.00",
                "slices": [{"duration": "PT2H", "segments": [{
                    "marketing_carrier_flight_number": "ZZ1",
                    "departing_at": "2026-12-20T06:00:00", "arriving_at": "2026-12-20T08:00:00"}]}]}]}}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return Response()
    monkeypatch.setattr(transport.httpx, "AsyncClient", Client)
    monkeypatch.setattr(config, "DUFFEL_API_KEY", "duffel_test_abc")
    monkeypatch.setattr(config, "DUFFEL_IS_TEST", True)
    offers = await transport._duffel_search("DEL", "BOM", "2026-12-20", 1)
    assert offers[0]["price_is_estimate"] and offers[0]["price_is_sample"]
    assert "not a real price" in offers[0]["source"]


@pytest.mark.asyncio
async def test_ground_transport_links_to_official_sites():
    options = await transport.search_ground_transport("Delhi", "Jaipur", 2)
    by_mode = {o["mode"]: o for o in options}
    assert by_mode["train"]["book_url"] == transport.IRCTC_URL
    assert by_mode["bus"]["book_url"] == "https://www.redbus.in/bus-tickets/delhi-to-jaipur"


# ---------------------------------------------------------------- hotels
def our_stays():
    return [
        {"name": "Hotel Pearl Palace", "kind": "hotel", "area": "Jaipur", "stars": 3, "lat": 26.9199,
         "lon": 75.7905, "price_per_night_inr": 3000, "total_inr": 9000, "price_is_estimate": True,
         "source": "openstreetmap (real property, estimated price)", "source_count": 1},
        {"name": "Mid-range hotel in Jaipur", "kind": "hotel", "area": "Jaipur", "stars": 3,
         "lat": JAIPUR[0], "lon": JAIPUR[1], "price_per_night_inr": 2800, "total_inr": 8400,
         "price_is_estimate": True, "is_price_band": True, "source": "typical rate"},
    ]


@pytest.mark.asyncio
async def test_live_rates_replace_estimates_and_add_hotels(key, fake_http):
    _, answers = fake_http
    answers["search"] = HOTELS
    found = our_stays()
    result = await stays.add_live_rates(found, "Jaipur", *JAIPUR, date(2026, 12, 20), date(2026, 12, 23), 2)
    assert result == {"matched": 1, "added": 1, "source": "Google Hotels via SerpApi"}
    pearl = next(s for s in found if s["name"] == "Hotel Pearl Palace")
    assert pearl["price_per_night_inr"] == 2450 and pearl["total_inr"] == 7350
    assert pearl["price_is_estimate"] is False and pearl["source_count"] == 2
    assert not any(s.get("is_price_band") for s in found)       # real listings replace the bands
    assert any(s["name"] == "Zostel Jaipur" for s in found)
    # Season adjustment only moves estimates, never a live rate.
    stays.apply_season(found, "goa", date(2026, 12, 28), date(2027, 1, 2))
    assert pearl["price_per_night_inr"] == 2450
    priced = stays.price_for_group(found, 4)
    assert "live rate" in next(s for s in priced if s["name"] == "Hotel Pearl Palace")["price_basis_note"]


@pytest.mark.asyncio
async def test_no_key_leaves_stays_alone(monkeypatch):
    monkeypatch.setattr(config, "SERPAPI_API_KEY", "")
    found = our_stays()
    result = await stays.add_live_rates(found, "Jaipur", *JAIPUR, date(2026, 12, 20), date(2026, 12, 23))
    assert result["matched"] == 0 and found == our_stays()


def test_every_real_stay_gets_a_booking_link():
    priced = stays.price_for_group(our_stays(), 2)
    assert priced[0]["book_url"].startswith("https://www.google.com/maps/search/?api=1&query=")
    assert "book_url" not in priced[1]          # a typical-rate band is not a place you can book


def test_serpapi_alone_is_enough_for_strict_mode(monkeypatch):
    monkeypatch.setattr(config, "STRICT_MODE", True)
    monkeypatch.setattr(config, "DUFFEL_ENABLED", False)
    monkeypatch.setattr(config, "SERPAPI_ENABLED", True)
    assert "SERPAPI_API_KEY" not in [m["key"] for m in config.missing_required_keys()]
    monkeypatch.setattr(config, "SERPAPI_ENABLED", False)
    assert "SERPAPI_API_KEY" in [m["key"] for m in config.missing_required_keys()]


@pytest.fixture(autouse=True)
async def _clean_cache():
    cache._memory_cache.clear()
    yield
    cache._memory_cache.clear()
