"""Swiggy read-only tool wrappers with exponential-backoff retry.

Architecture §6 tools covered here (read path only):
  get_addresses, search_restaurants, get_restaurant_menu, search_menu,
  get_food_cart, fetch_food_coupons, track_food_order, get_food_orders

Write tools (update_food_cart, flush_food_cart, apply_food_coupon) ship in Phase 9.
The ordering endpoint stays BLOCKED until Phase 12 gate.

Retry policy (architecture §14):
  3× exponential backoff (1s, 2s, 4s) on 5xx / transport timeout.
  After exhaustion → raises SwiggyUnavailableError → caller returns swiggy_down template.
"""

from __future__ import annotations

import asyncio
from typing import Any

from phases.phase_00.config import Settings, get_settings
from phases.phase_00.logging_setup import get_logger
from phases.phase_00.services.swiggy_api import SwiggyApiClient, SwiggyApiError
from phases.phase_00.services.swiggy_auth import ReauthRequired, SwiggyAuthError, SwiggyAuthService
from phases.phase_04.utils.parse_swiggy_content import (
    parse_addresses,
    parse_addresses_structured,
    parse_menu,
    parse_menu_structured,
    parse_restaurants,
    parse_restaurants_structured,
)

log = get_logger(__name__)

_RETRY_COUNT = 3
_RETRY_BACKOFF = (1.0, 2.0, 4.0)  # seconds between retries

# Menu cache — process-local. (restaurant_id, address_id) → (cached_at, menu_dict)
# 5-minute TTL is conservative; Swiggy menus rarely change mid-session and
# this cuts ~1.5s off every refine / "more from here" / dish-level follow-up.
_MENU_CACHE_TTL = 300.0  # seconds
_menu_cache: dict[tuple[str, str], tuple[float, dict]] = {}


def clear_menu_cache() -> None:
    """Test helper — drop all cached menus."""
    _menu_cache.clear()


class SwiggyUnavailableError(Exception):
    """Raised after all retries exhausted — triggers swiggy_down template."""


