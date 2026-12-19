"""Phase 13 — review summary + user-confirmed place_food_order (cash or UPI).

Order safety (architecture §5, §19):
  • Real `place_food_order` is guarded by ORDER_ENABLED (set in .env); when
    false the endpoint returns 403 with an explanation the UI renders.
  • Swiggy places whatever is in the user's *Swiggy* cart, so the only cart
    that counts is the live one from get_food_cart. Before placing, the cart
    is rebuilt from the items the user confirmed and must read back matching.
  • Success means Swiggy returned a placed order, or a new order is visible in
    the user's active orders. Anything else is never shown as placed.
  • Unclear answers (timeouts, server errors) return status "checking" and the
    browser calls /api/order/check 5 times over about a minute. Still missing
    isn't proof it failed, so the user checks the Swiggy app before retrying.
  • UPI returns "awaiting_payment" with Swiggy's payment page; /api/order/check
    then follows the payment until Swiggy reports a result or the time runs out.
  • What is being checked travels in a signed token, not server memory, so a
    server restart can't lose track of someone who has already paid.
  • One placement at a time per person, no placement while an order from the
    same restaurant is active or an earlier attempt is still unresolved.
  • confirmed=True is mandatory; missing it returns 400.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from phases.phase_00.config import get_settings
from phases.phase_00.logging_setup import get_logger
from phases.phase_00.services.identity import current_uid_var, sign_payload, verify_payload
from phases.phase_00.services.order_guard import OrderDisabledError
from phases.phase_00.services.swiggy_api import SwiggyApiClient, SwiggyApiError
from phases.phase_00.services.swiggy_auth import ReauthRequired
from phases.phase_04.services.swiggy_read import SwiggyReadClient
from phases.phase_07.session import get_session

log = get_logger(__name__)
router = APIRouter(prefix="/api/order", tags=["order"])

_CART_CAP = 1000  # ₹ — Swiggy Builders Club cap (architecture §2)
_RETRY_HOLDOFF_SECONDS = 180

# Unclear attempt: 5 checks in about a minute. Swiggy asks for 2-5s before the first.
_CHECKS = 5
_FIRST_CHECK_MS = 3_000
_CHECK_EVERY_MS = 14_000
_PENDING_PURPOSE = "order_pending"

# Per-process guards (single worker today; move to Redis with more workers).
_place_locks: dict[str, asyncio.Lock] = {}
_hold_until: dict[str, float] = {}
_recorded_orders: set[str] = set()


def _guard_key(session_id: str) -> str:
    """Per person, not per chat: a refresh starts a new session but must not
    lift the duplicate-order hold."""
    return current_uid_var.get() or session_id


# ── Schemas ───────────────────────────────────────────────────────────────────

class ClientCartItem(BaseModel):
    id: str
    name: str
    price: float
    quantity: int = 1
    veg: bool | None = None
    restaurant_id: str | None = None
    restaurant: str | None = None
    image: str | None = None


class ReviewRequest(BaseModel):
    session_id: str
    # The basket the user sees. Pushed into Swiggy's cart before reading it
    # back; shown (with placing disabled) only if Swiggy's cart can't be read.
    items: list[ClientCartItem] = Field(default_factory=list)
    restaurant_id: str | None = None
    restaurant_name: str | None = None


class PlaceOrderRequest(BaseModel):
    session_id: str
    confirmed: bool = Field(
        default=False,
        description="User must explicitly confirm via the Review screen CTA.",
    )
    payment_method: str = Field(default="COD", description="COD or UPI.")
    # After an unclear attempt: the user looked in the Swiggy app and the order isn't there.
    checked_app: bool = False
    items: list[ClientCartItem] = Field(default_factory=list)
    restaurant_id: str | None = None
    restaurant_name: str | None = None


class CheckRequest(BaseModel):
    token: str = Field(max_length=20_000)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _unwrap_cart(raw: Any) -> dict[str, Any]:
    """get_food_cart's structuredContent keeps the cart under `data` (None when empty)."""
    if not isinstance(raw, dict):
        return {}
    data = raw.get("data")
    if isinstance(data, dict):
        return data
    return raw


