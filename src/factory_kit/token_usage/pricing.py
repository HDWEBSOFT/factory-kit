"""API-equivalent USD pricing table and cost estimation for LLM models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1,000,000 tokens."""

    input_per_m: float
    cache_write_per_m: float
    cache_read_per_m: float
    output_per_m: float


# Ordered from most specific prefix to broader family fallback.
# All values are API-equivalent USD per 1M tokens.
DEFAULT_MODEL_PRICING: tuple[tuple[str, ModelPrice], ...] = (
    # Anthropic Claude family
    ("claude-opus-5", ModelPrice(5.0, 6.25, 0.50, 25.0)),
    ("claude-opus-4-6", ModelPrice(5.0, 6.25, 0.50, 25.0)),
    ("claude-opus-4-5", ModelPrice(5.0, 6.25, 0.50, 25.0)),
    ("claude-opus-4-1", ModelPrice(15.0, 18.75, 1.50, 75.0)),
    ("claude-opus-4", ModelPrice(15.0, 18.75, 1.50, 75.0)),
    ("claude-opus", ModelPrice(5.0, 6.25, 0.50, 25.0)),
    ("claude-sonnet-5", ModelPrice(3.0, 3.75, 0.30, 15.0)),
    ("claude-sonnet-4", ModelPrice(3.0, 3.75, 0.30, 15.0)),
    ("claude-sonnet", ModelPrice(3.0, 3.75, 0.30, 15.0)),
    ("claude-3-7-sonnet", ModelPrice(3.0, 3.75, 0.30, 15.0)),
    ("claude-3-5-sonnet", ModelPrice(3.0, 3.75, 0.30, 15.0)),
    ("claude-haiku-4-5", ModelPrice(1.0, 1.25, 0.10, 5.0)),
    ("claude-haiku-4", ModelPrice(1.0, 1.25, 0.10, 5.0)),
    ("claude-haiku", ModelPrice(1.0, 1.25, 0.10, 5.0)),
    ("claude-3-5-haiku", ModelPrice(0.80, 1.00, 0.08, 4.0)),
    # OpenAI / Codex family
    ("gpt-6.2", ModelPrice(5.0, 5.0, 0.50, 30.0)),
    ("gpt-6.1", ModelPrice(5.0, 5.0, 0.50, 30.0)),
    ("gpt-6", ModelPrice(5.0, 5.0, 0.50, 30.0)),
    ("gpt-5.4", ModelPrice(2.50, 2.50, 0.25, 15.0)),
    ("gpt-5.3", ModelPrice(2.00, 2.00, 0.20, 12.0)),
    ("gpt-5.2", ModelPrice(1.75, 1.75, 0.175, 14.0)),
    ("gpt-5-mini", ModelPrice(0.25, 0.25, 0.025, 2.0)),
    ("gpt-5-nano", ModelPrice(0.05, 0.05, 0.005, 0.40)),
    ("gpt-5", ModelPrice(1.25, 1.25, 0.125, 10.0)),
    ("gpt-4.1-mini", ModelPrice(0.40, 0.40, 0.10, 1.60)),
    ("gpt-4.1", ModelPrice(2.00, 2.00, 0.50, 8.00)),
    ("gpt-4o-mini", ModelPrice(0.15, 0.15, 0.075, 0.60)),
    ("gpt-4o", ModelPrice(2.50, 2.50, 1.25, 10.00)),
    ("codex-mini", ModelPrice(1.50, 1.50, 0.375, 6.00)),
    ("o3-mini", ModelPrice(1.10, 1.10, 0.55, 4.40)),
    ("o3", ModelPrice(2.00, 2.00, 0.50, 8.00)),
    ("o4-mini", ModelPrice(1.10, 1.10, 0.275, 4.40)),
    # Google Gemini family
    ("gemini-4-carbon", ModelPrice(4.0, 4.0, 0.20, 20.0)),
    ("gemini-carbon", ModelPrice(4.0, 4.0, 0.20, 20.0)),
    ("gemini-4-neon", ModelPrice(3.0, 3.0, 0.15, 15.0)),
    ("gemini-neon", ModelPrice(3.0, 3.0, 0.15, 15.0)),
    ("gemini-4-hydrogen", ModelPrice(1.50, 1.50, 0.075, 7.50)),
    ("gemini-hydrogen", ModelPrice(1.50, 1.50, 0.075, 7.50)),
    ("gemini-helium", ModelPrice(1.50, 1.50, 0.075, 7.50)),
    ("gemini-3.1-pro", ModelPrice(1.25, 1.25, 0.31, 10.0)),
    ("gemini-3-pro", ModelPrice(1.25, 1.25, 0.31, 10.0)),
    ("gemini-2.5-pro", ModelPrice(1.25, 1.25, 0.31, 10.0)),
    ("gemini-2.5-flash", ModelPrice(0.15, 0.15, 0.0375, 0.60)),
    ("gemini-3-flash", ModelPrice(0.15, 0.15, 0.0375, 0.60)),
    ("gemini-2.0-flash", ModelPrice(0.10, 0.10, 0.025, 0.40)),
    # DeepSeek & Kimi
    ("deepseek-v4", ModelPrice(0.28, 0.28, 0.028, 0.42)),
    ("deepseek-r1", ModelPrice(0.55, 0.55, 0.14, 2.19)),
    ("deepseek", ModelPrice(0.28, 0.28, 0.028, 0.42)),
    ("kimi-for-coding", ModelPrice(0.60, 0.60, 0.15, 2.50)),
    ("kimi-k2", ModelPrice(0.60, 0.60, 0.15, 2.50)),
    ("kimi", ModelPrice(0.60, 0.60, 0.15, 2.50)),
)


