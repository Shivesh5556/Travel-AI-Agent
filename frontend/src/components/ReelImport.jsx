import { useState } from "react";
import { api } from "../api.js";
import { useI18n } from "../i18n.jsx";

/*
  v33: "Saw a trip on Instagram?" Paste the Reel link (or its caption); we
  pull out the city and the named places and fill in the planner, with each
  place as a "Must visit" note. You choose which places to keep.
*/
export default function ReelImport({ onUse, embedded = false }) {
  const { t } = useI18n();
  const [url, setUrl] = useState("");
  const [text, setText] = useState("");
  const [showText, setShowText] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [found, setFound] = useState(null);
  const [keep, setKeep] = useState([]);

  async function read(e) {
    e.preventDefault();
    if (busy || (!url.trim() && !text.trim())) return;
    setBusy(true);
    setError("");
    setFound(null);
    try {
      const result = await api.inspire(url.trim() || null, text.trim() || null);
      setFound(result);
      setKeep(result.places);
    } catch (err) {
      setError(err.message);
      setShowText(true);          // the caption box always works
    } finally {
      setBusy(false);
    }
  }

  function use() {
    const notes = keep.map((p) => `Must visit ${p}.`).join(" ");
    onUse({
      kind: "full",
      destination: found.destination_city || null,
      days: found.days || null,
      notes,
      nonce: Date.now(),
    });
  }

  return (
    <div className={embedded ? "reel-embedded" : "card reel-card"}>
      {!embedded && <p className="eyebrow">{t("Saw a trip on Instagram?")}</p>}
      {embedded && (
        <p className="hint nm">
          {t("Paste the Reel link or its caption. We find the city and the places in it, you choose which to keep, and the form is filled in for you.")}
        </p>
      )}
      <form onSubmit={read} className="reel-form">
        <div className="edit-row">
          <input type="url" inputMode="url" value={url} placeholder="https://www.instagram.com/reel/…"
            aria-label={t("Reel or YouTube link")} onChange={(e) => setUrl(e.target.value)} disabled={busy} />
          <button className="btn btn-small" disabled={busy || (!url.trim() && !text.trim())}>
            {busy ? t("Reading…") : t("Find the places")}
          </button>
        </div>
        {!showText ? (
          <button type="button" className="link-btn" onClick={() => setShowText(true)}>{t("or paste the caption")}</button>
        ) : (
          <textarea rows="3" maxLength={2200} value={text} aria-label={t("Reel caption")}
            placeholder={t("Paste the caption here, e.g. 3 days in Jaipur: Amer Fort, Hawa Mahal, Nahargarh Fort…")}
            onChange={(e) => setText(e.target.value)} disabled={busy} />
        )}
      </form>

      {error && <div className="error-box" role="alert">{error}</div>}

      {found && (
        <div className="reel-found">
          <p className="nm">
            {found.destination_city
              ? t("Looks like a trip to {x}", { x: found.destination_city })
              : t("We could not tell the city - pick it in the planner")}
            {found.days ? ` · ${t("{n} days", { n: found.days })}` : ""}
          </p>
          {found.places.length > 0 && (
            <div className="chips small">
              {found.places.map((place) => (
                <button key={place} type="button" className="chip" aria-pressed={keep.includes(place)}
                  onClick={() => setKeep((k) => (k.includes(place) ? k.filter((p) => p !== place) : [...k, place]))}>
                  {place}
                </button>
              ))}
            </div>
          )}
          <button className="btn btn-small" onClick={use}>{t("Fill in the planner →")}</button>
          <p className="hint nm">
            {t("We read the caption, not the video. The planner still checks every place on the map and will not invent one it cannot find.")}
          </p>
        </div>
      )}
    </div>
  );
}
