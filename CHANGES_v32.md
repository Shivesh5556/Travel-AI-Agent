# v32 - nine improvements

| # | Improvement | Main files |
|---|---|---|
| 1 | Trips survive restarts (Postgres) | `config.py`, `database.py`, `requirements.txt`, `render.yaml` |
| 2 | No more 50-second wake-up | `.github/workflows/keep-awake.yml` |
| 3 | Share link + calendar file | `main.py`, `db_models.py`, `calendar_export.py`, `TripTools.jsx`, `App.jsx` |
| 4 | Change the plan by chatting | `agent/editor.py`, `main.py`, `TripTools.jsx` |
| 5 | Real entry tickets in the budget | `tools/tickets.py`, `tools/budget.py`, `agent/loop.py` |
| 6 | Real road travel times | `tools/routing.py`, `lib/itinerary.js` |
| 7 | Peak-season hotel prices | `tools/city_prices.py`, `tools/stays.py` |
| 8 | Better tips search, measured | `rag/retriever.py`, `rag/eval_retrieval.py` |
| 9 | Whole-agent scorecard | `eval_agent.py` |

Tests: backend 374 passed (57 new in `tests/test_v32_features.py`), frontend 17 passed, build OK.
The plan → edit → share → calendar flow was also run against a real PostgreSQL 16 server.

---

## Setup steps (do these once, on Render and GitHub)

### A. Free Postgres, so trips are not wiped (improvement 1)
Why: Render's free plan deletes its disk on every restart or sleep, and the
SQLite file goes with it.
1. Sign up at neon.tech (free), create a project, copy the **connection string**.
2. Render → ghumi-ghumi → **Environment** → add `DATABASE_URL` = that string, exactly as Neon shows it.
   The app converts it itself (driver name, `sslmode`), so do not edit it.
3. Save. Render redeploys; tables are created on start.
Without this step nothing breaks: the app keeps using SQLite.

### B. Keep the site awake (improvement 2)
Why: a free instance sleeps after ~15 minutes idle; the next visitor waits ~50 s.
1. GitHub repo → **Settings → Secrets and variables → Actions → Variables → New repository variable**.
2. Name `KEEP_AWAKE_URL`, value `https://ghumi-ghumi-j028.onrender.com/api/health`.
3. The "Keep awake" workflow now pings every 10 minutes. Without the variable it does nothing.
Render's free plan includes 750 instance-hours a month - enough for one always-on service.

### C. Share links show your real address (improvement 3, optional)
Render → Environment → `PUBLIC_BASE_URL` = `https://ghumi-ghumi-j028.onrender.com`.
Without it the link is built from the address the request came in on, which also works.

---

## What each improvement does

**1. Postgres.** `config.normalise_database_url()` accepts the URL as hosted providers
give it (`postgres://`, `postgresql://`, `?sslmode=require`, `channel_binding`) and
turns it into what SQLAlchemy + asyncpg need. `pool_pre_ping` stops a sleeping
database from turning into a 500 on the first request.

**2. Keep-awake.** A scheduled GitHub Action calls `/api/health` every 10 minutes.

**3. Share + calendar.** Trips are private and deleted after use (by design), so a
share link takes a **read-only snapshot** that lives 7 days (`SHARE_TTL_DAYS`). It
leaves out the traveller's notes, what was read from them and chat edits - those can
be personal. Anyone with the link can view it, no login. Expired snapshots are
deleted by the monitor. "Add to calendar" downloads an `.ics` file: one all-day event
per day plus a timed event per stop, in UTC so phones in any time zone show the right
hour.

**4. Chat edits.** `POST /api/trips/{id}/edit {"message": "..."}`. The LLM (or, without
it, regex rules) turns the sentence into operations from a **fixed menu**; every value
is checked and clipped. Plan-only changes (lighter day, swap days, remove a stop) happen
at once and are undone if the critic's hard checks fail (e.g. a swap that puts 6 hours
of sights on an arrival afternoon). Trip changes (budget, dates, people, style,
interests, notes) build a new, validated request and re-run the whole agent on the same
trip - the page shows it planning again. Edit history is kept on the plan.
Examples it understands: "make day 2 relaxed", "budget 40k", "add 5000 to budget",
"add one more day", "make it 5 days", "cheaper hotel", "we are 4 people now",
"swap day 1 and day 3", "remove Jal Mahal", "skip museums", "we are vegetarian".

**5. Entry tickets.** `tools/tickets.py` holds prices copied from official sources,
with the source and date (Agra: tajmahal.gov.in; Delhi: ASI's asimustsee.nic.in;
Jaipur: Rajasthan Gazette rates from 1 Jan 2026). OpenStreetMap's `fee=no` counts as
free. Every other place stays "price not confirmed" - the project's rule is never to
invent a rupee value. The budget's activities line becomes whichever is larger: the
daily allowance or the real tickets. Children under 15 go free where the source says so.

**6. Road times.** After the days are built, Geoapify's routing API (same free key as
the attractions search) gives the real drive time for each day's route. A day that no
longer fits its free hours moves its least important stop (never a must-see) to "if you
have time". The browser uses a measured time only while the stop order is unchanged.
Without a key, nothing changes.

**7. Seasons.** Estimated hotel prices follow typical patterns: beaches Nov-Feb and
Christmas-New Year, hill stations May-June, Rajasthan Oct-Mar (cheaper in summer),
Ladakh Jun-Sep, Diwali week everywhere (dates from Drik Panchang). Real quoted prices
are never changed. The budget panel says which season was applied.

**8. Tips search.** BM25 instead of TF-IDF, light stemming, query expansion ("Spiritual"
also finds aarti, ghats, langar). It also fixes a bug: "Jaipur, Rajasthan" (what the
city picker sends) found **no** Jaipur tips before. `python -m rag.eval_retrieval`:

| | recall@5 | MRR | city match |
|---|---|---|---|
| v31 TF-IDF | 0.70 | 0.94 | 0 / 32 |
| BM25 only | 0.76 | 0.96 | 32 / 32 |
| v32 BM25 + expansion | **0.87** | **0.97** | **32 / 32** |

Honest caveat: the same person wrote the expansion list and the test labels, so treat
the gain as an upper bound.

**9. Agent scorecard.** `python eval_agent.py` runs 50 fixed trips (generous to
impossible budgets) through the real agent. Offline result:

| crashed | planned | refused honestly | fits budget | contract errors | overlong days |
|---|---|---|---|---|---|
| 0 | 66% | 100% of refusals | 100% of plans | 0 | 0 of 125 |

`python eval_agent.py --live` runs the same with your real keys and the model.
