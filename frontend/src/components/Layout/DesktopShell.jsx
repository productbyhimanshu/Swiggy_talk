import { useRef, useEffect, useState } from "react";
import { useChat } from "../../hooks/useChat";
import { useCart } from "../../hooks/useCart";
import { useAddress } from "../../hooks/useAddress";
import { SEED_CHIPS, COMPOSER_SEEDS } from "../../data/seed.js";
import { Pin, Refresh } from "../../icons/index.jsx";
import MessageBubble from "../Chat/MessageBubble";
import TypingIndicator from "../Chat/TypingIndicator";
import EmptyHello from "../Chat/EmptyHello";
import Composer from "../Chat/Composer";
import AddressSheet from "../Chat/AddressSheet";
import SwitchSheet from "../Chat/SwitchSheet";
import DishCardList from "../Recommendations/DishCardList";
import DesktopCart from "../Cart/DesktopCart";
import ReviewSheet from "../Cart/ReviewSheet";
import OrderStatus from "../Cart/OrderStatus";
import PendingOrder from "../Cart/PendingOrder";
import { usePendingOrder } from "../../hooks/usePendingOrder";
import { apiFetch } from "../../api/fetch";

export default function DesktopShell({ shape = "rounded", layout = "carousel", density = "default" }) {
  const chat      = useChat();
  const cartState = useCart(chat.sessionId);
  const addr      = useAddress(chat.sessionId);
  const [input, setInput]       = useState("");
  const [reviewOpen, setReview] = useState(false);
  const [placed, setPlaced]     = useState(null);
  const [checkedApp, setCheckedApp] = useState(false);
  const order = usePendingOrder();
  const streamRef = useRef();

  const isEmpty  = chat.messages.length === 0;
  const lastAiId = [...chat.messages].reverse().find((m) => m.type === "ai")?.id;

  useEffect(() => {
    const el = streamRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chat.messages, chat.isTyping]);

  function handlePlaced(data) {
    order.clear();
    setPlaced(data);
    setReview(false);
    cartState.clearCart();
  }

  function handleSend() {
    const text = input.trim();
    if (!text) return;
    setInput("");
    chat.sendMessage(text);
  }

  function handleAdd(dish) {
    const added = cartState.addToCart(dish);
    if (added) {
      apiFetch("/api/set-restaurant", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: chat.sessionId,
          restaurant_id: dish.restaurantId || dish.id,
          restaurant_name: dish.restaurant || dish.name,
        }),
      }).catch(() => {});
      chat.sendMessage(`add ${dish.name.toLowerCase()}`, { auto: true });
    }
  }

  function handleResuggest() {
    chat.sendMessage("re-suggest");
  }

  function handleReset() {
    chat.reset();
    cartState.clearCart();
    addr.resetFetch();
  }

  const addressLabel = addr.selected?.chip || addr.selected?.label;
  const addressSub   = addr.selected?.address || "tap to set location";

  return (
    <div className="desktop-shell">
      {/* Rail */}
      <div className="ds-rail">
        <div className="brand">
          <div className="crest">B</div>
          <div>
            <div className="name">bhook</div>
            <div className="tag">talk yourself fed</div>
          </div>
        </div>

        {/* Address card — clickable */}
        <button className="rail-card rail-addr-btn" onClick={addr.open}>
          <div className="rail-card-label"><Pin /> delivering to</div>
          <div className="rail-card-title">
            {addressLabel || <span style={{ color: "var(--mute)", fontWeight: 500 }}>Set address</span>}
          </div>
          <div className="rail-card-sub" title={addr.selected?.address || ""}>
            {addr.selected
              ? addr.selected.address.length > 48
                ? addr.selected.address.slice(0, 48) + "…"
                : addr.selected.address
              : "tap to set location"}
          </div>
          <span className="rail-link">
            {addr.selected ? "change address →" : "pick address →"}
          </span>
        </button>

        <div className="sec-label">try one of these</div>
        <div className="seed-chips">
          {SEED_CHIPS.map((c, i) => (
            <button key={i} className="seed-chip" onClick={() => chat.sendMessage(c.text)}>
              <span className="em">{c.emoji}</span>
              {c.text}
            </button>
          ))}
        </div>

        <div className="rail-foot">
          <div className="session-line">
            <span className="dot live" />
            <span>session active · 30 min before refresh</span>
          </div>
          <button className="new-chat" onClick={handleReset}>
            <Refresh /> start a new chat
          </button>
          <button
            className="new-chat"
            onClick={async () => {
              try { await apiFetch("/auth/logout", { method: "POST" }); } catch {}
              window.location.reload();
            }}
            style={{ marginTop: 6, opacity: 0.7 }}
          >
            Log out
          </button>
        </div>
      </div>

      {/* Chat pane */}
      <div
        className="ds-chat"
        data-shape={shape}
        data-layout={layout}
        data-density={density !== "default" ? density : undefined}
      >
        <div className="ds-bar">
          <div className="title">bhook</div>
          <div className="subtitle">talk yourself fed</div>
          <div className="tag"><span className="live" />online</div>
        </div>
        <div className="stream" ref={streamRef}>
          {isEmpty && <EmptyHello chips={null} onChip={(text) => chat.sendMessage(text)} />}
          {chat.messages.map((msg) => {
            if (msg.type === "cards") {
              return (
                <DishCardList
                  key={msg.id}
                  dishes={msg.dishes}
                  cart={cartState.cart}
                  lockedRestaurant={cartState.cartRest}
                  onAdd={handleAdd}
                  onInc={cartState.incCart}
                  onDec={cartState.decCart}
                  onResuggest={msg.refine ? handleResuggest : null}
                />
              );
            }
            return (
              <MessageBubble
                key={msg.id}
                message={msg}
                isLastAi={msg.id === lastAiId}
                onQuickReply={(label) => {
                  chat.markQRConsumed(msg.id);
                  chat.sendMessage(label);
                }}
                onQRConsumed={chat.markQRConsumed}
              />
            );
          })}
          {chat.isTyping && <TypingIndicator />}
        </div>
        <Composer
          value={input}
          onChange={setInput}
          onSend={handleSend}
          disabled={chat.isTyping}
          seeds={isEmpty ? COMPOSER_SEEDS : null}
          onSeed={(text) => chat.sendMessage(text)}
        />
      </div>

      {/* Cart sidebar */}
      <DesktopCart
        cart={cartState.cart}
        restaurant={cartState.cartRest}
        incCart={cartState.incCart}
        decCart={cartState.decCart}
        onReview={() => { setCheckedApp(false); setReview(true); }}
      />

      <ReviewSheet
        open={reviewOpen}
        onClose={() => setReview(false)}
        sessionId={chat.sessionId}
        cart={cartState.cart}
        restaurant={cartState.cartRest}
        checkedApp={checkedApp}
        onPlaced={handlePlaced}
        onPending={(data) => { order.start(data); setReview(false); }}
      />

      <PendingOrder
        pending={order.pending}
        onPlaced={handlePlaced}
        onDismiss={order.clear}
        onRetry={(checked) => {
          order.clear();
          setCheckedApp(checked);
          if (cartState.cartCount > 0) setReview(true);
        }}
      />

      <OrderStatus
        open={!!placed}
        onClose={() => setPlaced(null)}
        placed={placed}
      />

      {/* Address picker popup — covers entire desktop shell */}
      <AddressSheet {...addr} />

      {cartState.pendingSwitch && (
        <SwitchSheet
          pending={cartState.pendingSwitch.dish}
          current={cartState.cartRest}
          basketCount={cartState.cartCount}
          onConfirm={() => {
            const dish = cartState.pendingSwitch.dish;
            cartState.confirmSwitch();
            chat.sendMessage(`add ${dish.name.toLowerCase()}`, { auto: true });
          }}
          onCancel={cartState.cancelSwitch}
        />
      )}
    </div>
  );
}
