"""Bhook can't order on a timer, so the chat must not promise that it will."""

from datetime import timedelta

from phases.phase_00.clock import local_now
from phases.phase_01.models.intent import UserIntent
from phases.phase_01.models.state import ConversationState
from phases.phase_06.handlers import schedule_handler as sh


def test_schedule_flow_tells_the_user_to_place_the_order_themselves():
    state = ConversationState(session_id="sched")
    intent = UserIntent(timing=(local_now() + timedelta(hours=3)).strftime("%H:%M"))
    said = sh.propose_schedule_after_search(intent, state)
    said += sh.handle_schedule("later", intent, state)
    confirmed = sh.handle_schedule("Confirm schedule", intent, state)
    text = " ".join(b["text"] for b in said + confirmed).lower()
    assert "i'll place" not in text and "locked in" not in text and "i'd fire" not in text
    assert "come back at" in text and "nothing is ordered until you tap place order" in text