class SwiggyReadClient:
    """
    High-level wrapper around SwiggyApiClient for read-only Swiggy tools.

    Adds:
    - Automatic 3× retry with exponential backoff on 5xx / timeout
    - Convenience methods matching architecture tool names
    - COD coupon filtering (fetch_food_coupons)
    - address_id auto-resolution guard (search_restaurants)
    """

    def __init__(
        self,
        settings: Settings | None = None,
        api: SwiggyApiClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._api = api or SwiggyApiClient(
            settings=self.settings,
            auth=SwiggyAuthService(self.settings),
        )

    # ── Injectable override for tests ─────────────────────────────────────────
    # Maps tool_name → async callable(arguments) → Any
    _tool_overrides: dict[str, Any] = {}

    def set_tool_override(self, tool_name: str, fn: Any) -> None:
        """Replace a specific tool call with a mock (for tests)."""
        self._tool_overrides[tool_name] = fn

    def clear_overrides(self) -> None:
        self._tool_overrides.clear()

    # ── Read tool wrappers ─────────────────────────────────────────────────────

    async def get_addresses(self) -> list[dict]:
        """
        Return user's saved Swiggy delivery addresses.

        Parses Swiggy's MCP text blob into structured dicts:
            [{addressId, label, address, chip}, ...]
        where chip is the quick-reply string shown to the user.
        """
        result = await self._call("get_addresses", {}, structured=True)
        if isinstance(result, dict) and isinstance(result.get("addresses"), list):
            return parse_addresses_structured(result)
        # Fallback: older text-only responses
        if isinstance(result, list):
            if result and isinstance(result[0], dict) and result[0].get("type") == "text":
                return parse_addresses(result)
            return result
        return []

    async def search_restaurants(
        self,
        query: str,
        address_id: str,
    ) -> list[dict]:
        """
        Search restaurants by query + addressId.

        architecture §2: addressId is REQUIRED — assert non-null.
        Returns list of structured restaurant dicts parsed from MCP text content.
        """
        if not address_id:
            raise ValueError(
                "address_id is required for search_restaurants. "
                "Call get_addresses() first."
            )
        result = await self._call(
            "search_restaurants",
            {"query": query, "addressId": address_id},
            structured=True,
        )
        if isinstance(result, dict):
            return parse_restaurants_structured(result)
        # Fallback: text-only responses
        if isinstance(result, list):
            if result and isinstance(result[0], dict) and result[0].get("type") == "text":
                return parse_restaurants(result)
            return result
        return []

    async def get_restaurant_menu(self, restaurant_id: str, address_id: str | None = None) -> dict:
        """Full menu for a restaurant — items include isVeg, price, name, image.

        Swiggy's MCP requires addressId here too; without it the call returns
        "addressId is required" as a text error.

        Cached for _MENU_CACHE_TTL seconds per (restaurant_id, address_id) —
        refines and "more from here" turns inside the TTL skip the network
        entirely. Menu data is effectively static within a session.
        """
        cache_key = (restaurant_id, address_id or "")
        now = asyncio.get_event_loop().time()
        cached = _menu_cache.get(cache_key)
        if cached and (now - cached[0]) < _MENU_CACHE_TTL:
            return cached[1]

        args: dict[str, Any] = {"restaurantId": restaurant_id}
        if address_id:
            args["addressId"] = address_id
        result = await self._call("get_restaurant_menu", args, structured=True)
        if isinstance(result, dict) and "categories" in result:
            parsed = parse_menu_structured(result)
        elif isinstance(result, list):
            parsed = parse_menu(result)  # fallback: text-only response
        elif isinstance(result, dict):
            parsed = result
        else:
            parsed = {"items": []}

        # Don't cache empty/error results — let the next call retry.
        if parsed.get("items"):
            _menu_cache[cache_key] = (now, parsed)
        return parsed

    async def search_menu(
        self,
        query: str,
        address_id: str,
        veg_only: bool = False,
        offset: int | None = None,
    ) -> dict:
        """Dish search across nearby restaurants — one call, Swiggy-ranked.

        Returns {"items": [dish dicts], "has_more": bool, "next_offset": int|None}.
        Dish dicts are card-ready: id, itemId, name, price, veg, restaurant,
        restaurantId, imageUrl, dishRating, inStock.
        """
        args: dict[str, Any] = {"query": query, "addressId": address_id}
        if veg_only:
            args["vegFilter"] = 1
        if offset:
            args["offset"] = offset
        result = await self._call("search_menu", args, structured=True)
        raw = result.get("items", []) if isinstance(result, dict) else []
        items = [d for d in (_dish_from_search_menu(r) for r in raw if isinstance(r, dict)) if d]
        has_more = bool(result.get("hasMore")) if isinstance(result, dict) else False
        next_offset = result.get("nextOffset") if isinstance(result, dict) else None
        return {"items": items, "has_more": has_more, "next_offset": next_offset}

    async def get_food_cart(self, address_id: str, restaurant_name: str | None = None) -> dict:
        """The user's live Swiggy cart (structuredContent). addressId is required."""
        args: dict[str, Any] = {"addressId": address_id}
        if restaurant_name:
            args["restaurantName"] = restaurant_name
        result = await self._call("get_food_cart", args, structured=True)
        return result if isinstance(result, dict) else {}

    async def fetch_food_coupons(self, restaurant_id: str, address_id: str) -> list[dict]:
        """
        List available coupons — filters out non-COD coupons.

        architecture §2: COD only in v1. Filter coupons requiring online payment.
        Swiggy groups coupons as coupon_sections[].coupons[].
        """
        result = await self._call(
            "fetch_food_coupons", {"restaurantId": restaurant_id, "addressId": address_id},
            structured=True,
        )
        raw: list[dict] = []
        if isinstance(result, dict):
            for section in result.get("coupon_sections") or []:
                if isinstance(section, dict):
                    raw.extend(c for c in section.get("coupons") or [] if isinstance(c, dict))
            raw.extend(c for c in result.get("coupons") or [] if isinstance(c, dict))
        elif isinstance(result, list):
            raw = [c for c in result if isinstance(c, dict)]

        # Keep only COD-compatible coupons
        return [c for c in raw if _is_cod_compatible(c)]

    async def get_payment_options(self, address_id: str) -> dict:
        """Payment methods Swiggy offers for the current cart (structuredContent)."""
        result = await self._call("get_payment_options", {"addressId": address_id}, structured=True)
        return result if isinstance(result, dict) else {}

    async def track_food_order(self, order_id: str) -> dict:
        """Track order status — read-only. Swiggy: {orders: [...], statusMessage}."""
        result = await self._call("track_food_order", {"orderId": order_id}, structured=True)
        if isinstance(result, dict):
            return result
        return {}

    async def get_food_orders(self, address_id: str, active_only: bool = False) -> list[dict]:
        """Order history (newest first). active_only=True → orders still in progress."""
        args: dict[str, Any] = {"addressId": address_id}
        if active_only:
            args["activeOnly"] = True
        result = await self._call("get_food_orders", args, structured=True)
        if isinstance(result, dict):
            return [o for o in result.get("orders", []) if isinstance(o, dict)]
        return []

    # ── Phase 9 Write Tools ───────────────────────────────────────────────────

    async def update_food_cart(
        self,
        items: list[dict],
        restaurant_id: str,
        address_id: str | None,
        restaurant_name: str | None = None,
    ) -> dict:
        """Make the Swiggy cart exactly `items` (Swiggy replaces the whole cart).

        items: [{"menu_item_id" | "itemId" | "id": str, "quantity": int}, ...]
        To remove a dish, send the basket without it — Swiggy rejects
        quantity 0 with a 500. An empty basket flushes the cart.

        Raises SwiggyApiError when Swiggy rejects the update without flagging
        isError (statusCode != 0, e.g. INVALID_ITEM_IDS_IN_REQUEST).
        """
        cart_items = []
        for it in items:
            item_id = it.get("menu_item_id") or it.get("itemId") or it.get("id")
            qty = int(it.get("quantity", 1))
            if item_id and qty > 0:
                cart_items.append({"menu_item_id": str(item_id), "quantity": qty})
        if not cart_items:
            await self.flush_food_cart()
            return {"statusCode": 0, "data": None}
        args: dict[str, Any] = {"restaurantId": restaurant_id, "cartItems": cart_items}
        if address_id:
            args["addressId"] = address_id
        if restaurant_name:
            args["restaurantName"] = restaurant_name
        result = await self._call("update_food_cart", args, structured=True)
        result = result if isinstance(result, dict) else {}
        if result.get("statusCode") not in (None, 0) or result.get("errorCodes"):
            raise SwiggyApiError(
                "Swiggy rejected the cart update: "
                f"{result.get('titleMessage') or result.get('statusMessage') or 'unknown reason'}",
                status_code=422,
            )
        return result

    async def flush_food_cart(self) -> dict:
        """Clear the cart completely."""
        return await self._call("flush_food_cart", {})

    async def apply_food_coupon(self, coupon_code: str, address_id: str) -> dict:
        """Apply a coupon to the current cart."""
        return await self._call(
            "apply_food_coupon", {"couponCode": coupon_code, "addressId": address_id},
            structured=True,
        )

    # ── Retry core ─────────────────────────────────────────────────────────────

    async def _call(
        self, tool_name: str, arguments: dict[str, Any], structured: bool = False
    ) -> Any:
        """
        Call a Swiggy tool with 3× exponential backoff retry on 5xx / timeout.

        Test overrides are subject to the same retry logic — they can raise
        SwiggyApiError / ConnectionError to simulate transient failures.

        Auth failures (ReauthRequired / SwiggyAuthError) are never retried —
        they propagate so the API layer can answer 401 reauth_required.

        Raises:
            SwiggyUnavailableError: After all retries exhausted.
        """
        last_error: Exception | None = None
        for attempt, backoff in enumerate((*_RETRY_BACKOFF, None), start=1):
            try:
                start = asyncio.get_event_loop().time()

                # Override path (test injection) — same retry semantics
                if tool_name in self._tool_overrides:
                    result = await self._tool_overrides[tool_name](arguments)
                elif structured:
                    result = await self._api.call_tool_structured(tool_name, arguments)
                else:
                    result = await self._api.call_tool(tool_name, arguments)

                elapsed_ms = int((asyncio.get_event_loop().time() - start) * 1000)
                log.info(
                    "swiggy_tool_ok",
                    tool=tool_name,
                    attempt=attempt,
                    latency_ms=elapsed_ms,
                )
                return result

            except (ReauthRequired, SwiggyAuthError):
                raise

            except SwiggyApiError as exc:
                last_error = exc
                status = getattr(exc, "status_code", None)
                is_retryable = status is None or status >= 500

                log.warning(
                    "swiggy_tool_error",
                    tool=tool_name,
                    attempt=attempt,
                    status_code=status,
                    error=str(exc),
                    retrying=is_retryable and backoff is not None,
                )

                if not is_retryable:
                    # 4xx — don't retry, surface immediately
                    raise SwiggyUnavailableError(
                        f"Swiggy {tool_name} failed (non-retryable): {exc}"
                    ) from exc

                if backoff is not None:
                    await asyncio.sleep(backoff)

            except Exception as exc:
                # Transport errors (timeout, connection refused, etc.)
                last_error = exc
                log.warning(
                    "swiggy_transport_error",
                    tool=tool_name,
                    attempt=attempt,
                    error=str(exc),
                    retrying=backoff is not None,
                )
                if backoff is not None:
                    await asyncio.sleep(backoff)

        raise SwiggyUnavailableError(
            f"Swiggy {tool_name} unavailable after {_RETRY_COUNT} attempts: {last_error}"
        ) from last_error


# ── search_menu helpers ────────────────────────────────────────────────────────

def _dish_from_search_menu(r: dict) -> dict | None:
    """Map one search_menu structuredContent item to our dish-card shape."""
    item_id = str(r.get("menu_item_id") or r.get("id") or "").strip()
    if not item_id:
        return None
    if str(r.get("inStock", 1)) in ("0", "False", "false"):
        return None
    try:
        price = int(float(r.get("price") or 0))
    except (TypeError, ValueError):
        price = 0
    try:
        dish_rating = float(r["rating"]) if r.get("rating") not in (None, "") else None
    except (TypeError, ValueError):
        dish_rating = None
    return {
        "id": item_id,
        "itemId": item_id,
        "name": str(r.get("name") or "").strip(),
        "price": price,
        "veg": bool(r.get("isVeg")),
        "restaurant": str(r.get("restaurant_name") or "").strip(),
        "restaurantId": str(r.get("restaurant_id") or "").strip(),
        "imageUrl": r.get("imageUrl"),
        "dishRating": dish_rating,
        "hasAddons": bool(r.get("hasAddons")),
        "bestseller": False,
    }


# ── Coupon helpers ─────────────────────────────────────────────────────────────

def _is_cod_compatible(coupon: dict) -> bool:
    """Return True if coupon works with Cash-on-Delivery."""
    # Common field names in Swiggy API responses
    payment_modes = coupon.get("paymentModes") or coupon.get("payment_modes") or []
    if payment_modes:
        modes_lower = [str(m).lower() for m in payment_modes]
        # If online-only is explicitly required, filter out
        if any(m in ("online", "card", "upi", "net_banking") for m in modes_lower):
            if "cod" not in modes_lower and "cash" not in modes_lower:
                return False
    # No restriction or COD explicitly listed → compatible
    return True
