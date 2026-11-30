import { useMemo, useState } from "react";
import { useI18n } from "../i18n.jsx";
import { useMoney } from "../currency.jsx";
import BudgetPanel from "./BudgetPanel.jsx";
import PlanView from "./PlanView.jsx";
import { ShareActions } from "./TripTools.jsx";

/*
  v33: a multi-city trip (Delhi -> Agra -> Jaipur -> Delhi).

  The top shows the whole journey and ONE budget. Below, a tab per city
  shows that city exactly like a single-city plan (transport in, stay,
  weather, day by day, tips) - it is the same component, embedded, because
  each city was planned by the same agent.
*/

function Ride({ ride, travelers }) {
  const { money } = useMoney();
  const { t } = useI18n();
  if (!ride) return null;
  return (
    <span className="ride">
      {ride.mode === "flight" ? "✈️" : ride.mode === "bus" ? "🚌" : "🚆"} {ride.carrier}
      {ride.duration ? ` · ${ride.duration}` : ""} · {money(ride.return_total_inr ?? ride.total_inr)}
      {" "}<span className="hint nm">{t("for {n}", { n: travelers })}</span>
    </span>
  );
}

export default function MultiCityView({ trip, readOnly = false, sharedToken = null }) {
  const { t } = useI18n();
  const { money } = useMoney();
  const plan = trip.plan || {};
  const legs = plan.legs || [];
  const [active, setActive] = useState(0);
  const leg = legs[active];

  // Each city as its own "trip", so the embedded plan view can show it.
  const legTrip = useMemo(() => leg && {
    id: `${trip.id}-${leg.index}`,
    source_city: leg.from,
    destination_city: leg.city,
    start_date: leg.start_date,
    end_date: leg.end_date,
    travelers: trip.travelers,
    plan: leg.plan,
    alerts: [],
    status: "done",
  }, [leg, trip.id, trip.travelers]);

  return (
    <div className="plan-layout">
      <div className="plan-main">
        <div className="plan-title">
          <p className="eyebrow">
            {trip.start_date} → {trip.end_date} · {trip.travelers}{" "}
            {trip.travelers > 1 ? t("travellers") : t("traveller")} · {t("{n} cities", { n: legs.length })}
          </p>
          <h2>{plan.route}</h2>
        </div>

        <div className="card journey" id="overview">
          <p className="eyebrow">{t("The whole journey")}</p>
          <ol className="journey-list">
            {legs.map((l, i) => (
              <li key={l.index}>
                <div className="journey-ride">
                  <Ride ride={l.plan?.transport} travelers={trip.travelers} />
                </div>
                <button type="button" className={`journey-city${i === active ? " active" : ""}`}
                  onClick={() => setActive(i)} aria-pressed={i === active}>
                  <strong>{l.city}</strong>
                  <span>{t("{n} night(s)", { n: l.nights })} · {l.start_date.slice(5)} → {l.end_date.slice(5)}</span>
                  <span className="num">{money(l.plan?.budget?.total_inr || 0)}</span>
                </button>
              </li>
            ))}
            {plan.return_home && (
              <li>
                <div className="journey-ride"><Ride ride={plan.return_home} travelers={trip.travelers} /></div>
                <div className="journey-city home">
                  <strong>{trip.source_city.split(",")[0]}</strong>
                  <span>{t("home")}</span>
                </div>
              </li>
            )}
          </ol>
          <p className="hint nm">
            {t("Each city was planned by the agent with its share of the budget; whatever one city did not spend moved on to the next. The day you change cities, you leave in the morning.")}
          </p>
        </div>

        <BudgetPanel budget={plan.budget} tickets={null} season={null} />

        {plan.issues?.length > 0 && (
          <div className="card">
            <p className="eyebrow">{t("Worth knowing")}</p>
            <ul className="issues">
              {plan.issues.slice(0, 6).map((issue, i) => (
                <li key={i}><strong>{issue.city}:</strong> {issue.issue}</li>
              ))}
            </ul>
          </div>
        )}

        <div className="day-tabs city-tabs" role="tablist" aria-label={t("Cities")}>
          {legs.map((l, i) => (
            <button key={l.index} role="tab" aria-selected={i === active} className="day-tab"
              onClick={() => setActive(i)}>
              {i + 1}. {l.city}
            </button>
          ))}
        </div>
        {legTrip && <PlanView key={legTrip.id} trip={legTrip} readOnly embedded />}
      </div>

      <aside className="plan-rail">
        <div className={`rail-card verdict-mini ${plan.fits ? "fits" : "over"}`}>
          <span className="label">{plan.fits ? t("Estimated to fit your budget") : t("Estimated over budget")}</span>
          <div className="big num">{money(plan.budget?.total_inr || 0)}</div>
          <div className="sub num">
            {plan.fits
              ? t("{x} left over", { x: money(plan.budget?.left_over_inr || 0) })
              : t("{x} short", { x: money(plan.budget?.over_by_inr || 0) })}
            {" · "}{t("{x} / person", { x: money(plan.budget?.per_person_inr || 0) })}
          </div>
        </div>
        <div className="rail-card">
          <p className="eyebrow">{t("By city")}</p>
          <ul className="stops by-city">
            {(plan.budget?.by_city || []).map((c) => (
              <li key={c.city}>
                <span>{c.city}</span>
                <span className="kind num">{money(c.total_inr)}</span>
              </li>
            ))}
          </ul>
        </div>
        <div className="rail-card actions">
          <ShareActions trip={trip} sharedToken={sharedToken} readOnly={readOnly} />
          <button className="btn btn-ghost btn-small" onClick={() => window.print()}>{t("🖨 Print / save PDF")}</button>
          {!readOnly && (
            <p className="hint nm">{t("To change cities or nights, plan again from the form.")}</p>
          )}
        </div>
      </aside>
    </div>
  );
}
