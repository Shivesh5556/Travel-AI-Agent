import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useI18n } from "../i18n.jsx";
import { useMoney } from "../currency.jsx";
import PlanView from "./PlanView.jsx";

/*
  v33: a group trip. Everyone with the link can:
    - join with just a name (no account),
    - vote 👍 / 👎 on every stop,
    - log what they actually spent, who paid and who shares it,
    - see who owes whom (fewest payments) and spending against the plan,
    - plan the trip again with the group's picks.

  Your member key lives in this browser (localStorage) so the page remembers
  you; it is the only thing that lets you vote as you.
*/

const keyName = (token) => `gg-group-${token}`;
function loadMember(token) {
  try { return JSON.parse(localStorage.getItem(keyName(token)) || "null"); } catch { return null; }
}
function saveMember(token, member) {
  try { localStorage.setItem(keyName(token), JSON.stringify(member)); } catch { /* private mode */ }
}

function JoinBox({ token, onJoined }) {
  const { t } = useI18n();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function join(e) {
    e.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    setError("");
    try {
      const member = await api.joinGroup(token, name.trim());
      saveMember(token, member);
      onJoined(member);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <form className="card join-box" onSubmit={join}>
      <p className="eyebrow">{t("Join this group trip")}</p>
      <p className="hint nm">{t("Just your name - no account. Then you can vote on places and add what you spend.")}</p>
      <div className="edit-row">
        <input type="text" maxLength={40} value={name} placeholder={t("Your name")} aria-label={t("Your name")}
          onChange={(e) => setName(e.target.value)} disabled={busy} />
        <button className="btn btn-small" disabled={busy || !name.trim()}>{busy ? t("Joining…") : t("Join")}</button>
      </div>
      {error && <div className="error-box" role="alert">{error}</div>}
    </form>
  );
}

function Votes({ group, member, onChange }) {
  const { t } = useI18n();
  const [busyKey, setBusyKey] = useState("");
  async function vote(stop, value) {
    if (!member) return;
    setBusyKey(stop.key);
    try {
      await api.voteGroup(group.token, member.member_key, stop.key, stop.votes.mine === value ? 0 : value);
      await onChange();
    } finally {
      setBusyKey("");
    }
  }
  return (
    <div className="card" id="votes">
      <p className="eyebrow">{t("Vote on the places")}</p>
      <ul className="vote-list">
        {group.stops.map((stop) => (
          <li key={stop.key}>
            <span className="order">{t("Day {n}", { n: stop.day })}</span>
            <span className="vote-name">
              {stop.name}
              {stop.city ? <span className="hint nm"> · {stop.city}</span> : null}
            </span>
            <span className="vote-buttons">
              <button type="button" className="chip" aria-pressed={stop.votes.mine === 1}
                disabled={!member || busyKey === stop.key} onClick={() => vote(stop, 1)}
                aria-label={t("Like {x}", { x: stop.name })}>👍 {stop.votes.up}</button>
              <button type="button" className="chip" aria-pressed={stop.votes.mine === -1}
                disabled={!member || busyKey === stop.key} onClick={() => vote(stop, -1)}
                aria-label={t("Dislike {x}", { x: stop.name })}>👎 {stop.votes.down}</button>
            </span>
          </li>
        ))}
      </ul>
      {!member && <p className="hint nm">{t("Join the group to vote.")}</p>}
    </div>
  );
}

function Expenses({ group, member, onChange }) {
  const { t } = useI18n();
  const { money } = useMoney();
  const everyone = group.members.map((m) => m.id);
  const [form, setForm] = useState({ amount: "", note: "", category: "Food", payer: member?.member_id || "", split: everyone });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    // New members are included in the split by default.
    setForm((f) => ({ ...f, payer: f.payer || member?.member_id || "",
      split: Array.from(new Set([...f.split, ...everyone.filter((id) => !f.split.includes(id))])) }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [group.members.length, member?.member_id]);

  async function add(e) {
    e.preventDefault();
    setError("");
    const amount = Math.round(Number(form.amount));
    if (!amount || amount < 1) return setError(t("Enter an amount in rupees."));
    if (!form.split.length) return setError(t("Pick at least one person to share it."));
    setBusy(true);
    try {
      await api.addExpense(group.token, member.member_key, {
        amount_inr: amount, note: form.note, category: form.category,
        payer_id: form.payer || member.member_id, split_ids: form.split,
      });
      setForm((f) => ({ ...f, amount: "", note: "" }));
      await onChange();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function remove(id) {
    try {
      await api.deleteExpense(group.token, member.member_key, id);
      await onChange();
    } catch (err) {
      setError(err.message);
    }
  }

  return (
    <div className="card" id="expenses">
      <p className="eyebrow">{t("Money on the trip")}</p>
      <div className="spend-head">
        <strong className="num">{money(group.total_spent_inr)}</strong>
        <span>{t("spent so far, of {x} planned", { x: money(group.planned_total_inr) })}</span>
      </div>

      {group.spent_vs_plan.length > 0 && (
        <ul className="stops spend-lines">
          {group.spent_vs_plan.map((row) => (
            <li key={row.category} className={row.over ? "over" : ""}>
              <span>{t(row.category)}</span>
              <span className="kind num">
                {money(row.spent_inr)}{row.planned_inr ? ` / ${money(row.planned_inr)}` : ""}
                {row.over ? ` · ${t("over plan")}` : ""}
              </span>
            </li>
          ))}
        </ul>
      )}

      {member && (
        <form className="expense-form" onSubmit={add}>
          <div className="field-row">
            <div className="field">
              <label htmlFor="exp-amount">{t("Amount (₹)")}</label>
              <input id="exp-amount" type="number" min="1" max="1000000" value={form.amount}
                onChange={(e) => setForm({ ...form, amount: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="exp-cat">{t("For")}</label>
              <select id="exp-cat" value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })}>
                {group.categories.map((c) => <option key={c} value={c}>{t(c)}</option>)}
              </select>
            </div>
          </div>
          <div className="field-row">
            <div className="field">
              <label htmlFor="exp-note">{t("What")}</label>
              <input id="exp-note" type="text" maxLength={120} value={form.note} placeholder={t("Dinner at the dhaba")}
                onChange={(e) => setForm({ ...form, note: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="exp-payer">{t("Paid by")}</label>
              <select id="exp-payer" value={form.payer || member.member_id} onChange={(e) => setForm({ ...form, payer: e.target.value })}>
                {group.members.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
              </select>
            </div>
          </div>
          <fieldset className="split">
            <legend>{t("Shared by")}</legend>
            {group.members.map((m) => (
              <label key={m.id} className="check">
                <input type="checkbox" checked={form.split.includes(m.id)}
                  onChange={(e) => setForm({ ...form, split: e.target.checked
                    ? [...form.split, m.id] : form.split.filter((id) => id !== m.id) })} />
                {m.name}
              </label>
            ))}
          </fieldset>
          {error && <div className="error-box" role="alert">{error}</div>}
          <button className="btn btn-small" disabled={busy}>{busy ? t("Adding…") : t("Add expense")}</button>
        </form>
      )}

      {group.settle_up.length > 0 && (
        <>
          <p className="eyebrow settle-title">{t("To settle up")}</p>
          <ul className="settle">
            {group.settle_up.map((p, i) => (
              <li key={i}><strong>{p.from_name}</strong> {t("pays")} <strong>{p.to_name}</strong> <span className="num">{money(p.amount_inr)}</span></li>
            ))}
          </ul>
        </>
      )}

      {group.expenses.length > 0 && (
        <details className="alts">
          <summary>{t("All expenses ({n})", { n: group.expenses.length })}</summary>
          <ul className="stops">
            {[...group.expenses].reverse().map((e) => (
              <li key={e.id}>
                <span>{e.note || t(e.category)} <span className="hint nm">· {e.payer} · {t("shared by {n}", { n: e.split_ids.length })}</span></span>
                <span className="kind num">
                  {money(e.amount_inr)}
                  {e.mine && member && (
                    <button type="button" className="link-btn" onClick={() => remove(e.id)} aria-label={t("Remove")}>✕</button>
                  )}
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
      <p className="hint nm">{t("Split in whole rupees: ₹100 among 3 is 34 + 33 + 33. The settle-up list uses the fewest payments.")}</p>
    </div>
  );
}

export default function GroupView({ token, onPlanAgain }) {
  const { t } = useI18n();
  const [member, setMember] = useState(() => loadMember(token));
  const [group, setGroup] = useState(null);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    try {
      const data = await api.getGroup(token, member?.member_key);
      // A key from an expired or different group: forget it.
      if (member && data.me !== member.member_id) {
        try { localStorage.removeItem(keyName(token)); } catch { /* ignore */ }
        setMember(null);
      }
      setGroup(data);
      setError("");
    } catch (e) {
      setError(e.message);
    }
  }, [token, member]);

  useEffect(() => { refresh(); }, [refresh]);
  // Friends edit at the same time: pick up their votes and expenses.
  useEffect(() => {
    const timer = setInterval(() => { if (document.visibilityState === "visible") refresh(); }, 20000);
    return () => clearInterval(timer);
  }, [refresh]);

  const tripForPlan = useMemo(() => group && {
    id: group.token, source_city: group.source_city, destination_city: group.destination_city,
    start_date: group.start_date, end_date: group.end_date, travelers: group.travelers,
    plan: group.plan, alerts: [], status: "done",
  }, [group]);

  if (error && !group) return <div className="narrow-card"><div className="error-box">{error}</div></div>;
  if (!group) return <div className="narrow-card"><p className="hint">{t("Loading the group trip…")}</p></div>;

  const meName = group.members.find((m) => m.id === group.me)?.name;
  return (
    <div className="group-page">
      <div className="notice info shared-banner">
        <strong>{t("Group trip")}: </strong>{group.source_city} → {group.destination_city} · {group.start_date} → {group.end_date}
        <div className="hint nm">
          {group.members.length
            ? t("Members: {x}", { x: group.members.map((m) => m.name).join(", ") })
            : t("Nobody has joined yet.")}
          {meName ? ` · ${t("You are {x}", { x: meName })}` : ""}
        </div>
      </div>

      {!member && <JoinBox token={token} onJoined={(m) => { setMember(m); }} />}

      <div className="group-grid">
        <Votes group={group} member={member} onChange={refresh} />
        <Expenses group={group} member={member} onChange={refresh} />
      </div>

      {group.group_notes && (
        <div className="card group-verdict">
          <p className="eyebrow">{t("What the group wants")}</p>
          <p>{group.group_notes}</p>
          <button className="btn btn-small" onClick={() => onPlanAgain(group)}>{t("Plan again with the group's picks →")}</button>
          <p className="hint nm">{t("Opens the planner with these as notes. Liked by at least half the group = must visit; more 👎 than 👍 = skipped.")}</p>
        </div>
      )}

      {tripForPlan && <PlanView trip={tripForPlan} readOnly sharedToken={null} />}
    </div>
  );
}