def _first(d: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def _num(v: Any) -> float:
    try:
        return float(str(v).replace("₹", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return 0.0


def _extract_cart_summary(raw: Any) -> dict[str, Any]:
    """Normalise Swiggy's cart payload into the shape the Review UI expects."""
    cart = _unwrap_cart(raw)
    items_raw = _first(cart, "cartItems", "items", "cart_items", default=[]) or []
    items: list[dict] = []
    subtotal = 0.0
    for it in items_raw:
        if not isinstance(it, dict):
            continue
        qty = int(_num(_first(it, "quantity", "qty", default=1)) or 1)
        # Swiggy's final_price / total are LINE totals (₹658 for 2 × ₹329).
        unit = _num(_first(it, "price", "unitPrice", "unit_price", default=0))
        line_total = _num(_first(it, "final_price", "finalPrice", "total", "subtotal", default=0))
        price = unit or (round(line_total / qty, 2) if line_total else 0.0)
        veg = _first(it, "isVeg", "is_veg", "veg")
        if isinstance(veg, str):
            veg = veg.strip().lower() in ("1", "true", "veg")
        items.append({
            "id":       str(_first(it, "menu_item_id", "itemId", "item_id", "id", default="")),
            "name":     _first(it, "name", "item_name", "itemName", default="Item"),
            "price":    price,
            "quantity": qty,
            "veg":      veg,
            "image":    _first(it, "imageUrl", "image"),
        })
        subtotal += price * qty

    # Swiggy's food cart keeps the bill under `pricing`:
    # {item_total, delivery_charge, taxes_and_charges, to_pay}
    bill = _first(cart, "pricing", "bill", "billDetails", "bill_details", default={}) or {}
    if not isinstance(bill, dict):
        bill = {}
    item_total = _num(_first(bill, "item_total", "itemTotal", default=None) or subtotal)
    delivery = _num(_first(bill, "delivery_charge", "deliveryFee", "delivery", default=0))
    taxes = _num(_first(bill, "taxes_and_charges", "taxes", "gst", default=0))
    discount = _num(_first(bill, "discount", "total_discount", default=0))
    total = _num(_first(bill, "to_pay", "toPay", "grandTotal", "total", default=None)
                 or _first(cart, "to_pay", "toPay", "grandTotal", "total", default=None)
                 or (item_total + delivery + taxes - discount))
    # Whatever Swiggy charges but doesn't itemise — shown so the user sees
    # why the total is higher than the visible lines.
    other = total - (item_total + delivery + taxes - discount)

    restaurant = _first(cart, "restaurant", "restaurantDetails", default={}) or {}
    if not isinstance(restaurant, dict):
        restaurant = {}
    status = restaurant.get("availabilityStatus")
    eta = _first(restaurant, "eta", "deliveryTime") or cart.get("eta")
    if not eta and isinstance(restaurant.get("deliverySubtitle"), str):
        m = re.match(r"\s*(\d+(?:\s*-\s*\d+)?)\s*min", restaurant["deliverySubtitle"])
        eta = m.group(1).replace(" ", "") if m else None
    return {
        "restaurant": {
            "id":   _first(restaurant, "restaurantId", "id") or _first(cart, "restaurantId", "restaurant_id"),
            "name": _first(restaurant, "name") or _first(cart, "restaurantName", "restaurant_name", default="—"),
            "eta":  eta,
            "open": status in (None, "OPEN"),
        },
        "items":         items,
        "subtotal":      round(item_total, 2),
        "delivery_fee":  round(delivery, 2),
        "taxes":         round(taxes, 2),
        "discount":      round(discount, 2),
        "other_charges": round(other, 2) if other > 0.5 else 0.0,
        "total":         round(total, 2),
        "currency":      "INR",
        "payment_methods": ["COD"],
    }


def _summary_from_client(req: ReviewRequest | PlaceOrderRequest) -> dict[str, Any]:
    """Display-only summary from the browser basket (placing stays disabled)."""
    items = [
        {
            "id":       it.id,
            "name":     it.name,
            "price":    float(it.price),
            "quantity": int(it.quantity),
            "veg":      it.veg,
            "image":    it.image,
        }
        for it in req.items
    ]
    subtotal = sum(it["price"] * it["quantity"] for it in items)
    return {
        "restaurant": {
            "id":   req.restaurant_id or (req.items[0].restaurant_id if req.items else None),
            "name": req.restaurant_name or (req.items[0].restaurant if req.items else "—"),
            "eta":  None,
            "open": True,
        },
        "items":        items,
        "subtotal":     round(subtotal, 2),
        "delivery_fee": 0.0,
        "taxes":        0.0,
        "discount":     0.0,
        "total":        round(subtotal, 2),
        "currency":     "INR",
        "payment_methods": ["COD"],
        "_source": "client-fallback",
    }


def _same_items(live: list[dict], confirmed: list[ClientCartItem]) -> bool:
    want = {str(it.id): int(it.quantity) for it in confirmed}
    have: dict[str, int] = {}
    for it in live:
        have[str(it["id"])] = have.get(str(it["id"]), 0) + int(it["quantity"])
    return bool(want) and want == have


async def _rebuild_swiggy_cart(
    read: SwiggyReadClient, req: ReviewRequest | PlaceOrderRequest, address_id: str
) -> None:
    """Make Swiggy's cart exactly the confirmed basket: empty it, then add each item."""
    restaurant_id = req.restaurant_id or (req.items[0].restaurant_id if req.items else None)
    if not restaurant_id:
        raise HTTPException(400, "Basket has no restaurant — add the dish again.")
    await read.flush_food_cart()
    await read.update_food_cart(
        items=[{"menu_item_id": it.id, "quantity": it.quantity} for it in req.items],
        restaurant_id=restaurant_id,
        address_id=address_id,
        restaurant_name=req.restaurant_name,
    )


def _order_id_from(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    for scope in (result, result.get("data"), result.get("order")):
        if isinstance(scope, dict):
            oid = _first(scope, "orderId", "order_id")
            if oid:
                return str(oid)
    return None


def _payment_options(raw: Any) -> dict[str, Any]:
    """cod: True/False as Swiggy reports it, None when Swiggy doesn't mention cash."""
    raw = raw if isinstance(raw, dict) else {}
    cod = raw.get("cod")
    qr = ((raw.get("platforms") or {}).get("desktop") or {}).get("methods") or []
    return {
        "cod": bool(cod.get("available")) if isinstance(cod, dict) else None,
        "upi": any(isinstance(m, dict) and m.get("kind") == "qr" for m in qr),
    }


def _is_pending_payment(result: Any) -> bool:
    return isinstance(result, dict) and (
        str(result.get("status")).upper() == "PENDING_PAYMENT"
        or str(result.get("normalizedStatus")).lower() == "pending")


def _clearly_rejected(exc: Exception) -> bool:
    """True only when Swiggy refused the order. After a timeout, network or
    server error the order may exist, so those must not read as "not ordered"."""
    if not isinstance(exc, SwiggyApiError) or not 400 <= (exc.status_code or 0) < 500:
        return False
    return not re.search(r"\b5\d\d\b|time[d -]*out|internal server|gateway", str(exc), re.IGNORECASE)


def _matches_restaurant(order: dict, restaurant_id: Any, restaurant_name: Any) -> bool:
    if restaurant_id and str(order.get("restaurantId")) == str(restaurant_id):
        return True
    return bool(restaurant_name) and order.get("restaurantName") == restaurant_name


# ── /api/order/review ─────────────────────────────────────────────────────────

@router.post("/review")
async def order_review(req: ReviewRequest) -> dict[str, Any]:
    """
    Build the Review screen from Swiggy's live cart, after pushing the user's
    basket into it. If Swiggy's cart can't be confirmed, the basket is shown
    with placing disabled and the reason listed under issues.
    """
    state = get_session(req.session_id)
    if not state.address_id:
        raise HTTPException(400, "No delivery address set — pick one and retry.")

    read = SwiggyReadClient()
    summary: dict[str, Any] = {"items": []}
    issues: list[str] = []
    try:
        if req.items:
            await _rebuild_swiggy_cart(read, req, state.address_id)
        summary = _extract_cart_summary(
            await read.get_food_cart(state.address_id, req.restaurant_name)
        )
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("review_cart_sync_failed", error=str(exc))

    if not summary["items"]:
        if not req.items:
            raise HTTPException(400, "Cart is empty — add something first.")
        summary = _summary_from_client(req)
        issues.append("Couldn't confirm your basket with Swiggy — try again in a moment.")
    elif req.items and not _same_items(summary["items"], req.items):
        issues.append("Swiggy's basket doesn't match yours — go back and re-add the dishes.")

    if summary["total"] > _CART_CAP:
        issues.append(f"Cart total ₹{summary['total']:.0f} exceeds ₹{_CART_CAP} cap")
    if not summary["restaurant"]["open"]:
        issues.append("Restaurant is currently closed")

    settings = get_settings()
    summary["address"] = {
        "id":    state.address_id,
        "label": getattr(state, "address_label", None),
        "chip":  getattr(state, "address_chip", None),
        "text":  getattr(state, "address_text", None),
    }
    summary["payment_options"] = {"cod": None, "upi": False}
    if not issues:
        try:
            summary["payment_options"] = _payment_options(await read.get_payment_options(state.address_id))
        except ReauthRequired:
            raise
        except Exception as exc:
            log.warning("payment_options_failed", error=str(exc))
    summary["can_place_order"] = settings.orders_allowed and not issues
    summary["issues"] = issues
    summary["orders_enabled"] = settings.orders_allowed
    if not settings.orders_allowed:
        summary["disabled_reason"] = (
            "Ordering through Bhook is switched off right now. "
            "You can still order these dishes in the Swiggy app."
        )
    log.info(
        "order_review_built",
        session=req.session_id,
        item_count=len(summary["items"]),
        total=summary["total"],
        source=summary.get("_source", "swiggy"),
        can_place=summary["can_place_order"],
    )
    return summary


# ── /api/order/place ──────────────────────────────────────────────────────────

@router.post("/place")
async def place_order(req: PlaceOrderRequest) -> dict[str, Any]:
    """Place a real Swiggy order (cash or UPI) for exactly the confirmed basket."""
    if not req.confirmed:
        raise HTTPException(400, "User must confirm order via the Review screen.")
    if req.payment_method.upper() not in ("COD", "CASH", "UPI"):
        raise HTTPException(400, "Pay with cash on delivery or UPI.")
    if not req.items:
        raise HTTPException(400, "Cart is empty.")

    lock = _place_locks.setdefault(_guard_key(req.session_id), asyncio.Lock())
    if lock.locked():
        raise HTTPException(409, "Your order is already being placed — hang on.")
    async with lock:
        return await _place_locked(req)


async def _place_locked(req: PlaceOrderRequest) -> dict[str, Any]:
    key = _guard_key(req.session_id)
    if time.time() < _hold_until.get(key, 0) and not req.checked_app:
        raise HTTPException(
            409,
            "Your last attempt wasn't settled yet. Check your Swiggy app before trying again.",
        )

    state = get_session(req.session_id)
    if not state.address_id:
        raise HTTPException(400, "No delivery address set.")
    address_id = state.address_id
    read = SwiggyReadClient()

    # 1. Swiggy's cart must be exactly what the user confirmed.
    try:
        await _rebuild_swiggy_cart(read, req, address_id)
        summary = _extract_cart_summary(await read.get_food_cart(address_id, req.restaurant_name))
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("place_order_cart_sync_failed", error=str(exc))
        raise HTTPException(502, "Couldn't update your Swiggy basket — nothing was ordered. Try again.")
    if not _same_items(summary["items"], req.items):
        log.warning("place_order_cart_mismatch", live=len(summary["items"]), confirmed=len(req.items))
        raise HTTPException(409, "Couldn't confirm your basket with Swiggy — nothing was ordered.")
    if summary["total"] > _CART_CAP:
        raise HTTPException(400, f"Cart total exceeds ₹{_CART_CAP} cap.")
    if not summary["restaurant"]["open"]:
        raise HTTPException(409, "Restaurant just went offline — please pick again.")

    rest_id = summary["restaurant"]["id"] or req.restaurant_id
    rest_name = summary["restaurant"]["name"] if summary["restaurant"]["name"] != "—" else req.restaurant_name

    # 2. Don't stack a second order on one that's still in progress.
    try:
        active_before = await read.get_food_orders(address_id, active_only=True)
    except Exception as exc:
        log.warning("place_order_active_check_failed", error=str(exc))
        raise HTTPException(502, "Couldn't check your active Swiggy orders — nothing was ordered.")
    if any(_matches_restaurant(o, rest_id, rest_name) for o in active_before):
        raise HTTPException(409, f"You already have an active order from {rest_name}. Check Swiggy first.")
    known_ids = {str(o.get("orderId")) for o in active_before}

    order = {
        "u": current_uid_var.get(), "key": key, "t": time.time(), "a": address_id,
        "rid": rest_id, "rname": rest_name, "total": summary["total"],
        "eta": summary["restaurant"]["eta"],
        "items": [{k: it[k] for k in ("id", "name", "price", "quantity", "veg")} for it in summary["items"]],
        "known": sorted(known_ids),
    }
    upi = req.payment_method.upper() == "UPI"

    # 3. Place it.
    result: Any = None
    try:
        result = await SwiggyApiClient().place_food_order(
            address_id=address_id, payment_method="UPI" if upi else "Cash", upi_qr=upi)
    except OrderDisabledError as exc:
        log.info("place_order_blocked_by_guard", reason=str(exc))
        raise HTTPException(403, "Ordering through Bhook is switched off right now.")
    except ReauthRequired:
        raise  # login expired: Swiggy never took the order
    except Exception as exc:
        log.error("place_order_failed", error=str(exc), error_type=type(exc).__name__)
        if _clearly_rejected(exc):
            raise HTTPException(502, f"Swiggy didn't accept the order — nothing was ordered. {exc}")

    # 4. Only a real Swiggy order counts as success.
    order_id = _order_id_from(result)
    if _is_pending_payment(result):
        waiting = _await_payment(result, order, key)
        if waiting:
            return waiting
    elif order_id and not upi:
        return _placed(order, order_id, "COD", key)

    _hold_until[key] = time.time() + _RETRY_HOLDOFF_SECONDS
    log.error("place_order_unconfirmed", got_fields=sorted(result) if isinstance(result, dict) else None)
    return {
        "ok": False, "status": "checking",
        "token": sign_payload(_PENDING_PURPOSE, {**order, "k": "orders", "pay": "UPI" if upi else "COD"}),
        "first_check_ms": _FIRST_CHECK_MS, "every_ms": _CHECK_EVERY_MS, "max_checks": _CHECKS,
        "total": order["total"], "restaurant_name": rest_name,
    }


def _await_payment(result: dict, order: dict, key: str) -> dict[str, Any] | None:
    """Swiggy created a UPI order that is waiting for payment."""
    url = result.get("bridgeUrl")
    if not (result.get("paasId") and result.get("orderId") and str(url).startswith("https://")):
        return None
    # Echo only what Swiggy sent: lat/lng must never be guessed.
    payment = {k: result[k] for k in ("paasId", "orderId", "addressId", "cartId", "lat", "lng")
               if result.get(k) is not None}
    payment.setdefault("addressId", order["a"])
    window_s = min(max(_num(result.get("maxTimeToPollForInMs")) / 1000 or 300, 60), 900)
    every_ms = int(min(max(_num(result.get("pollingIntervalInMs")) or 5_000, 3_000), 30_000))
    _hold_until[key] = time.time() + window_s
    log.info("upi_payment_started", order_id=payment["orderId"], window_s=window_s)
    return {
        "ok": False, "status": "awaiting_payment", "pay_url": url,
        "token": sign_payload(_PENDING_PURPOSE, {**order, "k": "upi", "p": payment, "w": window_s}),
        "first_check_ms": every_ms, "every_ms": every_ms, "window_ms": int(window_s * 1000),
        "total": order["total"], "restaurant_name": order["rname"],
    }


def _placed(order: dict, order_id: str, payment: str, key: str) -> dict[str, Any]:
    _hold_until.pop(key, None)
    if order_id not in _recorded_orders:
        _recorded_orders.add(order_id)
        try:
            from phases.phase_00.services import memory as user_memory
            user_memory.record_order(
                restaurant_id=order["rid"], restaurant_name=order["rname"],
                items=[{**it, "qty": it.get("quantity", 1)} for it in order["items"]],
                total=order["total"],
            )
        except Exception as exc:
            log.warning("memory_record_order_failed", error=str(exc))
        log.info("order_placed", order_id=order_id, payment=payment,
                 total=order["total"], restaurant=order["rname"])
    return {
        "ok": True, "status": "placed", "order_id": order_id, "payment": payment,
        "total": order["total"], "eta": order["eta"], "items": order["items"],
        "restaurant": {"id": order["rid"], "name": order["rname"], "eta": order["eta"]},
    }


# ── /api/order/check — follow an attempt that isn't settled yet ──────────────

@router.post("/check")
async def check_order(req: CheckRequest) -> dict[str, Any]:
    """One check. status: placed | pending | not_placed | unknown."""
    order = verify_payload(_PENDING_PURPOSE, req.token)
    if order is None or order.get("u") != current_uid_var.get():
        raise HTTPException(404, "This order check is no longer valid. Check your Swiggy app.")
    key = order["key"]
    if order["k"] == "upi":
        return await _check_payment(order, key)

    try:
        active = await SwiggyReadClient().get_food_orders(order["a"], active_only=True)
    except ReauthRequired:
        raise
    except Exception as exc:
        log.warning("order_check_failed", error=str(exc))
        return {"status": "pending"}
    for o in active:
        oid = str(o.get("orderId") or "")
        unpaid = re.search(r"payment|fail|cancel", str(o.get("orderStatus")), re.IGNORECASE)
        if oid and oid not in order["known"] and not unpaid and _matches_restaurant(o, order["rid"], order["rname"]):
            return _placed(order, oid, order["pay"], key)
    return {"status": "pending"}


def _not_placed(key: str, message: str) -> dict[str, Any]:
    _hold_until.pop(key, None)
    return {"status": "not_placed", "message": message}


def _unknown(key: str, message: str) -> dict[str, Any]:
    _hold_until[key] = time.time() + _RETRY_HOLDOFF_SECONDS
    return {"status": "unknown", "message": message}


async def _check_payment(order: dict, key: str) -> dict[str, Any]:
    api = SwiggyApiClient()
    payment = order["p"]
    expired = time.time() > order["t"] + order["w"]
    try:
        seen = await api.check_payment_status(payment)
    except ReauthRequired:
        raise
    except Exception as exc:
        log.warning("payment_check_failed", order_id=payment["orderId"], error=str(exc))
        seen = None
    seen = seen if isinstance(seen, dict) else {}
    status = str(seen.get("status") or "").lower().replace("_", "-")

    if status == "refund-initiated":
        return _not_placed(key, "The order didn't go through and Swiggy has started your refund. Check the Swiggy app.")
    if status == "cancelled":
        return _not_placed(key, "Swiggy cancelled this order. If you paid, the refund will show in the Swiggy app.")
    if status == "cart-changed":
        return _not_placed(key, "The price or stock changed, so nothing was ordered. Review your basket and try again.")
    if status == "failed" or seen.get("isTerminalFailure") is True:
        return _not_placed(key, "The payment didn't go through, so nothing was ordered. Try again.")

    paid = status in ("success", "paid") or seen.get("isTerminalSuccess") is True
    if paid and seen.get("confirmed") is True:
        return _placed(order, str(payment["orderId"]), "UPI", key)
    if not paid and not expired:
        return {"status": "pending"}

    # Paid but not finalised yet, or out of time: Swiggy wants confirm_order.
    try:
        done = await api.confirm_order(payment)
    except ReauthRequired:
        raise
    except Exception as exc:
        log.warning("confirm_order_failed", order_id=payment["orderId"], error=str(exc))
        done = None
    outcome = str(done.get("result") or "").lower() if isinstance(done, dict) else ""
    if outcome == "success":
        return _placed(order, str(payment["orderId"]), "UPI", key)
    if outcome == "failed" and not paid:
        return _not_placed(key, "The payment wasn't completed in time, so nothing was ordered. Try again.")
    if outcome == "failed" or expired:
        return _unknown(key, "Swiggy hasn't confirmed this order. If money left your account, don't pay again: "
                             "check the order or refund in the Swiggy app.")
    return {"status": "pending", "paid": paid}


# ── /api/order/status/{order_id} — for OrderStatus polling ────────────────────

@router.get("/status/{order_id}")
async def order_status(order_id: str) -> dict[str, Any]:
    """Read-only Swiggy `track_food_order` wrapper. Used by OrderStatus screen."""
    if not order_id:
        raise HTTPException(400, "order_id required")
    read = SwiggyReadClient()
    try:
        raw = await read.track_food_order(order_id)
    except Exception as exc:
        log.warning("order_status_failed", order_id=order_id, error=str(exc))
        raise HTTPException(502, "Couldn't fetch order status.")
    # Swiggy: {orders: [...], statusMessage}. Pick this order (or the only one).
    orders = [o for o in (raw.get("orders") or []) if isinstance(o, dict)]
    match = next((o for o in orders if str(o.get("orderId")) == str(order_id)),
                 orders[0] if len(orders) == 1 else None)
    status = ""
    if match:
        status = str(_first(match, "orderStatus", "status", "orderDeliveryStatus",
                            "deliveryStatus", default=""))
    return {"order_id": order_id, "status": status,
            "message": raw.get("statusMessage"), "raw": raw}
