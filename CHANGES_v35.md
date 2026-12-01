# Ghumi Ghumi v35: real prices where free ones exist, honest labels everywhere else

These changes are based on the "Free Real-Time Travel APIs in 2026" report.
`docs/free_travel_apis.md` summarises what is still free and why the other
APIs were skipped.

## 1. Fix: Duffel test fares were treated as real

A `duffel_test_` key is Duffel's **test mode**, which makes up its prices and
uses a pretend airline called "Duffel Airways". The app counted those prices
as real fares (`price_is_estimate: False`).

Now they are marked `price_is_sample: True` and counted as estimates. The card
says **"sample fare, not a real price"**, and the source line says so too. A
live Duffel key is still treated as real. `config.DUFFEL_IS_TEST` is worked
out from the key.

## 2. New: live flight fares and hotel rates (SerpApi)

The new file is `tools/serpapi.py`. It is optional and switches on with
`SERPAPI_API_KEY`. The free plan gives 250 searches a month.

- **Flights:** Google Flights is tried first. Results are one-way economy
  fares for the whole group, in rupees. Each fare also carries Google's note,
  such as "this fare is typical for this route (usually Rs 8,000-11,000)", and
  its own Google Flights link.
- **Hotels:** after the hotel search, `stays.add_live_rates()` makes one
  Google Hotels search for the trip's dates. It matches Google's hotels to
  ours (same name, within 1 km) and swaps in the live nightly rate. It also
  adds up to 6 priced hotels we had not found. "Typical rate" placeholders
  are dropped once real priced hotels exist. The seasonal adjustment never
  changes a live rate.
- **Strict mode:** the flight requirement is now "SerpApi **or** Duffel".

## 3. Protecting the free quota

- Answers are cached for 30 minutes (`SERPAPI_CACHE_SECONDS`), keyed on the
  route or city and the dates. Re-planning or a chat edit therefore costs no
  new searches. Duffel searches are now cached the same way, because a live
  Duffel account is charged for searches far above its bookings.
- Before searching, the app asks SerpApi's free Account API how many
  searches are left. With 5 or fewer (`SERPAPI_RESERVE`), it uses estimates.
- Bad answers are rejected even when they come back as "200 OK":
  - an error, or empty results;
  - dates that Google changed from the ones we asked for;
  - a flight to or from another airport;
  - a hotel more than 30 km from the destination.

## 4. Links to check and book on the official site

Every option now has a link:

| Option | Link goes to |
|---|---|
| Flights | Google Flights |
| Trains | IRCTC |
| Buses | redBus |
| Live-rate hotels | the hotel's Google listing |
| Other hotels | the hotel's website, or Google Maps |

The app still never sells tickets. Booking IRCTC tickets for other people
without a licence is an offence, so it only links out.

## 5. Docs

- `docs/free_travel_apis.md` is new.
- README, `.env.example` and `render.yaml` now include `SERPAPI_API_KEY`.
- Outdated notes in the code are corrected. For example, `stays.py` said
  "no free API gives real Indian hotel rates".

## Tests

- `tests/test_v35_live_prices.py` has 14 new tests. They use SerpApi answers
  shaped like the examples in SerpApi's documentation, and none of them
  touch the network.
- Backend: 453 tests pass.
- Frontend: 17 tests pass, and the build passes.

One limit: SerpApi could not be called from the machine I built this on. The
first real check is on your own setup once the key is added (see the steps
in the reply).
