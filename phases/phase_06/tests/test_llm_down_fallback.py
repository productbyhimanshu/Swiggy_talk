"""With the AI down, requests still get sensible searches."""

import pytest

from phases.phase_01.models.intent import UserIntent
from phases.phase_03.agents.intent_parser import basic_intent
from phases.phase_06.agents.intent_expander import _fallback


def terms(q, **kw):
    return _fallback(UserIntent(search_query=q, **kw)).search_terms


@pytest.mark.parametrize("query,expected", [
    ("Sweet", "gulab jamun"), ("Savoury", "samosa"), ("Coffee + something", "coffee"),
    ("something spicy under ₹300", "chilli chicken"), ("healthy & high protein", "salad"),
    ("comfort food, raining outside", "dal makhani"), ("something fast, 25 mins max", "roll"),
    ("dinner for two", "butter chicken"), ("Something filling", "thali"), ("rasgulla", "rasgulla"),
    ("Surprise me", "biryani"), ("veg food", "biryani"),
])
def test_chips_and_unknown_dishes(query, expected):
    assert terms(query)[0] == expected


def test_sweet_never_means_biryani_and_veg_drops_meat():
    assert not {"biryani", "thali", "chinese"} & set(terms("sweet"))
    assert terms("spicy", veg_nonveg="veg") == ["chilli paneer", "schezwan noodles", "kolhapuri"]


@pytest.mark.parametrize("msg,budget,diet", [
    ("butter chicken under ₹300", 300, None), ("veg thali below rs 250", 250, "veg"),
    ("non-veg biryani", None, "nonveg"), ("pizza max 500", 500, None),
    ("dinner for 2", None, None), ("something fast, 25 mins max", None, None),
])
def test_budget_and_diet_survive(msg, budget, diet):
    got = basic_intent(msg)
    assert (got.budget_max, got.veg_nonveg, got.search_query) == (budget, diet, msg)
