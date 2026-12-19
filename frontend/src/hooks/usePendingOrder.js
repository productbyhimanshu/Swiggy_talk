import { useCallback, useState } from "react";

// An order Swiggy hasn't settled yet. Kept in sessionStorage so a refresh, or
// coming back from a UPI app, carries on checking the same order.
const KEY = "bhook_pending_order";

function load() {
  try {
    return JSON.parse(sessionStorage.getItem(KEY));
  } catch {
    return null;
  }
}

export function usePendingOrder() {
  const [pending, setPending] = useState(load);

  const save = useCallback((value) => {
    setPending(value);
    try {
      if (value) sessionStorage.setItem(KEY, JSON.stringify(value));
      else sessionStorage.removeItem(KEY);
    } catch {
      // Storage blocked: checking still works until the page is reloaded.
    }
  }, []);

  const start = useCallback((data) => save({ ...data, started_at: Date.now() }), [save]);
  const clear = useCallback(() => save(null), [save]);
  return { pending, start, clear };
}
