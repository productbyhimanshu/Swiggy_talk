"""Swiggy Food API client — HTTP JSON-RPC tool calls (not MCP protocol)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from phases.phase_00.config import Settings, get_settings
from phases.phase_00.logging_setup import get_logger
from phases.phase_00.services.order_guard import OrderDisabledError, assert_orders_enabled
from phases.phase_00.services.swiggy_auth import ReauthRequired, SwiggyAuthError, SwiggyAuthService

log = get_logger(__name__)

# Tools that mutate cart or place orders — tracked for safety audits
WRITE_TOOLS = frozenset(
    {
        "update_food_cart",
        "flush_food_cart",
        "apply_food_coupon",
        "place_food_order",
        "check_payment_status",  # Swiggy may auto-confirm the order on this call
        "confirm_order",
    }
)

# Blocked in Phase 0 — only callable via guarded place_food_order()
ORDER_TOOL = "place_food_order"


class SwiggyApiError(Exception):
    """Swiggy API or transport failure."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SwiggyApiClient:
    """
    Async HTTP client for Swiggy Food JSON-RPC endpoints.

    Uses POST {SWIGGY_FOOD_URL} with method tools/call per Builders docs.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        auth: SwiggyAuthService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.auth = auth or SwiggyAuthService(self.settings)
        self._request_id = 0

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _require_token(self) -> str:
        token = self.auth.get_access_token()
        if not token:
            # Multi-user: the frontend's fetch wrapper turns this into a
            # "Reconnect Swiggy" banner. The CLI path reads from .env instead.
            raise ReauthRequired(
                "No valid Swiggy token for this user. Sign in via /auth/swiggy/login."
            )
        return token

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """
        Call a Swiggy Food tool via JSON-RPC.

        Returns the `data` field from a successful tool response.
        """
        if name == ORDER_TOOL:
            raise SwiggyApiError(
                f"Direct call_tool('{ORDER_TOOL}') is forbidden. "
                "Use place_food_order() after order gate passes."
            )

        return await self._invoke_tool(name, arguments or {})

    async def call_tool_structured(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Like call_tool, but returns the tool's `structuredContent` JSON when present.

        Swiggy sends every result twice: a human-readable text block (with
        hints aimed at chat clients) and machine-readable `structuredContent`.
        Prefer this for new code — it doesn't break when the text wording changes.
        """
        if name == ORDER_TOOL:
            raise SwiggyApiError(
                f"Direct call_tool_structured('{ORDER_TOOL}') is forbidden. "
                "Use place_food_order() after order gate passes."
            )
        return await self._invoke_tool(name, arguments or {}, structured=True)

    async def place_food_order(
        self,
        address_id: str,
        payment_method: str = "Cash",
        upi_qr: bool = False,
    ) -> Any:
        """Place a real food order (gated by ORDER_ENABLED). Returns structuredContent.

        Swiggy places whatever is in the user's Swiggy cart — callers must
        verify that cart first. Cash on delivery is `paymentMethod="Cash"`.

        UPI is `paymentMethod="UPI"` with upi_qr=True. That order is NOT placed
        yet: Swiggy returns status PENDING_PAYMENT and a `bridgeUrl` page that
        shows a QR on desktop and opens the UPI app on a phone.
        """
        assert_orders_enabled()
        args: dict[str, Any] = {"addressId": address_id, "paymentMethod": payment_method}
        if upi_qr:
            args["generateUPIQR"] = True
        return await self._invoke_tool(ORDER_TOOL, args, structured=True)

    async def check_payment_status(self, payment: dict[str, Any]) -> Any:
        """One status read for a UPI payment: paasId, orderId, addressId, cartId, lat, lng."""
        return await self._invoke_tool("check_payment_status", payment, structured=True)

    async def confirm_order(self, payment: dict[str, Any]) -> Any:
        """Finalise a UPI order (safe to repeat). Food takes everything except paasId.

        Not behind ORDER_ENABLED: someone who has already paid must still get
        their order if ordering is switched off in the meantime.
        """
        args = {k: v for k, v in payment.items() if k != "paasId"}
        return await self._invoke_tool("confirm_order", args, structured=True)

    async def get_addresses(self) -> Any:
        """Convenience wrapper for Phase 0 smoke test."""
        return await self.call_tool("get_addresses", {})

    async def _invoke_tool(
        self, name: str, arguments: dict[str, Any], structured: bool = False
    ) -> Any:
        token = self._require_token()

        payload = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
            "id": self._next_id(),
        }

        # Ensure no extra spaces or formatting in the Bearer string
        token_clean = token.strip()
        headers = {
            "Authorization": f"Bearer {token_clean}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        
        url = self.settings.swiggy_food_url.rstrip("/")
        log.info("swiggy_tool_call", tool=name, write=name in WRITE_TOOLS)

        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(url, json=payload, headers=headers)

        if response.status_code in (401, 419):
            # 401 = token revoked / expired early. 419 = Swiggy session revoked
            # (full re-login needed). Both map to the same frontend state:
            # drop the stored token and prompt the user to reconnect.
            try:
                from phases.phase_00.services.identity import current_uid_var
                from phases.phase_00.services.token_store import get_token_store
                uid = current_uid_var.get()
                if uid:
                    get_token_store().delete(uid)
            except Exception:
                pass
            raise ReauthRequired(
                f"Swiggy returned {response.status_code} — user must re-authenticate."
            )
        if response.status_code >= 400:
            raise SwiggyApiError(
                f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
            )

        body = response.json()

        # JSON-RPC error envelope
        if "error" in body:
            err = body["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise SwiggyApiError(f"JSON-RPC error: {msg}")

        result = body.get("result", body)

        # Tool-level success/data envelope (per Builders docs)
        if isinstance(result, dict):
            if result.get("isError") is True:
                # MCP reports tool failures (validation, rejected orders, empty
                # carts) as a normal result flagged isError. 422 = don't retry.
                blocks = result.get("content") or []
                msg = " ".join(
                    b.get("text", "") for b in blocks if isinstance(b, dict)
                ).strip() or "unknown error"
                raise SwiggyApiError(f"Tool {name} failed: {msg[:500]}", status_code=422)
            if result.get("success") is False:
                error = result.get("error", {})
                msg = (
                    error.get("message", str(error))
                    if isinstance(error, dict)
                    else str(error)
                )
                raise SwiggyApiError(f"Tool {name} failed: {msg}")
            if structured and isinstance(result.get("structuredContent"), dict):
                return result["structuredContent"]
            if "data" in result:
                return result["data"]
            # Some responses nest content in result directly
            if "content" in result:
                return result["content"]

        return result
