import { useEffect, useState } from "react";
import { getStudy, markStudy, startStudy, subscribeStudy } from "../study";

const clock = (ms) => {
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
};

// Shown only when the page was opened with a study link (see study.js).
export default function StudyBar() {
  const [study, setStudy] = useState(getStudy);
  useEffect(() => subscribeStudy(() => setStudy(getStudy())), []);
  if (!study) return null;

  return (
    <div style={bar}>
      <span>{study.participant} · {study.task}</span>
      {!study.startedAt && (
        <button style={btn} onClick={startStudy}>Start when you read the task</button>
      )}
      {study.startedAt && !study.ended && (
        <>
          <span>timing…</span>
          <button style={btn} onClick={() => markStudy("gave_up")}>Give up</button>
        </>
      )}
      {study.ended && (
        <strong>
          {study.ended === "gave_up" ? "Gave up" : "Done"} at {clock(study.marks[study.ended])}
        </strong>
      )}
      {study.saveFailed && <strong style={{ color: "#ffb4a8" }}>Not saved, note the time</strong>}
    </div>
  );
}

const bar = {
  position: "fixed",
  top: 4,
  left: "50%",
  transform: "translateX(-50%)",
  zIndex: 9998,
  display: "flex",
  gap: 10,
  alignItems: "center",
  whiteSpace: "nowrap",
  padding: "5px 12px",
  borderRadius: 999,
  background: "oklch(0.20 0.012 60)",
  color: "#fff",
  fontSize: 12,
  fontFamily: "'Plus Jakarta Sans', system-ui, sans-serif",
};
const btn = {
  border: "none",
  borderRadius: 999,
  padding: "4px 10px",
  background: "#fff",
  color: "#222",
  fontSize: 12,
  fontWeight: 600,
  fontFamily: "inherit",
  cursor: "pointer",
};
