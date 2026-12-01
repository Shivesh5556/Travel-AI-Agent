import { useEffect, useState } from "react";
import ReelImport from "./ReelImport.jsx";
import CityAutocomplete from "./CityAutocomplete";
import { useMoney } from "../currency.jsx";
import { useI18n } from "../i18n.jsx";

// Dates are built from LOCAL calendar parts. v23 used toISOString(), which
// converts to UTC: in India (UTC+5:30) "midnight on the 23rd" is still the
// 22nd in UTC, so every computed date came out one day early - a 4-day
// popular-trip card filled in a 3-day trip.
function toISODate(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

// Ten days out by default, so the weather agent gets a real forecast rather
// than a seasonal estimate. Small thing, but it makes the first demo better.
function defaultDate(daysFromNow) {
  const d = new Date();
  d.setDate(d.getDate() + daysFromNow);
  return toISODate(d);
}

function addDays(iso, n) {
  const [y, m, d] = iso.split("-").map(Number);
  return toISODate(new Date(y, m - 1, d + n));
}

function daysBetween(a, b) {
  const [y1, m1, d1] = a.split("-").map(Number);
  const [y2, m2, d2] = b.split("-").map(Number);
  return Math.round((Date.UTC(y2, m2 - 1, d2) - Date.UTC(y1, m1 - 1, d1)) / 86400000);
}

const STYLES = [
  { id: "budget", icon: "🎒", title: "Squeeze it", blurb: "Cheapest way there, hostels, street food." },
  { id: "balanced", icon: "⚖️", title: "Balanced", blurb: "Fly if it fits, decent room, eat well." },
  { id: "comfort", icon: "✨", title: "Treat myself", blurb: "Non-stop flight and a proper hotel." },
];

const BUDGET_PRESETS = [10000, 25000, 50000, 100000];

function Stepper({ id, label, sub, value, min, max, onChange }) {
  const { t } = useI18n();
  return (
    <div className="stepper-row">
      <div>
        <label htmlFor={id}>{t(label)}</label>
        <span className="hint">{t(sub)}</span>
      </div>
      <div className="stepper">
        <button type="button" onClick={() => onChange(Math.max(min, value - 1))} disabled={value <= min} aria-label={`Fewer ${label}`}>
          −
        </button>
        <output id={id} className="num">{value}</output>
        <button type="button" onClick={() => onChange(Math.min(max, value + 1))} disabled={value >= max} aria-label={`More ${label}`}>
          +
        </button>
      </div>
    </div>
  );
}

export default function TripForm({ interests, onSubmit, busy, ready = true, prefill, onReel }) {
  const { t } = useI18n();
  const { money } = useMoney();
  const [form, setForm] = useState({
    source_city: "Delhi",
    destination_city: "Jaipur",
    source_location: null,
    destination_location: null,
    start_date: defaultDate(10),
    end_date: defaultDate(13),
    budget_inr: 25000,
    notes: "",
  });
  const [adults, setAdults] = useState(2);
  const [children, setChildren] = useState(0);
  const [picked, setPicked] = useState(["Culture & Heritage", "Food"]);
  const [style, setStyle] = useState("balanced");
  const [error, setError] = useState("");
  // v33: one destination, or a chain of 2-4 cities on one budget.
  const [multi, setMulti] = useState(false);
  const [stops, setStops] = useState([
    { city: "Agra", location: null, nights: 1 },
    { city: "Jaipur", location: null, nights: 2 },
  ]);
  const [returnHome, setReturnHome] = useState(true);
  // v34: the same card can show the Instagram Reel reader instead of the form.
  const [entry, setEntry] = useState("form");

  // A destination card on the home page pre-fills the planner.
  useEffect(() => {
    if (!prefill) return;
    setEntry("form");           // whatever filled it in, show the filled-in form
    if (prefill.kind === "full") {
      // v33: everything at once - from a group's verdict or an Instagram Reel.
      const today0 = defaultDate(0);
      const start = prefill.start_date && prefill.start_date >= today0 ? prefill.start_date : defaultDate(10);
      const length = prefill.start_date && prefill.end_date
        ? Math.max(0, daysBetween(prefill.start_date, prefill.end_date)) : (prefill.days ? prefill.days - 1 : 3);
      setForm((f) => ({
        ...f,
        source_city: prefill.source || f.source_city,
        source_location: prefill.source ? null : f.source_location,
        destination_city: prefill.destination ? prefill.destination.split(" → ")[0] : f.destination_city,
        destination_location: prefill.destination ? null : f.destination_location,
        start_date: start,
        end_date: addDays(start, length),
        budget_inr: prefill.budget || f.budget_inr,
        notes: (prefill.notes || "").slice(0, 500),
      }));
      if (prefill.stops?.length >= 2) {
        setMulti(true);
        setStops(prefill.stops.map((st) => ({ city: st.city, location: null, nights: st.nights || 1 })));
      } else {
        setMulti(false);
      }
      if (prefill.adults) {
        setAdults(prefill.adults);
        setChildren(prefill.children || 0);
      } else if (prefill.travelers) {
        setAdults(Math.max(1, prefill.travelers - (prefill.children || 0)));
        setChildren(prefill.children || 0);
      }
      if (prefill.interests?.length) setPicked(prefill.interests.filter((i) => interests.includes(i)));
      if (prefill.style) setStyle(prefill.style);
      return;
    }
    const start = form.start_date;
    setForm((f) => ({
      ...f,
      destination_city: prefill.name,
      destination_location: null,
      end_date: addDays(start, Math.max(0, prefill.days - 1)),
      budget_inr: prefill.perPerson * (adults + children),
    }));
    setPicked(prefill.interests.filter((i) => interests.includes(i)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefill]);

  const travelers = adults + children;
  const today = defaultDate(0);
  const multiNights = stops.reduce((sum, s) => sum + (Number(s.nights) || 0), 0);
  const days = multi ? multiNights + 1 : Math.max(1, daysBetween(form.start_date, form.end_date) + 1);
  const nights = Math.max(0, days - 1);
  const budget = Number(form.budget_inr) || 0;

  function set(key, value) {
    setForm((f) => ({ ...f, [key]: value }));
  }

  function toggleInterest(interest) {
    setPicked((p) => (p.includes(interest) ? p.filter((i) => i !== interest) : [...p, interest]));
  }

  function swap() {
    setForm((f) => ({ ...f, source_city: f.destination_city, destination_city: f.source_city,
      source_location: f.destination_location, destination_location: f.source_location }));
  }

  function setStop(index, change) {
    setStops((list) => list.map((s, i) => (i === index ? { ...s, ...change } : s)));
  }

  function submitMulti(notes) {
    if (!form.source_city.trim()) return setError("Tell us where you are leaving from.");
    if (stops.some((s) => !s.city.trim())) return setError("Every city needs a name.");
    const names = [form.source_city, ...stops.map((s) => s.city)].map((c) => c.split(",")[0].trim().toLowerCase());
    if (names.some((n, i) => i > 0 && n === names[i - 1]))
      return setError("Two cities in a row are the same - remove one or add nights instead.");
    if (multiNights > 21) return setError("Trips longer than 21 nights are not supported yet.");
    onSubmit({
      source_city: form.source_city,
      ...(form.source_location ? { source_location: form.source_location } : {}),
      stops: stops.map((s) => ({ city: s.city, nights: Number(s.nights) || 1,
        ...(s.location ? { location: s.location } : {}) })),
      start_date: form.start_date,
      return_home: returnHome,
      travelers, adults, children,
      budget_inr: budget,
      interests: picked,
      travel_style: style,
      notes,
    });
  }

  function submit(event) {
    event.preventDefault();
    if (busy || !ready) return;
    setError("");
    if (multi) {
      if (!form.start_date) return setError("A start date is needed.");
      if (form.start_date < today) return setError("The trip cannot start in the past.");
      if (travelers > 20) return setError("At most 20 travellers are supported.");
      if (budget < 1000) return setError("Budget needs to be at least ₹1,000.");
      const groupNote = children > 0
        ? `Group: ${adults} adult${adults > 1 ? "s" : ""} and ${children} child${children > 1 ? "ren" : ""} (age 2-17).`
        : "";
      return submitMulti([groupNote, form.notes.trim()].filter(Boolean).join(" ").slice(0, 500));
    }
    if (!form.start_date || !form.end_date) return setError("Both dates are needed.");
    if (travelers > 20) return setError("At most 20 travellers are supported.");
    if (!form.source_city.trim() || !form.destination_city.trim()) return setError("Both cities are needed.");
    const sameName = form.source_city.trim().toLowerCase() === form.destination_city.trim().toLowerCase();
    const selectedBoth = form.source_location && form.destination_location;
    const samePoint = selectedBoth && Math.abs(form.source_location.lat - form.destination_location.lat) < 0.001
      && Math.abs(form.source_location.lon - form.destination_location.lon) < 0.001;
    if (samePoint || (sameName && !selectedBoth))
      return setError("Leaving from and going to are the same city.");
    if (form.start_date < today) return setError("The trip cannot start in the past.");
    if (form.end_date < form.start_date) return setError("The return date is before the start date.");
    if (days > 22) return setError("Trips longer than 21 days are not supported yet.");
    if (budget < 1000) return setError("Budget needs to be at least ₹1,000.");

    // The backend now takes the adult/child split (rooms and hostel beds are
    // priced from it). The short group note stays so the LLM knows too.
    const groupNote =
      children > 0
        ? `Group: ${adults} adult${adults > 1 ? "s" : ""} and ${children} child${children > 1 ? "ren" : ""} (age 2-17).`
        : "";
    const notes = [groupNote, form.notes.trim()].filter(Boolean).join(" ").slice(0, 500);

    onSubmit({
      source_city: form.source_city,
      destination_city: form.destination_city,
      ...(form.source_location ? { source_location: form.source_location } : {}),
      ...(form.destination_location ? { destination_location: form.destination_location } : {}),
      start_date: form.start_date,
      end_date: form.end_date,
      travelers,
      adults,
      children,
      budget_inr: budget,
      interests: picked,
      travel_style: style,
      notes,
    });
  }

  return (
    entry === "reel" ? (
    <div className="card form-card" id="planner">
      <div className="form-head">
        <div>
          <p className="eyebrow">{t("Plan from an Instagram Reel")}</p>
          <h3 className="card-title">{t("Saw a trip on Instagram?")}</h3>
        </div>
      </div>
      <ReelImport embedded onUse={(fill) => onReel?.(fill)} />
      <div className="entry-switch">
        <button type="button" className="btn btn-ghost btn-small" onClick={() => setEntry("form")}>
          {t("← Back to the form")}
        </button>
      </div>
    </div>
    ) : (
    <form className="card form-card" id="planner" onSubmit={submit}>
      <div className="form-head">
        <div>
          <p className="eyebrow">{t("Plan my trip")}</p>
          <h3 className="card-title">So, kahaan chalein?</h3>
        </div>
        <span className="pill">{t(`{days} day${days > 1 ? "s" : ""} · {nights} night${nights !== 1 ? "s" : ""}`, { days, nights })}</span>
      </div>

      {error && <div className="error-box" role="alert">{error}</div>}

      <div className="mode-switch" role="group" aria-label={t("Trip type")}>
        <button type="button" className="chip" aria-pressed={!multi} onClick={() => setMulti(false)}>{t("One city")}</button>
        <button type="button" className="chip" aria-pressed={multi} onClick={() => setMulti(true)}>{t("Several cities")}</button>
      </div>

      {multi ? (
        <div className="multi-route">
          <CityAutocomplete id="from-multi" label={t("Leaving from")} value={form.source_city} location={form.source_location} onChange={(text, location) => setForm((f) => ({ ...f, source_city: text, source_location: location }))} placeholder="Delhi" />
          <ol className="multi-stops">
            {stops.map((stop, i) => (
              <li key={i} className="multi-stop">
                <span className="order" aria-hidden="true">{i + 1}</span>
                <CityAutocomplete id={`stop-${i}`} label={t("City {n}", { n: i + 1 })} value={stop.city} location={stop.location}
                  onChange={(text, location) => setStop(i, { city: text, location })} placeholder="Agra" />
                <div className="field nights">
                  <label htmlFor={`nights-${i}`}>{t("Nights")}</label>
                  <input id={`nights-${i}`} type="number" min="1" max="14" value={stop.nights}
                    onChange={(e) => setStop(i, { nights: Math.max(1, Math.min(14, Number(e.target.value) || 1)) })} />
                </div>
                {stops.length > 2 && (
                  <button type="button" className="btn btn-ghost btn-small" aria-label={t("Remove city {n}", { n: i + 1 })}
                    onClick={() => setStops((list) => list.filter((_, j) => j !== i))}>✕</button>
                )}
              </li>
            ))}
          </ol>
          <div className="multi-actions">
            {stops.length < 4 && (
              <button type="button" className="btn btn-ghost btn-small"
                onClick={() => setStops((list) => [...list, { city: "", location: null, nights: 2 }])}>
                {t("+ Add a city")}
              </button>
            )}
            <label className="check">
              <input type="checkbox" checked={returnHome} onChange={(e) => setReturnHome(e.target.checked)} />
              {t("Come back home at the end")}
            </label>
          </div>
          <div className="field">
            <label htmlFor="start-multi">{t("Start date")}</label>
            <input id="start-multi" type="date" min={today} value={form.start_date}
              onChange={(e) => set("start_date", e.target.value)} />
            <span className="hint">
              {t("Back on {d}. One budget covers every city; costlier cities get a bigger share.",
                { d: addDays(form.start_date, multiNights) })}
            </span>
          </div>
        </div>
      ) : (
      <>
      <div className="route-row">
        <CityAutocomplete id="from" label={t("Leaving from")} value={form.source_city} location={form.source_location} onChange={(text, location) => setForm((f) => ({ ...f, source_city: text, source_location: location }))} placeholder="Dehradun" />
        <button type="button" className="swap-btn" onClick={swap} aria-label={t("Swap cities")} title={t("Swap cities")}>⇄</button>
        <CityAutocomplete id="to" label={t("Going to")} value={form.destination_city} location={form.destination_location} onChange={(text, location) => setForm((f) => ({ ...f, destination_city: text, destination_location: location }))} placeholder="Jaipur" />
      </div>

      <div className="field-row">
        <div className="field">
          <label htmlFor="start">{t("Start date")}</label>
          <input id="start" type="date" min={today} value={form.start_date} onChange={(e) => {
            const v = e.target.value;
            setForm((f) => ({ ...f, start_date: v, end_date: f.end_date < v ? v : f.end_date }));
          }} />
        </div>
        <div className="field">
          <label htmlFor="end">{t("Return date")}</label>
          <input id="end" type="date" min={form.start_date} value={form.end_date} onChange={(e) => set("end_date", e.target.value)} />
        </div>
      </div>
      </>
      )}

      <div className="field travellers">
        <label>{t("Travellers")}</label>
        <div className="traveller-box">
          <Stepper id="adults" label="Adults" sub="Age 18+" value={adults} min={1} max={15} onChange={setAdults} />
          <Stepper id="children" label="Children" sub="Age 2–17" value={children} min={0} max={10} onChange={setChildren} />
        </div>
      </div>

      <div className="field">
        <label htmlFor="budget">{t("Total budget")}</label>
        <div className="budget-input">
          <span className="num">₹</span>
          <input id="budget" type="number" min="1000" step="1" value={form.budget_inr} onChange={(e) => set("budget_inr", e.target.value)} />
        </div>
        <input
          type="range" min="3000" max="200000" step="1000"
          value={Math.min(Math.max(budget, 3000), 200000)}
          onChange={(e) => set("budget_inr", e.target.value)}
          className="range" aria-label="Budget slider"
        />
        <div className="chips small">
          {BUDGET_PRESETS.map((p) => (
            <button key={p} type="button" className="chip" aria-pressed={budget === p} onClick={() => set("budget_inr", p)}>
              ₹{p.toLocaleString("en-IN")}
            </button>
          ))}
        </div>
        <div className="budget-math">
          <span><strong className="num">{money(budget / travelers)}</strong> {t("per person")}</span>
          <span><strong className="num">{money(budget / travelers / days)}</strong> {t("per person per day")}</span>
        </div>
        <div className="hint">
          {t("For everyone together. The planner fits estimated costs to your limit; confirm current prices before booking.")}
        </div>
      </div>

      <div className="field">
        <label>{t("What do you actually want to do")}</label>
        <div className="chips">
          {interests.map((interest) => (
            <button key={interest} type="button" className="chip" aria-pressed={picked.includes(interest)} onClick={() => toggleInterest(interest)}>
              {t(interest)}
            </button>
          ))}
        </div>
      </div>

      <div className="field">
        <label>{t("How do you want to travel?")}</label>
        <div className="styles">
          {STYLES.map((option) => (
            <button key={option.id} type="button" className="style-card" aria-pressed={style === option.id} onClick={() => setStyle(option.id)}>
              <span className="style-icon" aria-hidden="true">{option.icon}</span>
              <strong>{t(option.title)}</strong>
              <span>{t(option.blurb)}</span>
            </button>
          ))}
        </div>
        <div className="hint">{t("Your budget guides every choice. Travel style decides which estimated costs the planner trims first.")}</div>
      </div>

      <div className="field">
        <label htmlFor="notes">{t("Anything the planner should know")}</label>
        <textarea id="notes" rows="2" value={form.notes} onChange={(e) => set("notes", e.target.value)} placeholder="No early flights, we are vegetarian, one of us cannot walk far, must visit Nahargarh Fort" />
        <span className="hint">{t("The planner reads this: diet, pace, things to skip and places you must see are all applied.")}</span>
      </div>

      <button type="submit" className="btn btn-primary btn-wide" disabled={busy || !ready}>
        {!ready ? t("Connecting…") : busy ? t("Planning…") : t("Make it fit →")}
      </button>
      <p className="hint center">{t("Free to plan · real places and weather · estimates are always labelled")}</p>

      <div className="entry-switch">
        <span>{t("Have an Instagram Reel?")}</span>
        <button type="button" className="btn btn-ghost btn-small" onClick={() => setEntry("reel")}>
          {t("📸 Plan from the Reel instead")}
        </button>
      </div>
    </form>
    )
  );
}
