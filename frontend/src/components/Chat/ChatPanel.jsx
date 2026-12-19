import { useState, useRef, useEffect } from "react";
import { useChat } from "../../hooks/useChat";
import { useCart } from "../../hooks/useCart";
import { useAddress } from "../../hooks/useAddress";
import { SEED_CHIPS, COMPOSER_SEEDS } from "../../data/seed.js";
import MessageBubble from "./MessageBubble";
import TypingIndicator from "./TypingIndicator";
import EmptyHello from "./EmptyHello";
import AppBar from "./AppBar";
import AddressSheet from "./AddressSheet";
import Composer from "./Composer";
import SwitchSheet from "./SwitchSheet";
import DishCardList from "../Recommendations/DishCardList";
import CartBar from "../Cart/CartBar";
import BasketSheet from "../Cart/BasketSheet";
import ReviewSheet from "../Cart/ReviewSheet";
import OrderStatus from "../Cart/OrderStatus";
import PendingOrder from "../Cart/PendingOrder";
import { usePendingOrder } from "../../hooks/usePendingOrder";
import { apiFetch } from "../../api/fetch";

export default function ChatPanel({ shape = "rounded", layout = "carousel", density = "default" }) {
  const chat      = useChat();
  const cartState = useCart(chat.sessionId);
  const addr      = useAddress(chat.sessionId);
  const [input, setInput]           = useState("");
  const [basketOpen, setBasketOpen] = useState(false);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [placed, setPlaced]         = useState(null);
  const [checkedApp, setCheckedApp] = useState(false);
  const order = usePendingOrder();
  const streamRef = useRef();

  const isEmpty   = chat.messages.length === 0;
  const lastAiId  = [...chat.messages].reverse().find((m) => m.type === "ai")?.id;

  useEffect(() => {
    const el = streamRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chat.messages, chat.isTyping]);

  function handlePlaced(data) {
    order.clear();
    setPlaced(data);
    setReviewOpen(false);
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
      // Track restaurant in backend session so "More from here" works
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

  return (
    <div
      className="screen"
      data-shape={shape}
      data-layout={layout}
      data-density={density !== "default" ? density : undefined}
    >
      <AppBar
        cartCount={cartState.cartCount}
        onCart={() => setBasketOpen(true)}
        address={addr.selected}
        onAddressClick={addr.open}
      />

      <div className="stream" ref={streamRef}>
        {isEmpty && (
          <EmptyHello
            chips={SEED_CHIPS}
            onChip={(text) => { chat.sendMessage(text); }}
          />
        )}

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

      {cartState.cartCount > 0 && !basketOpen && (
        <CartBar
          count={cartState.cartCount}
          total={cartState.cartTotal}
          restaurant={cartState.cartRest}
          onOpen={() => setBasketOpen(true)}
        />
      )}

      <Composer
        value={input}
        onChange={setInput}
        onSend={handleSend}
        disabled={chat.isTyping}
        seeds={isEmpty ? COMPOSER_SEEDS : null}
        onSeed={(text) => { chat.sendMessage(text); }}
      />

      {/* Address picker popup */}
      <AddressSheet {...addr} />

      <BasketSheet
        open={basketOpen}
        onClose={() => setBasketOpen(false)}
        cart={cartState.cart}
        restaurant={cartState.cartRest}
        incCart={cartState.incCart}
        decCart={cartState.decCart}
        onReview={() => { setCheckedApp(false); setReviewOpen(true); }}
      />

      <ReviewSheet
        open={reviewOpen}
        onClose={() => setReviewOpen(false)}
        sessionId={chat.sessionId}
        cart={cartState.cart}
        restaurant={cartState.cartRest}
        checkedApp={checkedApp}
        onPlaced={handlePlaced}
        onPending={(data) => { order.start(data); setReviewOpen(false); }}
      />

      <PendingOrder
        pending={order.pending}
        onPlaced={handlePlaced}
        onDismiss={order.clear}
        onRetry={(checked) => {
          order.clear();
          setCheckedApp(checked);
          if (cartState.cartCount > 0) setReviewOpen(true);
        }}
      />

      <OrderStatus
        open={!!placed}
        onClose={() => setPlaced(null)}
        placed={placed}
      />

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
