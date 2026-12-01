# Travel price APIs: what is free in late 2026, and what Ghumi Ghumi uses

This summarises the "Free Real-Time Travel APIs in 2026" report (December 2026).
It also records why each option was used or skipped. Check a provider's own
pricing page before you rely on a number here: free tiers change often.

## In use

| Need | Source | Free allowance | How the app uses it |
|---|---|---|---|
| Live flight fares | **SerpApi** (Google Flights) | 250 searches/month, renews monthly | Shown first when `SERPAPI_API_KEY` is set, with Google's "low / typical / high" note |
| Live hotel rates | **SerpApi** (Google Hotels) | Same 250 searches | Adds live rates to the hotels we found; adds up to 6 more priced hotels |
| Flight search API | **Duffel** | Free test mode | Test mode **makes up its prices** ("Duffel Airways"), so those fares are labelled *sample fare, not a real price* |
| Trains, buses | none (estimates) | — | Distance-based estimates, with links to IRCTC and redBus to check and book |

**How the 250 searches are protected:**
- Each answer is cached for 30 minutes (`SERPAPI_CACHE_SECONDS`), keyed on the route or city and the dates.
- Before searching, the app asks SerpApi's free Account API how many searches are left. Below `SERPAPI_RESERVE` (5), it goes back to estimates.
- One new trip costs about 2 searches: flights and hotels.

**Answers we do not trust, even with "200 OK":**
- an `error` field, a status other than `Success`, or empty results;
- dates that Google changed from the ones we asked for;
- a flight from or to a different airport than the one we asked for;
- a hotel more than 30 km from the destination (Google sometimes answers for another place).

## Closed or not available to students

| API | Status (Dec 2026) |
|---|---|
| Amadeus Self-Service | Closed 17 July 2026 (enterprise contracts only) |
| Hotellook (Travelpayouts) | Closed 20 Oct 2025 |
| Kiwi.com Tequila | Invite-only since May 2024 |
| Skyscanner, Booking.com, Expedia Rapid | Partners only, with large-traffic requirements |
| Google QPX Express | Closed 2018 |
| TripAdvisor Content API | Retired 31 Aug 2026 (the replacement has no room rates) |

## Considered and skipped

- **RailCore and the unofficial IRCTC APIs on RapidAPI.** Their free tiers are for personal or non-commercial testing only, and they are not official IRCTC services. They are not safe to put on a public website.
- **Official IRCTC.** Access starts at lakhs of rupees. Booking tickets for other people without an IRCTC licence is an offence under Section 143 of the Railways Act, so the app only links to irctc.co.in.
- **redBus SeatSeller, AbhiBus, eTravelSmart and ONDC.** These need a registered business, KYC checks and a deposit, or a full ONDC protocol integration.
- **Travelpayouts / Aviasales Data API.** Its prices are cached from other users' searches and are 2 to 7 days old.
- **Google Maps Routes (transit).** It needs a billing account and only covers city buses and metro, not intercity fares.
- **HasData, SearchApi.io and Ignav.** These are workable alternatives to SerpApi, but each has a smaller free allowance or a one-time allowance that does not renew.
