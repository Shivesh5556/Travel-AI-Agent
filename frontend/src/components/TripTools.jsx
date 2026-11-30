import { useState } from "react";
import { api } from "../api.js";
import { useI18n } from "../i18n.jsx";

/*
  v32: two things you can do with a finished plan.

  EditChat     - change it with one sentence ("make day 2 relaxed", "budget
                 40k"). The backend decides: small changes happen at once,
                 changes to the trip itself re-run the whole agent and the
                 page shows it planning again.
  ShareActions - a read-only link anyone can open (a snapshot that lives 7
                 days, without your notes) and a calendar file (.ics) that
                 adds every day and stop to Google / Apple / Outlook calendar.
*/

const EXAMPLES = ["Make day 2 relaxed", "Budget 40k", "Add one more day", "Cheaper hotel",
                  "Swap day 1 and day 2", "Skip museums", "We are vegetarian"];

export function EditChat({ trip, onEdited }) {
  const { t } = useI18n();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const history = (trip.plan?.edits || []).slice(-4).reverse();

  async function send(text) {
    const value = (text ?? message).trim();
    if (value.length < 2 || busy) return;
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const response = await api.editTrip(trip.id, value);
      setResult(response);
      setMessage("");
      await onEdited?.(response);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card edit-chat" id="edit">
      <p className="eyebrow">{t("Change this plan")}</p>
      <form
        className="edit-row"
        onSubmit={(e) => {
          e.preventDefault();
          send();
        }}
      >
        <input
          type="text"
          value={message}
          maxLength={300}
          placeholder={t("e.g. make day 2 relaxed, or budget 40k")}
          aria-label={t("Describe the change you want")}
          onChange={(e) => setMessage(e.target.value)}
          disabled={busy}
        />
        <button className="btn btn-small" type="submit" disabled={busy || message.trim().length < 2}>
          {busy ? t("Working…") : t("Change")}
        </button>
      </form>
      <div className="chips">
        {EXAMPLES.map((example) => (
          <button key={example} type="button" className="chip" disabled={busy} onClick={() => send(example)}>
            {t(example)}
          </button>
        ))}
      </div>

      {error && <div className="error-box" role="alert">{error}</div>}
      {result && (
        <div className={`notice ${result.applied?.length ? "info" : ""}`} role="status">
          {result.mode === "replan" && <strong>{t("Planning again with your change…")} </strong>}
          {(result.applied || []).map((line) => <div key={line}>✓ {line}</div>)}
          {(result.refused || []).map((line) => <div key={line}>✗ {line}</div>)}
          {result.via === "rules" && result.mode === "local" && !result.applied?.length && !result.refused?.length && (
            <div>{t("Nothing changed.")}</div>
          )}
        </div>
      )}

      {history.length > 0 && (
        <details className="alts">
          <summary>{t("Changes so far ({n})", { n: trip.plan.edits.length })}</summary>
          <ul className="edit-history">
            {history.map((entry) => (
              <li key={entry.at + entry.message}>
                <strong>“{entry.message}”</strong>
                {(entry.applied || []).map((line) => <span key={line} className="hint nm"> ✓ {line}</span>)}
                {(entry.refused || []).map((line) => <span key={line} className="hint nm"> ✗ {line}</span>)}
              </li>
            ))}
          </ul>
        </details>
      )}
      <p className="hint nm">
        {t("Small changes (lighter day, swap days, remove a stop) happen instantly. Budget, dates, people or style re-run the planner.")}
      </p>
    </div>
  );
}

export function ShareActions({ trip, sharedToken, readOnly = false }) {
  const { t } = useI18n();
  const [link, setLink] = useState(null);
  const [groupLink, setGroupLink] = useState(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  // A read-only view with no share token (the group page) has no file or
  // link of its own to offer.
  if (readOnly && !sharedToken) return null;
  const calendarHref = sharedToken ? api.sharedCalendarUrl(sharedToken) : api.calendarUrl(trip.id);

  async function startGroup() {
    setBusy(true);
    setNote("");
    try {
      const made = await api.startGroup(trip.id);
      setGroupLink(made);
      try {
        await navigator.clipboard.writeText(made.url);
        setNote(t("Group link copied"));
      } catch {
        setNote(t("Copy the link below"));
      }
    } catch (e) {
      setNote(e.message);
    } finally {
      setBusy(false);
    }
  }

  async function share() {
    setBusy(true);
    setNote("");
    try {
      const made = await api.shareTrip(trip.id);
      setLink(made);
      try {
        await navigator.clipboard.writeText(made.url);
        setNote(t("Link copied"));
      } catch {
        setNote(t("Copy the link below"));
      }
    } catch (e) {
      setNote(e.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {!sharedToken && (
        <button className="btn btn-ghost btn-small" onClick={share} disabled={busy}>
          {busy ? t("Making a link…") : t("🔗 Share a read-only link")}
        </button>
      )}
      {!sharedToken && (
        <button className="btn btn-ghost btn-small" onClick={startGroup} disabled={busy}>
          {t("👥 Start a group trip")}
        </button>
      )}
      <a className="btn btn-ghost btn-small" href={calendarHref} download>
        {t("📅 Add to calendar (.ics)")}
      </a>
      {link && (
        <div className="share-box">
          <input type="text" readOnly value={link.url} onFocus={(e) => e.target.select()} aria-label={t("Share link")} />
          <p className="hint nm">
            {t("Anyone with this link can view (not change) the plan until {d}. Your notes are not included.", {
              d: new Date(link.expires_at).toLocaleDateString("en-IN", { day: "numeric", month: "short" }),
            })}
          </p>
        </div>
      )}
      {groupLink && (
        <div className="share-box">
          <input type="text" readOnly value={groupLink.url} onFocus={(e) => e.target.select()} aria-label={t("Group link")} />
          <p className="hint nm">
            {t("Send this to your group: everyone can vote on places and add what they spend, until {d}.", {
              d: new Date(groupLink.expires_at).toLocaleDateString("en-IN", { day: "numeric", month: "short" }),
            })}
          </p>
        </div>
      )}
      {note && <p className="hint nm" role="status">{note}</p>}
    </>
  );
}
