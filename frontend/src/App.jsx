import { useEffect, useRef, useState } from "react";
import { api, streamTrip } from "./api.js";
import { CurrencyProvider } from "./currency.jsx";
import { LanguageSwitcher, useI18n } from "./i18n.jsx";
import Checkout from "./components/Checkout.jsx";
import { Faq, HowItWorks, PopularTrips, WhyGhumi } from "./components/HomeSections.jsx";
import PlanningProgress from "./components/PlanningProgress.jsx";
import PlanView from "./components/PlanView.jsx";
import GroupView from "./components/GroupView.jsx";
import ReelImport from "./components/ReelImport.jsx";
import SetupNeeded from "./components/SetupNeeded.jsx";
import TripForm from "./components/TripForm.jsx";

const ACTIVE_TRIP_KEY = "gg-active-trip";

// v32: a read-only shared plan opens at /?share=TOKEN
function readShareToken() {
  try { return new URLSearchParams(window.location.search).get("share"); }
  catch { return null; }
}

// v33: a group trip opens at /?group=TOKEN
function readGroupToken() {
  try { return new URLSearchParams(window.location.search).get("group"); }
  catch { return null; }
}

function restoreTripId() {
  try { return sessionStorage.getItem(ACTIVE_TRIP_KEY) || null; }
  catch { return null; }
}

export default function App() {
  return (
    <CurrencyProvider>
      <AppInner />
    </CurrencyProvider>
  );
}

