"""
Pydantic models = the shape of the data going in and out of the API.

FastAPI uses these to validate requests automatically (so a negative budget
or a backwards date range gets rejected before our code even runs) and to
build the docs at http://127.0.0.1:8000/docs.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

INTEREST_CHOICES = [
    "Nature", "Food", "Culture & Heritage", "Adventure",
    "Nightlife", "Shopping", "Relaxation", "Photography", "Spiritual",
]

# How the traveller wants the budget spent. Fitting the budget is always the
# hard rule - this decides what we try FIRST and what we give up LAST.
#
#   budget    squeeze it. Cheapest transport, hostels, street food.
#   balanced  sensible middle. Fly if it fits, otherwise train.
#   comfort   spend the money. Flights and a decent hotel; only drop down
#             if the budget genuinely will not stretch.
TRAVEL_STYLES = ["budget", "balanced", "comfort"]
IST = timezone(timedelta(hours=5, minutes=30))


class CityLocation(BaseModel):
    """The exact Indian city selected in autocomplete, rather than a name guess."""

    id: str = Field(min_length=1, max_length=240)
    name: str = Field(min_length=2, max_length=120)
    lat: float = Field(ge=6, le=37.5, allow_inf_nan=False)
    lon: float = Field(ge=68, le=98.5, allow_inf_nan=False)
    state: str = Field(default="", max_length=120)
    country_code: Literal["in"] = "in"
    iata: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")

    @field_validator("country_code", mode="before")
    @classmethod
    def india_only(cls, value):
        return str(value).strip().lower()

    @field_validator("iata", mode="before")
    @classmethod
    def airport_code(cls, value):
        return str(value).strip().upper() if value else None


class TripRequest(BaseModel):
    """What the frontend sends when you hit 'Plan my trip'."""

    source_city: str = Field(min_length=2, max_length=120, examples=["Dehradun"])
    destination_city: str = Field(min_length=2, max_length=120, examples=["Jaipur"])
    source_location: CityLocation | None = None
    destination_location: CityLocation | None = None
    start_date: date
    end_date: date
    travelers: int = Field(ge=1, le=20, default=2)
    # Optional split. When given, travelers = adults + children. Used to work
    # out how many rooms (or hostel beds) the group needs.
    adults: int | None = Field(default=None, ge=1, le=20)
    children: int = Field(default=0, ge=0, le=15)
    budget_inr: int = Field(ge=1000, le=10_000_000, examples=[25000])
    interests: list[str] = Field(default_factory=list)
    travel_style: str = Field(default="balanced", examples=["comfort"])
    notes: str = Field(default="", max_length=500,
                       examples=["No flights before 8am, we are vegetarian"])

    @field_validator("travel_style")
    @classmethod
    def known_style(cls, v: str) -> str:
        v = (v or "balanced").strip().lower()
        if v not in TRAVEL_STYLES:
            raise ValueError(f"travel_style must be one of {TRAVEL_STYLES}")
        return v

    @field_validator("source_city", "destination_city")
    @classmethod
    def clean_city(cls, v: str) -> str:
        cleaned = v.strip().title()
        if len(cleaned) < 2:
            raise ValueError("City names must contain at least two characters")
        return cleaned

    @model_validator(mode="after")
    def check_dates(self):
        if self.adults is not None:
            self.travelers = self.adults + self.children
            if self.travelers > 20:
                raise ValueError("At most 20 travellers")
        elif self.children >= self.travelers:
            raise ValueError("The group must include at least one adult")
        if self.start_date < datetime.now(IST).date():
            raise ValueError("The trip cannot start in the past")
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        if (self.end_date - self.start_date).days > 21:
            raise ValueError("Trips longer than 21 days are not supported yet")
        for city, location in ((self.source_city, self.source_location),
                               (self.destination_city, self.destination_location)):
            if location and location.name.strip().casefold() != city.split(",")[0].strip().casefold():
                raise ValueError("Selected location does not match the city name; select the city again")
        if self.source_location and self.destination_location:
            if (abs(self.source_location.lat - self.destination_location.lat) < 0.001
                    and abs(self.source_location.lon - self.destination_location.lon) < 0.001):
                raise ValueError("Source and destination are the same place")
        if self.source_city.casefold() == self.destination_city.casefold():
            if not (self.source_location and self.destination_location):
                raise ValueError("Source and destination are the same city")
            def label(location):
                detail = location.state or f"{location.lat:.5f}, {location.lon:.5f}"
                return f"{location.name}, {detail}"
            self.source_city = label(self.source_location)
            self.destination_city = label(self.destination_location)
            if self.source_city == self.destination_city:
                self.source_city += f" ({self.source_location.lat:.5f}, {self.source_location.lon:.5f})"
                self.destination_city += f" ({self.destination_location.lat:.5f}, {self.destination_location.lon:.5f})"
        return self

    @property
    def num_days(self) -> int:
        return max(1, (self.end_date - self.start_date).days + 1)

    @property
    def num_adults(self) -> int:
        return self.adults if self.adults is not None else max(1, self.travelers - self.children)

    @property
    def num_nights(self) -> int:
        return max(1, (self.end_date - self.start_date).days)

    def as_text(self) -> str:
        """A readable one-paragraph version we can paste into an LLM prompt."""
        interests = ", ".join(self.interests) if self.interests else "no specific interests"
        style_text = {
            "budget": "Wants the cheapest possible trip.",
            "balanced": "Wants a sensible balance of cost and comfort.",
            "comfort": "Wants a comfortable trip and is happy to spend the budget on it.",
        }[self.travel_style]

        line = (
            f"Trip from {self.source_city} to {self.destination_city}, "
            f"{self.start_date} to {self.end_date} ({self.num_days} days, {self.num_nights} nights), "
            f"{self.travelers} traveller(s)"
            f"{f' ({self.num_adults} adults, {self.children} children)' if self.children else ''}, "
            f"total budget Rs {self.budget_inr:,}. "
            f"Interests: {interests}. {style_text}"
        )
        if self.notes:
            line += f" Special notes from the traveller: {self.notes}"
        return line


class CityStop(BaseModel):
    """One city of a multi-city trip and how many nights to spend there."""
    city: str = Field(min_length=2, max_length=120, examples=["Agra"])
    nights: int = Field(ge=1, le=14, examples=[2])
    location: CityLocation | None = None

    @field_validator("city")
    @classmethod
    def clean(cls, v: str) -> str:
        cleaned = " ".join(v.split()).strip()
        if len(cleaned) < 2:
            raise ValueError("City name is too short")
        return cleaned


class MultiCityRequest(BaseModel):
    """
    v33: Delhi -> Agra -> Jaipur -> back to Delhi, one budget for all of it.

    The agent plans each city as its own leg (agent/multicity.py): leg 1 goes
    from home to the first city, leg 2 from the first city to the second, and
    so on; then one ride home. Every leg is an ordinary TripRequest, so it
    gets all the same checks as a single-city trip.
    """
    source_city: str = Field(min_length=2, max_length=120, examples=["Delhi"])
    source_location: CityLocation | None = None
    stops: list[CityStop] = Field(min_length=2, max_length=4)
    start_date: date
    travelers: int = Field(ge=1, le=20, default=2)
    adults: int | None = Field(default=None, ge=1, le=20)
    children: int = Field(default=0, ge=0, le=15)
    budget_inr: int = Field(ge=1000, le=10_000_000)
    interests: list[str] = Field(default_factory=list)
    travel_style: str = Field(default="balanced")
    notes: str = Field(default="", max_length=500)
    return_home: bool = True

    @field_validator("travel_style")
    @classmethod
    def known_style(cls, v: str) -> str:
        if v not in TRAVEL_STYLES:
            raise ValueError(f"travel_style must be one of {TRAVEL_STYLES}")
        return v

    @field_validator("interests")
    @classmethod
    def known_interests(cls, v: list[str]) -> list[str]:
        return [i for i in v if i in INTEREST_CHOICES]

    @model_validator(mode="after")
    def check(self):
        if self.adults is not None:
            self.travelers = self.adults + self.children
            if self.travelers > 20:
                raise ValueError("At most 20 travellers")
        elif self.children >= self.travelers:
            raise ValueError("The group must include at least one adult")
        if self.start_date < datetime.now(IST).date():
            raise ValueError("The trip cannot start in the past")
        if self.total_nights > 21:
            raise ValueError("Trips longer than 21 nights are not supported yet")
        names = [self.source_city.split(",")[0].strip().casefold()] + \
                [s.city.split(",")[0].strip().casefold() for s in self.stops]
        for a, b in zip(names, names[1:]):
            if a == b:
                raise ValueError("Two cities in a row are the same - remove one or add nights instead")
        return self

    @property
    def total_nights(self) -> int:
        return sum(s.nights for s in self.stops)

    @property
    def end_date(self) -> date:
        return self.start_date + timedelta(days=self.total_nights)

    @property
    def num_adults(self) -> int:
        return self.adults if self.adults is not None else max(1, self.travelers - self.children)

    @property
    def route_text(self) -> str:
        cities = [self.source_city] + [s.city for s in self.stops]
        if self.return_home:
            cities.append(self.source_city)
        return " → ".join(c.split(",")[0] for c in cities)

    def leg_request(self, index: int, budget_inr: int) -> TripRequest:
        """The ordinary single-city request for leg `index` (0-based)."""
        start = self.start_date + timedelta(days=sum(s.nights for s in self.stops[:index]))
        stop = self.stops[index]
        previous = self.stops[index - 1] if index else None
        return TripRequest(
            source_city=previous.city if previous else self.source_city,
            source_location=previous.location if previous else self.source_location,
            destination_city=stop.city, destination_location=stop.location,
            start_date=start, end_date=start + timedelta(days=stop.nights),
            travelers=self.travelers, adults=self.adults, children=self.children,
            budget_inr=max(1000, int(budget_inr)), interests=self.interests,
            travel_style=self.travel_style, notes=self.notes)


class TripSummary(BaseModel):
    """Short version, used for the 'my trips' list."""
    id: str
    source_city: str
    destination_city: str
    start_date: str
    end_date: str
    travelers: int
    budget_inr: int
    status: str
    fits_budget: bool
    total_cost_inr: int
    created_at: str


class TripDetail(TripSummary):
    """Full version with the actual plan."""
    interests: list[str] = []
    travel_style: str = "balanced"
    notes: str = ""
    plan: dict = {}
    trace: list = []
    replan_rounds: int = 0
    plan_cost_inr: float = 0.0
    plan_ms: float = 0.0
    alerts: list[dict] = []


class TravelerDetails(BaseModel):
    """Collected on the checkout page before the (test mode) payment."""
    full_name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    phone: str = Field(min_length=8, max_length=15)


# ---------------------------------------------------------------------------
# v33: group trips
# ---------------------------------------------------------------------------
class GroupJoin(BaseModel):
    name: str = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def clean(cls, v: str) -> str:
        cleaned = " ".join(v.split()).strip()
        if not cleaned:
            raise ValueError("Please enter a name")
        return cleaned


class GroupVoteIn(BaseModel):
    stop_key: str = Field(min_length=1, max_length=120)
    value: Literal[-1, 0, 1]          # 0 takes your vote back


class GroupExpenseIn(BaseModel):
    amount_inr: int = Field(ge=1, le=1_000_000)
    category: str = Field(default="Other", max_length=30)
    note: str = Field(default="", max_length=120)
    payer_id: str = Field(min_length=1, max_length=32)
    split_ids: list[str] = Field(default_factory=list, max_length=20)


class InspireIn(BaseModel):
    """v33: an Instagram Reel / YouTube link, its caption, or both."""
    url: str | None = Field(default=None, max_length=500)
    text: str | None = Field(default=None, max_length=2200)
