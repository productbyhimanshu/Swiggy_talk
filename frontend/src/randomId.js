// crypto.randomUUID is missing on plain-http pages other than localhost
// (e.g. testing over office Wi-Fi by IP); getRandomValues works everywhere.
export function randomId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