function AppInner() {
  const { t } = useI18n();
  const [config, setConfig] = useState(null);
  const [interests, setInterests] = useState([]);

  const [tripId, setTripId] = useState(restoreTripId);
  const [trip, setTrip] = useState(null);
  const [events, setEvents] = useState([]);
  const [running, setRunning] = useState(false);
  const [creating, setCreating] = useState(false);
  const creatingRef = useRef(false);
  const submissionRef = useRef(null);
  const [error, setError] = useState("");
  const [checkingOut, setCheckingOut] = useState(false);
  const [prefill, setPrefill] = useState(null);
  // Bumped when a chat edit re-plans the SAME trip id, so the live view restarts.
  const [runKey, setRunKey] = useState(0);
  const [sharedToken, setSharedToken] = useState(readShareToken);
  const [sharedTrip, setSharedTrip] = useState(null);
  const [groupToken, setGroupToken] = useState(readGroupToken);

  // Load the interest list and what the backend has switched on.
  useEffect(() => {
    api
      .meta()
      .then((data) => {
        setInterests(data.interests);
        setConfig(data.config);
      })
      .catch((e) => setError("Cannot reach the backend. Is uvicorn running? " + e.message));
  }, []);

  // A shared plan: fetch the read-only copy. Nothing is stored in this tab.
  useEffect(() => {
    if (!sharedToken) return;
    let cancelled = false;
    setSharedTrip(null);
    api.getShared(sharedToken)
      .then((data) => {
        if (!cancelled) setSharedTrip({ ...data, id: data.token, alerts: [], status: "done" });
      })
      .catch((e) => {
        if (!cancelled) setError(e.message);
      });
    return () => { cancelled = true; };
  }, [sharedToken]);

  function leaveShared() {
    try { window.history.replaceState(null, "", "/"); } catch { /* ignore */ }
    setSharedToken(null);
    setSharedTrip(null);
    setGroupToken(null);
    setError("");
  }

  // "Plan again with the group's picks": the whole form, filled in, with the
  // group's verdict as notes. The planner then treats it like any new trip.
  function planAgainFromGroup(group) {
    const req = group.request || {};
    leaveShared();
    setPrefill({
      kind: "full",
      source: req.source_city || group.source_city,
      destination: req.destination_city || group.destination_city,
      stops: req.stops || null,
      start_date: group.start_date,
      end_date: group.end_date,
      adults: req.adults ?? null,
      children: req.children ?? 0,
      travelers: group.travelers,
      budget: group.budget_inr,
      interests: group.interests || [],
      style: group.travel_style,
      notes: group.group_notes,
      nonce: Date.now(),
    });
    setTimeout(() => document.getElementById("planner")?.scrollIntoView({ behavior: "smooth" }), 50);
  }

  // Called by the chat box after a change was accepted.
  async function onEdited(result) {
    if (result?.mode === "replan") {
      setRunKey((k) => k + 1);       // same trip id, planning again: reopen the live view
      window.scrollTo({ top: 0, behavior: "smooth" });
    } else {
      setTrip(await api.getTrip(tripId));
    }
  }

  // Only the opaque current-trip id is stored in this tab. The server keeps
  // plans for up to six hours; refresh can resume without storing plan or PII.
  useEffect(() => {
    try {
      if (tripId) sessionStorage.setItem(ACTIVE_TRIP_KEY, tripId);
      else sessionStorage.removeItem(ACTIVE_TRIP_KEY);
    } catch { /* storage blocked: the open trip still works */ }
  }, [tripId]);

  /*
    Watch the agent work.

    When tripId changes we open the SSE stream. When the stream ends we fetch
    the finished trip. The returned function closes the stream if the
    component unmounts first - without it you leak a connection every time.
  */
  useEffect(() => {
    if (!tripId) return;

    let cancelled = false;
    let close = () => {};
    let pollTimer = null;

    setEvents([]);
    setRunning(true);
    setTrip(null);
    setCheckingOut(false);

    // Fetch until the trip is no longer "running" (used when the live stream
    // drops for good). Gives up after ~3 minutes.
    async function pollUntilDone(triesLeft = 60) {
      try {
        const fresh = await api.getTrip(tripId);
        if (cancelled) return;
        if (fresh.status === "running" && triesLeft > 0) {
          pollTimer = setTimeout(() => pollUntilDone(triesLeft - 1), 3000);
          return;
        }
        setTrip(fresh);
        setEvents((prev) => (fresh.trace && fresh.trace.length ? fresh.trace : prev));
        setRunning(false);
      } catch (e) {
        if (cancelled) return;
        setRunning(false);
        setError(e.message);
        setTripId(null); // a stale or wrong ?trip= link should not trap the user
      }
    }

    (async () => {
      // Look at the trip FIRST: if it has already finished it is shown
      // straight away instead of waiting on the live stream.
      let existing;
      try {
        existing = await api.getTrip(tripId);
      } catch (e) {
        if (cancelled) return;
        setRunning(false);
        setError(e.message);
        setTripId(null);
        return;
      }
      if (cancelled) return;
      if (existing.status !== "running") {
        setTrip(existing);
        setEvents(existing.trace || []);
        setRunning(false);
        return;
      }

      close = streamTrip(
        tripId,
        (event) =>
          setEvents((previous) => {
            // The stream can replay events after a reconnect (and React
            // StrictMode opens it twice in development). The server numbers
            // each event, so drop anything we already have.
            if (previous.some((e) => e.seq === event.seq)) return previous;
            return [...previous, event];
          }),
        () => pollUntilDone()
      );
    })();

    return () => {
      cancelled = true;
      close();
      if (pollTimer) clearTimeout(pollTimer);
    };
  }, [tripId, runKey]);

  async function startTrip(body) {
    if (creatingRef.current) return;
    creatingRef.current = true;
    setCreating(true);
    setError("");
    const fingerprint = JSON.stringify(body);
    if (submissionRef.current?.fingerprint !== fingerprint) {
      submissionRef.current = {
        fingerprint,
        key: globalThis.crypto?.randomUUID?.() || `trip-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      };
    }
    try {
      const created = await api.createTrip(body, submissionRef.current.key);
      setTripId(created.id);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      setError(e.message);
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  }

  async function recheck() {
    try {
      await api.runMonitor(tripId);
      setTrip(await api.getTrip(tripId));
    } catch (e) {
      setError(e.message);
    }
  }

  async function goHome() {
    if (creatingRef.current) return;
    if (sharedToken || groupToken) {
      leaveShared();
      return;
    }
    if (tripId) {
      try { await api.deleteTrip(tripId); }
      catch (e) { setError(e.message); return; }
    }
    submissionRef.current = null;
    setTripId(null);
    setTrip(null);
    setEvents([]);
    setCheckingOut(false);
  }

  function pickDestination(d) {
    setPrefill({ ...d, nonce: Date.now() });
    document.getElementById("planner")?.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  const viewing = sharedToken || groupToken;
  const notReady = !viewing && config && Array.isArray(config.missing_keys) && config.missing_keys.length > 0;
  const onHome = !notReady && !tripId && !viewing;

  return (
    <>
      <header className="masthead">
        <div className="masthead-in">
          <button className="wordmark" onClick={goHome} aria-label="Ghumi Ghumi home">
            <div className="milestone-logo" aria-hidden="true"><span className="km">GG</span></div>
            <div className="wordmark-text">
              <h1>Ghumi <span>Ghumi</span></h1>
              <span className="tagline">Bolo kahaan. Baaki hum dekh lenge.</span>
            </div>
          </button>

          <div className="masthead-right">
            <LanguageSwitcher />
          </div>
        </div>
      </header>

      {error && (
        <div className="wrap">
          <div className="error-box" role="alert">
            {error} <button className="link-btn" onClick={() => setError("")}>dismiss</button>
          </div>
        </div>
      )}

      {notReady && <div className="wrap narrow"><SetupNeeded missing={config.missing_keys} /></div>}

      {/* ---------------- home: hero + form ---------------- */}
      {onHome && (
        <>
          <section className="hero">
            <div className="hero-in">
              <div className="hero-copy">
                <p className="kicker">{t("An agent that argues with your budget")}</p>
                <h2>
                  {t("Tell us")} <em>{t("where")}</em>.<br />
                  {t("We'll make it fit")} <em>{t("what you've got")}</em>.
                </h2>
                <p className="lede">
                  {t("Name a place and a number. Ghumi Ghumi checks available fares, weather and places, then adjusts transport and stays to fit estimated costs to your budget. When the trip cannot fit, it explains why.")}
                </p>
                <ul className="usp">
                  <li><span className="usp-n">01</span><div><strong>{t("Budget is a rule, not a filter")}</strong><span>{t("Adjusts estimated costs to your limit and explains any shortfall.")}</span></div></li>
                  <li><span className="usp-n">02</span><div><strong>{t("Real places, real fares")}</strong><span>{t("Anything estimated says so on its face.")}</span></div></li>
                  <li><span className="usp-n">03</span><div><strong>{t("Worth your time, with proof")}</strong><span>{t("Every place is scored 0–100 on your interests, quality evidence, cost and route — and the reason is shown.")}</span></div></li>
                  <li><span className="usp-n">04</span><div><strong>{t("Keeps watching")}</strong><span>{t("If the forecast turns, it tells you which days to swap.")}</span></div></li>
                </ul>
              </div>
              <ReelImport onUse={(fill) => {
                setPrefill(fill);
                setTimeout(() => document.getElementById("planner")?.scrollIntoView({ behavior: "smooth" }), 50);
              }} />
              <TripForm interests={interests} onSubmit={startTrip} busy={creating || running} ready={Boolean(config)} prefill={prefill} />
            </div>
            <div className="hero-road" aria-hidden="true" />
          </section>

          <main className="wrap">
            <PopularTrips onPick={pickDestination} />
            <HowItWorks />
            <WhyGhumi />
            <Faq />
          </main>
        </>
      )}

      {/* ---------------- a group trip ---------------- */}
      {groupToken && !sharedToken && (
        <main className="wrap trip-wrap">
          <GroupView token={groupToken} onPlanAgain={planAgainFromGroup} />
        </main>
      )}

      {/* ---------------- a shared, read-only plan ---------------- */}
      {sharedToken && (
        <main className="wrap trip-wrap">
          <div className="notice info shared-banner">
            {t("A read-only copy of a trip someone shared with you.")}
            {sharedTrip?.expires_at && (
              <> {t("This link works until {d}.", {
                d: new Date(sharedTrip.expires_at).toLocaleDateString("en-IN", { day: "numeric", month: "short" }),
              })}</>
            )}
            <div className="fix">
              <button className="btn btn-small" onClick={leaveShared}>{t("Plan your own trip")}</button>
            </div>
          </div>
          {!sharedTrip && !error && <div className="narrow-card"><p className="hint">{t("Loading the shared plan…")}</p></div>}
          {sharedTrip && <PlanView trip={sharedTrip} readOnly sharedToken={sharedToken} />}
        </main>
      )}

      {/* ---------------- a trip: planning, plan, checkout ---------------- */}
      {!notReady && !viewing && tripId && (
        <main className="wrap trip-wrap">
          {running && (
            <div className="narrow-card">
              <PlanningProgress events={events} />
            </div>
          )}

          {trip && !checkingOut && (
            <PlanView
              trip={trip}
              paymentsOn={config?.payments}
              onRefreshAlerts={recheck}
              onCheckout={() => setCheckingOut(true)}
              onEdited={onEdited}
            />
          )}

          {trip && checkingOut && (
            <div className="narrow-card">
              <Checkout trip={trip} onDone={async () => setTrip(await api.getTrip(tripId))} />
              <button className="btn btn-ghost btn-small" onClick={() => setCheckingOut(false)}>{t("← Back to the plan")}</button>
            </div>
          )}

          <div className="trip-foot">
            <p className="hint">{t("Refresh keeps this trip in this tab for up to 6 hours. Download or copy it to keep it longer. Deleting it clears the server copy.")}</p>
            <button className="btn btn-ghost btn-small" onClick={goHome}>{t("Delete this trip and plan another")}</button>
          </div>
        </main>
      )}

      {/* ---------------- footer ---------------- */}
      <footer className="footer">
        <div className="footer-in">
          <span><strong>Ghumi Ghumi</strong> — ghoomo, budget mein</span>
        </div>
      </footer>
    </>
  );
}
