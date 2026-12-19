"""Placing an order only reports success when Swiggy really created one."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from phases.phase_13.routes import place_order as po


class FakeRead:
    def __init__(self, live_items, active_before=(), active_after=()):
        self.live_items = live_items
        self.active = [list(active_before), list(active_after)]
        self.calls: list = []

    async def flush_food_cart(self):
        self.calls.append("flush")

    async def update_food_cart(self, items, restaurant_id, address_id, restaurant_name=None):
        self.calls.append(("update", items, restaurant_id))

    async def get_food_cart(self, address_id, restaurant_name=None):
        if self.live_items is None:
            return {"statusCode": 0, "data": None}
        return {"data": {"cartItems": self.live_items, "restaurantId": "r1",
                         "restaurantName": "Chhabra's", "bill": {"toPay": 248}}}

    async def get_food_orders(self, address_id, active_only=False):
        return self.active.pop(0) if self.active else []

    async def get_payment_options(self, address_id):
        return self.options

    options: dict = {}


class FakeApi:
    def __init__(self, result=None, exc=None):
        self.result, self.exc, self.calls = result, exc, 0

    async def place_food_order(self, address_id, payment_method="Cash", upi_qr=False):
        self.calls += 1
        assert (payment_method, upi_qr) in (("Cash", False), ("UPI", True)) and address_id == "addr1"
        if self.exc:
            raise self.exc
        return self.result


@pytest.fixture(autouse=True)
def wiring(monkeypatch):
    po._place_locks.clear()
    po._hold_until.clear()
    po._recorded_orders.clear()
    monkeypatch.setattr(po, "get_session", lambda sid: SimpleNamespace(address_id="addr1"))
    recorded: list = []
    from phases.phase_00.services import memory
    monkeypatch.setattr(memory, "record_order", lambda **kw: recorded.append(kw))
    yield recorded


def _install(monkeypatch, read, api):
    monkeypatch.setattr(po, "SwiggyReadClient", lambda: read)
    monkeypatch.setattr(po, "SwiggyApiClient", lambda: api)


def _req(**kw):
    base = dict(session_id="s1", confirmed=True, restaurant_id="r1", restaurant_name="Chhabra's",
                items=[po.ClientCartItem(id="111", name="Paneer", price=248, quantity=1)])
    return po.PlaceOrderRequest(**{**base, **kw})


LIVE = [{"menu_item_id": "111", "name": "Paneer", "price": 248, "quantity": 1}]


@pytest.mark.asyncio
async def test_success_requires_order_id(monkeypatch, wiring):
    read, api = FakeRead(LIVE), FakeApi({"orderId": "50999"})
    _install(monkeypatch, read, api)
    out = await po.place_order(_req())
    assert out["ok"] and out["order_id"] == "50999"
    assert read.calls[0] == "flush" and read.calls[1][1] == [{"menu_item_id": "111", "quantity": 1}]
    assert len(wiring) == 1  # memory recorded only on real success


@pytest.mark.asyncio
async def test_no_order_id_is_checked_five_times_not_reported_as_placed(monkeypatch, wiring):
    read, api = FakeRead(LIVE), FakeApi({"statusMessage": "something odd"})
    _install(monkeypatch, read, api)
    out = await po.place_order(_req())
    assert out["status"] == "checking" and out["ok"] is False and "order_id" not in out
    assert out["max_checks"] == 5
    assert 55_000 <= out["first_check_ms"] + 4 * out["every_ms"] <= 65_000  # about a minute
    for _ in range(5):
        assert (await po.check_order(po.CheckRequest(token=out["token"])))["status"] == "pending"
    assert wiring == []
    with pytest.raises(HTTPException) as e:  # a quick retry can't create a duplicate
        await po.place_order(_req())
    assert e.value.status_code == 409 and api.calls == 1
    await po.place_order(_req(checked_app=True))  # user looked in the Swiggy app
    assert api.calls == 2


@pytest.mark.asyncio
async def test_check_finds_the_new_order_once(monkeypatch, wiring):
    after = [{"orderId": "777", "restaurantId": "r1", "restaurantName": "Chhabra's", "orderStatus": "Confirmed"}]
    read = FakeRead(LIVE, active_after=after)
    _install(monkeypatch, read, FakeApi({}))
    token = po.CheckRequest(token=(await po.place_order(_req()))["token"])
    out = await po.check_order(token)
    assert out["status"] == "placed" and out["order_id"] == "777" and out["total"] == 248
    read.active = [after]
    await po.check_order(token)
    assert len(wiring) == 1 and po._hold_until == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [
    {"orderId": "777", "restaurantId": "r9", "restaurantName": "Elsewhere"},
    {"orderId": "777", "restaurantId": "r1", "restaurantName": "Chhabra's", "orderStatus": "PENDING_PAYMENT"},
])
async def test_check_ignores_unrelated_and_unpaid_orders(monkeypatch, other):
    _install(monkeypatch, FakeRead(LIVE, active_after=[other]), FakeApi({}))
    token = (await po.place_order(_req()))["token"]
    assert (await po.check_order(po.CheckRequest(token=token)))["status"] == "pending"


@pytest.mark.asyncio
async def test_cart_mismatch_never_places(monkeypatch):
    wrong = [{"menu_item_id": "999", "name": "Other", "price": 100, "quantity": 2}]
    read, api = FakeRead(wrong), FakeApi({"orderId": "1"})
    _install(monkeypatch, read, api)
    with pytest.raises(HTTPException) as e:
        await po.place_order(_req())
    assert e.value.status_code == 409 and api.calls == 0


@pytest.mark.asyncio
async def test_empty_swiggy_cart_never_places(monkeypatch):
    read, api = FakeRead(None), FakeApi({"orderId": "1"})
    _install(monkeypatch, read, api)
    with pytest.raises(HTTPException):
        await po.place_order(_req())
    assert api.calls == 0


@pytest.mark.asyncio
async def test_existing_active_order_from_same_restaurant_blocks(monkeypatch):
    active = [{"orderId": "5", "restaurantId": "r1", "restaurantName": "Chhabra's"}]
    read, api = FakeRead(LIVE, active_before=active), FakeApi({"orderId": "6"})
    _install(monkeypatch, read, api)
    with pytest.raises(HTTPException) as e:
        await po.place_order(_req())
    assert e.value.status_code == 409 and api.calls == 0


@pytest.mark.asyncio
async def test_double_click_rejected_while_placing(monkeypatch):
    read, api = FakeRead(LIVE), FakeApi({"orderId": "1"})
    _install(monkeypatch, read, api)
    lock = po._place_locks.setdefault("s1", po.asyncio.Lock())
    await lock.acquire()
    try:
        with pytest.raises(HTTPException) as e:
            await po.place_order(_req())
        assert e.value.status_code == 409 and api.calls == 0
    finally:
        lock.release()


def test_real_swiggy_cart_shape_parses_full_bill():
    # Shape captured from a live get_food_cart (personal details replaced).
    raw = {"statusCode": 0, "statusMessage": "done", "data": {
        "cart_id": 1, "result": "success",
        "restaurant": {"name": "Chhabra's Pure Veg", "deliverySubtitle": "10-15 mins to Someone: Somewhere"},
        "items": [{"menu_item_id": 168702323, "name": "Dal Makhani With Jeera Rice", "quantity": 1,
                   "is_veg": "1", "subtotal": 220, "total": 220, "final_price": 220, "in_stock": 1}],
        "item_count": 1,
        "pricing": {"item_total": 220, "delivery_charge": 0, "delivery_charge_strikeoff": 31,
                    "taxes_and_charges": 49.98, "to_pay": 470},
    }}
    s = po._extract_cart_summary(raw)
    assert s["items"] == [{"id": "168702323", "name": "Dal Makhani With Jeera Rice", "price": 220.0,
                           "quantity": 1, "veg": True, "image": None}]
    assert s["total"] == 470 and s["subtotal"] == 220 and s["taxes"] == 49.98
    assert s["other_charges"] == 200.02  # charged but not itemised — must be visible
    assert s["restaurant"]["name"] == "Chhabra's Pure Veg" and s["restaurant"]["eta"] == "10-15"


def test_quantity_two_uses_unit_price_not_line_total():
    # Live shape: final_price/total are the line total for qty 2.
    raw = {"data": {"items": [{"menu_item_id": 177379645, "name": "Chicken Biryani Bowl", "quantity": 2,
                               "subtotal": 658, "total": 658, "final_price": 658}],
                    "pricing": {"item_total": 658, "delivery_charge": 0, "taxes_and_charges": 50.88,
                                "to_pay": 909}}}
    s = po._extract_cart_summary(raw)
    assert s["items"][0]["price"] == 329 and s["items"][0]["quantity"] == 2
    assert s["subtotal"] == 658 and s["total"] == 909


@pytest.mark.asyncio
async def test_status_reads_swiggy_orders_list(monkeypatch):
    class _R:
        async def track_food_order(self, order_id):
            return {"orders": [{"orderId": "123", "orderStatus": "Picked up"}],
                    "statusMessage": "Tracking information retrieved successfully"}

    monkeypatch.setattr(po, "SwiggyReadClient", lambda: _R())
    out = await po.order_status("123")
    assert out["status"] == "Picked up"

    class _Empty:
        async def track_food_order(self, order_id):
            return {"orders": [], "statusMessage": "No tracking information found"}

    monkeypatch.setattr(po, "SwiggyReadClient", lambda: _Empty())
    out = await po.order_status("123")
    assert out["status"] == "" and out["message"].startswith("No tracking")


@pytest.mark.asyncio
async def test_review_disables_placing_when_swiggy_cart_unconfirmed(monkeypatch):
    read = FakeRead(None)
    _install(monkeypatch, read, FakeApi())
    req = po.ReviewRequest(session_id="s1", restaurant_id="r1", restaurant_name="Chhabra's",
                           items=[po.ClientCartItem(id="111", name="Paneer", price=248)])
    out = await po.order_review(req)
    assert out["can_place_order"] is False and out["issues"]
    assert out["_source"] == "client-fallback"


@pytest.mark.asyncio
async def test_review_uses_live_cart_when_it_matches(monkeypatch):
    read = FakeRead(LIVE)
    _install(monkeypatch, read, FakeApi())
    req = po.ReviewRequest(session_id="s1", restaurant_id="r1", restaurant_name="Chhabra's",
                           items=[po.ClientCartItem(id="111", name="Paneer", price=248)])
    out = await po.order_review(req)
    assert out["issues"] == [] and out["total"] == 248 and "_source" not in out


@pytest.mark.asyncio
async def test_refresh_does_not_lift_the_hold_and_tokens_are_personal(monkeypatch):
    from phases.phase_00.services.identity import current_uid_var

    api = FakeApi({"statusMessage": "something odd"})
    _install(monkeypatch, FakeRead(LIVE), api)
    tok = current_uid_var.set("u_alice")
    try:
        out = await po.place_order(_req(session_id="s-before-refresh"))
        with pytest.raises(HTTPException) as e:
            await po.place_order(_req(session_id="s-after-refresh"))
        assert e.value.status_code == 409 and api.calls == 1
    finally:
        current_uid_var.reset(tok)
    tok = current_uid_var.set("u_bob")
    try:
        for bad in (out["token"], "junk", out["token"][:-3] + "abc"):
            with pytest.raises(HTTPException) as e:
                await po.check_order(po.CheckRequest(token=bad))
            assert e.value.status_code == 404
    finally:
        current_uid_var.reset(tok)


UNCLEAR = [
    TimeoutError("read timed out"),
    po.SwiggyApiError("HTTP 503: upstream", status_code=503),
    po.SwiggyApiError("Tool place_food_order failed: API request failed: 500 Internal Server Error", status_code=422),
    po.SwiggyApiError("JSON-RPC error: internal"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", UNCLEAR)
async def test_unclear_failure_is_checked_never_called_not_ordered(monkeypatch, wiring, exc):
    api = FakeApi(exc=exc)
    _install(monkeypatch, FakeRead(LIVE), api)
    assert (await po.place_order(_req()))["status"] == "checking"
    with pytest.raises(HTTPException) as again:  # an immediate retry is held off
        await po.place_order(_req())
    assert again.value.status_code == 409 and api.calls == 1 and wiring == []


@pytest.mark.asyncio
async def test_clear_refusal_says_nothing_ordered_and_allows_retry(monkeypatch):
    api = FakeApi(exc=po.SwiggyApiError("Tool place_food_order failed: Cash is not available", status_code=422))
    _install(monkeypatch, FakeRead(LIVE), api)
    for _ in range(2):
        with pytest.raises(HTTPException) as e:
            await po.place_order(_req())
        assert "nothing was ordered" in e.value.detail and "Cash is not available" in e.value.detail
    assert api.calls == 2


@pytest.mark.asyncio
async def test_expired_login_asks_to_reconnect(monkeypatch):
    _install(monkeypatch, FakeRead(LIVE), FakeApi(exc=po.ReauthRequired("expired")))
    with pytest.raises(po.ReauthRequired):
        await po.place_order(_req())


# ── UPI ──────────────────────────────────────────────────────────────────────

PENDING = {"orderId": "900", "paasId": "pay-1", "transactionId": "t", "bridgeUrl": "https://pay.example/x",
           "status": "PENDING_PAYMENT", "normalizedStatus": "pending", "pollingIntervalInMs": 5000,
           "maxTimeToPollForInMs": 300000, "addressId": "addr1", "cartId": "c1", "lat": 26.8, "lng": 75.8}


class FakeUpi(FakeApi):
    def __init__(self, checks=(), confirm=None, placed=PENDING):
        super().__init__(placed)
        self.checks, self.confirm, self.sent, self.confirmed = list(checks), confirm, [], 0

    async def check_payment_status(self, payment):
        self.sent.append(payment)
        out = self.checks.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    async def confirm_order(self, payment):
        self.confirmed += 1
        if isinstance(self.confirm, Exception):
            raise self.confirm
        return self.confirm


async def _pay(monkeypatch, api):
    _install(monkeypatch, FakeRead(LIVE), api)
    out = await po.place_order(_req(payment_method="UPI"))
    return out, po.CheckRequest(token=out["token"])


@pytest.mark.asyncio
async def test_upi_is_not_placed_until_paid_then_confirmed(monkeypatch, wiring):
    api = FakeUpi([{"status": "pending", "terminal": False}, {"status": "success", "isTerminalSuccess": True}],
                  confirm={"result": "success"})
    out, token = await _pay(monkeypatch, api)
    assert out["status"] == "awaiting_payment" and out["pay_url"] == PENDING["bridgeUrl"] and wiring == []
    assert (await po.check_order(token))["status"] == "pending" and api.confirmed == 0
    done = await po.check_order(token)
    assert done["status"] == "placed" and done["order_id"] == "900" and done["payment"] == "UPI"
    assert api.confirmed == 1 and len(wiring) == 1
    assert api.sent[0] == {k: PENDING[k] for k in ("paasId", "orderId", "addressId", "cartId", "lat", "lng")}


@pytest.mark.asyncio
async def test_upi_already_confirmed_by_swiggy_is_not_confirmed_again(monkeypatch):
    api = FakeUpi([{"status": "paid", "isTerminalSuccess": True, "confirmed": True}])
    _, token = await _pay(monkeypatch, api)
    assert (await po.check_order(token))["status"] == "placed" and api.confirmed == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "cart_changed", "refund-initiated"])
async def test_upi_failure_never_confirms_and_allows_retry(monkeypatch, wiring, status):
    api = FakeUpi([{"status": status, "terminal": True}])
    _, token = await _pay(monkeypatch, api)
    out = await po.check_order(token)
    assert out["status"] == "not_placed" and out["message"] and api.confirmed == 0 and wiring == []
    assert po._hold_until == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [TimeoutError(), {"result": "pending"}])
async def test_paid_but_unconfirmed_keeps_checking(monkeypatch, wiring, confirm):
    api = FakeUpi([{"status": "success", "isTerminalSuccess": True}], confirm=confirm)
    _, token = await _pay(monkeypatch, api)
    assert await po.check_order(token) == {"status": "pending", "paid": True} and wiring == []


@pytest.mark.asyncio
@pytest.mark.parametrize("seen,confirm,expected", [
    ({"status": "pending"}, {"result": "failed"}, "not_placed"),   # never paid
    ({"status": "pending"}, {"result": "success"}, "placed"),      # paid at the last second
    ({"status": "pending"}, {"result": "pending"}, "unknown"),
    (TimeoutError(), TimeoutError(), "unknown"),
    ({"status": "success", "isTerminalSuccess": True}, {"result": "failed"}, "unknown"),  # paid, no order
])
async def test_upi_window_over_is_finalised(monkeypatch, seen, confirm, expected):
    api = FakeUpi([seen], confirm=confirm)
    _, token = await _pay(monkeypatch, api)
    real = po.time.time
    monkeypatch.setattr(po.time, "time", lambda: real() + 301)
    out = await po.check_order(token)
    assert out["status"] == expected and api.confirmed == 1
    if expected == "unknown":
        assert "don't pay again" in out["message"]


@pytest.mark.asyncio
async def test_upi_reply_without_a_payment_page_is_checked_not_trusted(monkeypatch):
    api = FakeUpi(placed={**PENDING, "bridgeUrl": "javascript:alert(1)"})
    out, _ = await _pay(monkeypatch, api)
    assert out["status"] == "checking" and "pay_url" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected", [
    ({"platforms": {"desktop": {"methods": [{"id": "PayWithQR", "kind": "qr"}]}}}, {"cod": None, "upi": True}),
    ({"cod": {"available": True, "id": "Cash"}}, {"cod": True, "upi": False}),
    ({"cod": {"available": False}}, {"cod": False, "upi": False}),
    ({}, {"cod": None, "upi": False}),
])
async def test_review_lists_what_swiggy_offers(monkeypatch, raw, expected):
    read = FakeRead(LIVE)
    read.options = raw
    _install(monkeypatch, read, FakeApi())
    out = await po.order_review(po.ReviewRequest(session_id="s1", restaurant_id="r1", items=_req().items))
    assert out["payment_options"] == expected
