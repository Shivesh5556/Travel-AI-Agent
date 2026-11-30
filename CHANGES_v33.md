# v33 - multi-city trips, group trips, plan from a Reel

| # | Feature | Main files |
|---|---|---|
| 1 | Multi-city trips on one budget | `agent/multicity.py`, `schemas.py` (MultiCityRequest), `MultiCityView.jsx`, `TripForm.jsx` |
| 2 | Group trips: vote on places, split expenses, compare with the plan | `groups.py`, `db_models.py` (4 tables), `main.py`, `GroupView.jsx` |
| 3 | Plan from an Instagram Reel / YouTube link / caption | `inspire.py`, `ReelImport.jsx` |
| + | Multi-city trips in the agent scorecard | `eval_agent.py --multi 12` |
| + | "Skip the place X" removes one named place (not every museum) | `preferences.py`, `agent/editor.py` |

Tests: backend 409 passed (35 new in `tests/test_v33_features.py`), frontend 17 passed, build OK.
Multi-city and group flows were also run against a real PostgreSQL 16 server, and every
new page was clicked through in a real browser (no console errors).

No new setup is needed on Render. Optional settings: `GROUP_TTL_DAYS` (30),
`MAX_GROUP_ACTIONS_PER_HOUR` (120), `MAX_INSPIRE_PER_HOUR` (30).

---

## 1. Multi-city trips

Form: "Several cities" - 2 to 4 cities, nights in each, come back home or not.
API: `POST /api/trips/multi`.

How it works (`agent/multicity.py`): it does not re-implement planning; it coordinates
the single-city agent.
1. Prices the ride home first and sets it aside.
2. Prices the fare into every city, then splits the rest by what each city will cost:
   nights x (daily costs at that city's price level + a hotel night there) + the fare.
3. Plans each city as an ordinary trip (all checks, notes, tickets, road times).
   The single-city solver counts a return fare; we keep only one way, so it is given
   its share plus that phantom return, otherwise every city would be under-funded.
4. If a city does not fit its share but the trip has room, it is planned again with
   what it needs. If it is still short, the earlier city that spent most is re-planned
   with a little less, then the short city is tried again.
5. The day you change cities is one consistent story: you leave in the morning (the
   next city's plan already timed your arrival that way), and the first city's stops
   that morning move to "if you have time". The final day is re-timed for the real
   ride home.
6. One budget for the whole trip, checked by the same critic.

When a trip cannot fit, it says what the whole trip needs, e.g. "The whole trip needs
about Rs 21,416 and the budget is Rs 21,000: the cities before Mumbai come to Rs 11,257,
Mumbai needs about Rs 8,453 and the ride home about Rs 1,706."

Not yet: chat edits for multi-city trips (it says so and asks to plan again from the
form); weather alerts from the background monitor (single-city only).

## 2. Group trips

Owner: "Start a group trip" on a finished plan -> one link (`/?group=...`), 30 days.
Friends join with just a name (no account), then:
- vote 👍 / 👎 on every stop,
- log expenses: amount, category, who paid, who shares it,
- see spending against the PLANNED budget per category (Travel, Stay, Food,
  Local transport, Tickets & activities),
- see who owes whom in the fewest payments (at most n-1),
- "Plan again with the group's picks": the form is filled in with the trip and
  notes like "Must visit Amer Fort. Skip the place Albert Hall Museum."

Design choices worth knowing:
- Members, votes and expenses are separate tables, so two friends saving at the same
  moment cannot overwrite each other (a JSON list would lose one).
- A member's key is random and only its SHA-256 is stored, like a password. Only the
  person who added an expense can remove it.
- Money is split in whole rupees: Rs 100 among 3 is 34 + 33 + 33, never 33.33.
- The group sees a snapshot without the owner's notes.

## 3. Plan from a Reel

Home page: paste an Instagram Reel / YouTube link, or the caption.
API: `POST /api/inspire {"url": ..., "text": ...}`.
- The model reads the caption (Hinglish too); it may only return place names that
  really appear in the caption. Plain rules are the fallback.
- Each place becomes a "Must visit X." note; you pick which to keep.
- Honest limit: Instagram usually hides captions from servers unless logged in. Then
  the app asks you to paste the caption, which always works. It reads the caption,
  not the video.
- Safety: the server fetches only https Instagram/YouTube links, never follows
  redirects and reads at most 1.5 MB, so it cannot be used to reach other addresses.

## Scorecard (offline, `python eval_agent.py --multi 12`)

| | trips | crashed | fits budget | contract errors | overlong days | refused honestly |
|---|---|---|---|---|---|---|
| single-city | 50 | 0 | 100% | 0 | 0 of 125 | 100% |
| multi-city | 12 | 0 | 100% | 0 | 0 of 37 | 100% |

Multi-city plans are checked as a whole AND city by city.
