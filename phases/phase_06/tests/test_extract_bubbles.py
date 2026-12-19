"""Replies are read whether the model sends a list, one bubble, or a wrapper."""

import pytest

from phases.phase_06.agents.persona import _extract_bubbles

B = '{"text": "sweet tooth? 🍯", "quick_replies": ["More sweets"]}'


@pytest.mark.parametrize("raw", [f"[{B}]", B, f'{{"bubbles": [{B}]}}', f"here you go: [{B}]"])
def test_bubble_shapes(raw):
    assert [b["text"] for b in _extract_bubbles(raw)] == ["sweet tooth? 🍯"]


@pytest.mark.parametrize("raw", ["{}", '{"error": "x"}', "nope", "3"])
def test_unusable_replies(raw):
    assert _extract_bubbles(raw) == []
