import pytest
from harness.budget import Budget
from harness.models import estimate_cost, resolve_model


def test_budget_stops_new_runs_once_reached():
    b = Budget(1.0)
    assert b.can_start("a")
    b.add(0.6)
    assert b.can_start("b")
    b.add(0.5)
    assert not b.can_start("c")
    assert b.refused == ["c"] and b.remaining() == 0.0


def test_unlimited_budget_and_estimates():
    b = Budget(None)
    b.add(100.0, estimated=True)
    assert b.can_start() and b.estimated


def test_model_aliases_resolve_in_one_place():
    assert resolve_model("haiku") == "claude-haiku-5-5"
    assert resolve_model("claude-sonnet-5-5") == "claude-sonnet-5-5"
    with pytest.raises(ValueError):
        resolve_model("gpt")


def test_cost_estimate_uses_the_price_table():
    usd = estimate_cost("claude-haiku-5-5", {"input_tokens": 1_000_000, "output_tokens": 0})
    assert usd == pytest.approx(1.0)
    assert estimate_cost("unknown", {"input_tokens": 5}) is None
