"""Model aliases and the price table: the only place either is defined."""

from __future__ import annotations

from dataclasses import dataclass

# Alias -> model id. The ids are what `claude -p --model <alias>` resolved to on 2026-11-14
# (the `model` field of the stream-json init event, Claude Code 2.1.318).
MODELS: dict[str, str] = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
}


def resolve_model(name: str) -> str:
    """An alias (`haiku`) or a full id (`claude-haiku-5-5`) -> the model id."""
    if name in MODELS:
        return MODELS[name]
    if name in MODELS.values():
        return name
    raise ValueError(f"unknown model {name!r}; use one of {sorted(MODELS)} or a full id")


def alias_of(model_id: str) -> str:
    for alias, mid in MODELS.items():
        if mid == model_id:
            return alias
    return model_id


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float


# ASSUMED list prices, used ONLY when a run reports no cost (Claude Code reports
# `total_cost_usd` even on a subscription login, so this is a fallback). Every estimate is
# marked `cost_source: estimated` in run.json and in summary.md. Verify before trusting.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(input=1.0, output=5.0, cache_read=0.10, cache_write=1.25),
    "claude-sonnet-5-5": Price(input=3.0, output=15.0, cache_read=0.30, cache_write=3.75),
    "claude-opus-5-5": Price(input=5.0, output=25.0, cache_read=0.50, cache_write=6.25),
}


def estimate_cost(model_id: str, usage: dict[str, int]) -> float | None:
    price = PRICES.get(model_id)
    if price is None:
        return None
    return (
        usage.get("input_tokens", 0) * price.input
        + usage.get("output_tokens", 0) * price.output
        + usage.get("cache_read_input_tokens", 0) * price.cache_read
        + usage.get("cache_creation_input_tokens", 0) * price.cache_write
    ) / 1_000_000
