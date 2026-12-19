import { apiFetch } from "./api/fetch";
import { randomId } from "./randomId";

// Usability-study timer. Off unless the page is opened with a study link,
// e.g. /?p=P1&task=vague. Times run from the Start button to a ready review
// screen. Sends labels and timings only, never chat text.
const KEY = "bhook_study";
const CHANGED = "bhook:study";
const ENDS = new Set(["review_ready", "gave_up"]);

let study = readInitial();

function readInitial() {
  const url = new URL(window.location.href);
  const p = url.searchParams.get("p");
  const task = url.searchParams.get("task");
  if (/^[\w-]{1,12}$/.test(p || "") && /^[\w-]{1,24}$/.test(task || "")) {
    // Drop the labels from the URL: opening the link starts a new run, while a
    // refresh or the Swiggy login redirect continues the current one.
    url.searchParams.delete("p");
    url.searchParams.delete("task");
    window.history.replaceState(null, "", url.pathname + url.search);
    const fresh = { participant: p, task, marks: {}, messages: 0 };
    persist(fresh);
    return fresh;
  }
  try {
    return JSON.parse(sessionStorage.getItem(KEY));
  } catch {
    return null;
  }
}

function persist(value) {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(value));
  } catch {
    // Storage blocked: the run still works until the page is reloaded.
  }
}

function update(patch) {
  study = { ...study, ...patch };
  persist(study);
  window.dispatchEvent(new Event(CHANGED));
}

export const getStudy = () => study;

export function subscribeStudy(fn) {
  window.addEventListener(CHANGED, fn);
  return () => window.removeEventListener(CHANGED, fn);
}

export function startStudy() {
  update({ runId: randomId(), startedAt: Date.now(), marks: {}, messages: 0, ended: null, saveFailed: false });
  markStudy("start");
}

export function countStudyMessage() {
  if (!study?.startedAt || study.ended) return;
  update({ messages: study.messages + 1 });
  markStudy("first_message");
}

export function markStudy(event) {
  if (!study?.startedAt || study.ended || event in study.marks) return;
  const elapsed = Math.max(0, Date.now() - study.startedAt);
  const { runId, participant, task, messages } = study;
  update({ marks: { ...study.marks, [event]: elapsed }, ended: ENDS.has(event) ? event : null });
  apiFetch("/api/study/event", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ run_id: runId, participant, task, event, elapsed_ms: elapsed, messages }),
  })
    .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); })
    .catch(() => { if (study.runId === runId) update({ saveFailed: true }); });
}