def _normalize_model_id(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    if ":" in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    return cleaned


def _price_from_mapping(raw: dict[str, Any]) -> ModelPrice | None:
    try:
        inp = float(raw.get("input", 0.0))
        out = float(raw.get("output", 0.0))
        cw = float(raw.get("cache_write", inp))
        cr = float(raw.get("cache_read", inp * 0.1))
        if inp < 0 or out < 0 or cw < 0 or cr < 0:
            return None
        return ModelPrice(inp, cw, cr, out)
    except (TypeError, ValueError):
        return None


def resolve_model_price(
    model: str,
    overrides: dict[str, dict[str, float]] | None = None,
) -> tuple[ModelPrice | None, str]:
    """Return `(ModelPrice, source)` where source is `'override'`, `'builtin'`, or `'unpriced'`."""
    norm = _normalize_model_id(model)
    if not norm:
        return None, "unpriced"

    if overrides:
        # Exact match first, then longest prefix match
        norm_overrides = {
            _normalize_model_id(k): v
            for k, v in overrides.items()
            if isinstance(v, dict)
        }
        if norm in norm_overrides:
            mp = _price_from_mapping(norm_overrides[norm])
            if mp is not None:
                return mp, "override"
        for prefix in sorted(norm_overrides.keys(), key=len, reverse=True):
            if prefix and norm.startswith(prefix):
                mp = _price_from_mapping(norm_overrides[prefix])
                if mp is not None:
                    return mp, "override"

    for prefix, mp in DEFAULT_MODEL_PRICING:
        if norm == prefix or norm.startswith(prefix):
            return mp, "builtin"

    return None, "unpriced"


def estimate_cost_usd(
    *,
    model: str,
    input_tokens: int,
    cache_write_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    reported_cost_usd: float | None = None,
    overrides: dict[str, dict[str, float]] | None = None,
) -> tuple[float, str]:
    """Estimate API-equivalent USD cost.

    Precedence:
    1. Explicit user `[pricing."<model>"]` override in `~/.factory-kit/config.toml`
    2. Runtime-reported cost (e.g. Pi `usage.cost.total`) when > 0
    3. Built-in default pricing table
    4. Unpriced (`0.0`, `"unpriced"`)
    """
    mp_override, override_src = resolve_model_price(model, overrides=overrides)
    if override_src == "override" and mp_override is not None:
        return _compute_cost(mp_override, input_tokens, cache_write_tokens, cache_read_tokens, output_tokens), "override"

    if reported_cost_usd is not None and reported_cost_usd > 0:
        return round(float(reported_cost_usd), 6), "reported"

    if mp_override is not None:
        return _compute_cost(mp_override, input_tokens, cache_write_tokens, cache_read_tokens, output_tokens), "builtin"

    return 0.0, "unpriced"


def _compute_cost(
    price: ModelPrice,
    input_tokens: int,
    cache_write_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
) -> float:
    cost = (
        max(0, int(input_tokens)) * price.input_per_m
        + max(0, int(cache_write_tokens)) * price.cache_write_per_m
        + max(0, int(cache_read_tokens)) * price.cache_read_per_m
        + max(0, int(output_tokens)) * price.output_per_m
    ) / 1_000_000.0
    return round(cost, 6)
