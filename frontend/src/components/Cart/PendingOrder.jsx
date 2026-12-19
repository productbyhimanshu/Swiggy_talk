import { useEffect, useState } from "react";
import { apiFetch } from "../../api/fetch";

const CHECK_APP =
  "Swiggy isn't showing this order yet. Look in the Swiggy app before ordering again, so you don't pay for two.";
const GRACE_MS = 120_000; // past the payment window, stop waiting for an answer

/**
 * Follows an order until Swiggy settles it.
 *   checking          unclear reply: max_checks looks at the user's active orders
 *   awaiting_payment  UPI: follow the payment until Swiggy reports a result
 * It can be hidden but not cancelled: checking goes on so a payment isn't lost.
 */
export default function PendingOrder({ pending, onPlaced, onRetry, onDismiss }) {
  const [checks, setChecks] = useState(0);
  const [paid, setPaid]     = useState(false);
  const [result, setResult] = useState(null); // { status: not_placed | unknown, message }
  const [hidden, setHidden] = useState(false);

  useEffect(() => {
    if (!pending) return;
    let alive = true;
    let timer;
    let n = 0;
    setChecks(0);
    setPaid(false);
    setResult(null);
    setHidden(false);

    const finish = (r) => {
      setResult(r);
      setHidden(false);
    };

    async function check() {
      let data = { status: "pending" };
      try {
        const r = await apiFetch("/api/order/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: pending.token }),
        });
        if (r.ok) data = await r.json();
        else if (r.status === 404) data = { status: "unknown", message: CHECK_APP };
      } catch {
        // Offline or the server is restarting: try again on the next check.
      }
      if (!alive) return;
      n += 1;
      setChecks(n);
      if (data.paid) setPaid(true);
      if (data.status === "placed") return onPlaced(data);
      if (data.status !== "pending") return finish(data);
      const outOfChecks = pending.max_checks && n >= pending.max_checks;
      const outOfTime = pending.window_ms && Date.now() > pending.started_at + pending.window_ms + GRACE_MS;
      if (outOfChecks || outOfTime) return finish({ status: "unknown", message: CHECK_APP });
      timer = setTimeout(check, pending.every_ms);
    }

    timer = setTimeout(check, pending.first_check_ms);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
    // Restart only for a different order, not when the callbacks change.
  }, [pending?.token]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!pending) return null;
  const upi = pending.status === "awaiting_payment";

  if (hidden) {
    return (
      <button style={pill} onClick={() => setHidden(false)}>
        {upi && !paid ? "Waiting for your UPI payment" : "Checking your order"} · open
      </button>
    );
  }

  let title = "checking with Swiggy";
  if (result) title = result.status === "not_placed" ? "not ordered" : "not confirmed";
  else if (upi) title = paid ? "payment received" : `pay ₹${Number(pending.total).toFixed(0)}`;

  return (
    <div className="basket-overlay">
      <div className="basket" role="dialog" aria-label={title} style={{ maxHeight: "85vh" }}>
        <div className="grabber" />
        <div className="head">
          <div className="from">
            <div className="top">{title}</div>
            <div className="rest">{pending.restaurant_name || "your order"}</div>
          </div>
        </div>

        <div style={body} aria-live="polite">
          {result && <p style={text}>{result.message}</p>}
          {!result && upi && !paid && (
            <>
              <p style={text}>Open Swiggy's payment page. Scan the QR on a computer, or tap to open your UPI app on a phone.</p>
              <a href={pending.pay_url} target="_blank" rel="noopener noreferrer" style={payLink}>
                Open UPI payment page
              </a>
              <p style={note}>Keep Bhook open. Your order isn't placed until the payment goes through.</p>
            </>
          )}
          {!result && upi && paid && <p style={text}>Waiting for Swiggy to confirm your order. Don't pay again.</p>}
          {!result && !upi && (
            <>
              <p style={text}>Swiggy didn't answer clearly, so I'm checking whether your order went through.</p>
              <p style={note}>Check {Math.min(checks + 1, pending.max_checks)} of {pending.max_checks}, takes about a minute</p>
            </>
          )}
        </div>

        <div className="cta-row">
          {!result && <button className="ghost" onClick={() => setHidden(true)}>Hide, keep checking</button>}
          {result && <button className="ghost" onClick={onDismiss}>Close</button>}
          {result?.status === "not_placed" && (
            <button className="primary" onClick={() => onRetry(false)}>Try again</button>
          )}
          {result?.status === "unknown" && (
            <button className="primary" onClick={() => onRetry(true)}>It's not in Swiggy, try again</button>
          )}
        </div>
      </div>
    </div>
  );
}

const body = { padding: "20px 16px", textAlign: "center" };
const text = { margin: "0 0 14px", fontSize: 14, lineHeight: 1.5 };
const note = { margin: "14px 0 0", fontSize: 12, color: "var(--mute)" };
const payLink = {
  display: "inline-block",
  padding: "12px 24px",
  borderRadius: 999,
  background: "oklch(0.20 0.012 60)",
  color: "#fff",
  fontSize: 14,
  fontWeight: 600,
  textDecoration: "none",
};
const pill = {
  position: "fixed",
  top: 40,
  left: "50%",
  transform: "translateX(-50%)",
  zIndex: 9997,
  padding: "8px 16px",
  border: "none",
  borderRadius: 999,
  background: "#a85d00",
  color: "#fff",
  fontSize: 12,
  fontWeight: 600,
  fontFamily: "inherit",
  cursor: "pointer",
};
