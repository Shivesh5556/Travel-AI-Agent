import { useMoney } from "../currency.jsx";
import { useI18n, useTranslated } from "../i18n.jsx";

/*
  The money panel.

  A stacked bar showing where the money goes, a "budget used" meter and the
  line-by-line ledger.
*/
const PALETTE = ["#f5b800", "#0f6b57", "#c2410c", "#2b6cb0", "#8a5cc2", "#d6336c", "#6b7280"];

export default function BudgetPanel({ budget, tickets, season }) {
  const { money, approx } = useMoney();
  const { t } = useI18n();
  const basisNote = budget?.daily_basis?.note;
  // v32: real entry tickets and the hotel season, both explained in words.
  const ticketNote = tickets?.note;
  const seasonNote = season && season.factor && season.factor !== 1
    ? `Hotel prices are estimated for your dates: ${season.label} (x${season.factor}). Typical seasonal pattern, not a live quote.`
    : "";
  const { tr } = useTranslated(
    [...(budget?.lines || []).map((l) => l.label), ...(basisNote ? [basisNote] : []),
     ...(ticketNote ? [ticketNote] : []), ...(seasonNote ? [seasonNote] : [])]);
  if (!budget) return null;

  const fits = budget.fits;
  const total = budget.total_inr || 0;
  const lines = (budget.lines || []).filter((l) => l.amount_inr > 0);
  const usedPct = budget.budget_inr ? Math.min(100, Math.round((total / budget.budget_inr) * 100)) : 0;

  return (
    <div className="card" id="money">
      <p className="eyebrow">{approx ? t("The money · approx. in your currency") : t("The money")}</p>

      <div className={`verdict ${fits ? "fits" : "over"}`}>
        <div>
          <span className="label">{fits ? t("Estimated to fit your budget") : t("Estimated over budget")}</span>
          <div className="big num">{money(total)}</div>
        </div>
        <div style={{ textAlign: "right" }}>
          <span className="label">{fits ? t("Left over") : t("Short by")}</span>
          <div className="big num">{money(fits ? budget.left_over_inr : budget.over_by_inr)}</div>
        </div>
      </div>

      <div className="meter" aria-label={`${usedPct}%`}>
        <div className="meter-fill" data-over={!fits} style={{ width: `${usedPct}%` }} />
      </div>
      <div className="meter-labels num">
        <span>{t("{pct}% of {total} used", { pct: usedPct, total: money(budget.budget_inr) })}</span>
        <span>{t("{x} / person", { x: money(budget.per_person_inr) })}</span>
      </div>

      {total > 0 && lines.length > 0 && (
        <>
          <div className="stack" role="img" aria-label={t("Where the money goes")}>
            {lines.map((l, i) => (
              <span
                key={l.label}
                style={{ width: `${(l.amount_inr / total) * 100}%`, background: PALETTE[i % PALETTE.length] }}
                title={`${l.label}: ${money(l.amount_inr)}`}
              />
            ))}
          </div>
          <ul className="stack-legend">
            {lines.map((l, i) => (
              <li key={l.label}>
                <i style={{ background: PALETTE[i % PALETTE.length] }} />
                {tr(l.label)}
                <span className="num">{Math.round((l.amount_inr / total) * 100)}%</span>
              </li>
            ))}
          </ul>
        </>
      )}

      <table className="ledger">
        <tbody>
          {budget.lines.map((line) => (
            <tr key={line.label}>
              <td>{tr(line.label)}</td>
              <td>{money(line.amount_inr)}</td>
            </tr>
          ))}
          <tr>
            <td>{t("Estimated whole-trip total")}</td>
            <td>{money(total)}</td>
          </tr>
        </tbody>
      </table>

      {tickets?.items?.length > 0 && (
        <details className="alts tickets">
          <summary>{t("Entry tickets: {x} for your group", { x: money(tickets.known_total_inr) })}</summary>
          <ul className="stops">
            {tickets.items.map((item) => (
              <li key={`${item.day}-${item.name}`}>
                <span className="order">{t("Day {n}", { n: item.day })}</span>
                <span>
                  {item.name}
                  {item.note ? <span className="hint nm"> · {item.note}</span> : null}
                </span>
                <span className="kind num">
                  {item.per_person_inr === 0
                    ? t("free")
                    : `${money(item.per_person_inr)} × ${item.people_paying} = ${money(item.total_inr)}`}
                </span>
              </li>
            ))}
          </ul>
          <p className="hint nm">
            {t("Indian adult rates from official or clearly sourced lists, checked {d}. Prices change: confirm at the gate or on the official site.", { d: tickets.checked })}
          </p>
        </details>
      )}
      {ticketNote && <p className="hint">{tr(ticketNote)}</p>}
      {seasonNote && <p className="hint">{tr(seasonNote)}</p>}
      {basisNote && (
        <p className="hint" data-confidence={budget.daily_basis.confidence}>
          {tr(basisNote)}
        </p>
      )}
      <p className="hint">{t("Prices and daily spending are estimates. Confirm current fares, fees and availability with providers before booking.")}</p>
      <p className="hint" style={{ marginTop: "12px" }}>
        {tr(`That is ${money(budget.per_person_inr)} per person for the whole trip, or about ${money(budget.per_day_inr)} a day for everyone together. ${budget.style === "mixed" ? "Daily spending level differs by city." : `Daily spending assumed at the ${budget.style} level.`}`)}
      </p>
    </div>
  );
}
