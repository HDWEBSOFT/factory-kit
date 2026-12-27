"""Modular LLM token usage tracking and API-equivalent USD cost estimation."""

from __future__ import annotations

from factory_kit.token_usage.agy import collect_agy_turns, parse_agy_transcript
from factory_kit.token_usage.claude import collect_claude_turns, parse_claude_transcript
from factory_kit.token_usage.codex import collect_codex_turns, parse_codex_rollout
from factory_kit.token_usage.hooks import process_usage_hook_payload, run_usage_hook_stdin
from factory_kit.token_usage.models import (
    TokenTurn,
    UsageRecord,
    aggregate_turns_to_records,
    normalize_usage_role,
    summarize_records,
)
from factory_kit.token_usage.pi import collect_pi_turns, parse_pi_session
from factory_kit.token_usage.pricing import DEFAULT_MODEL_PRICING, ModelPrice, estimate_cost_usd, resolve_model_price
from factory_kit.token_usage.queries import (
    aggregate_usage_stats,
    summarize_job_usage_compact,
    summarize_job_usage_detail,
)
from factory_kit.token_usage.store import (
    collect_for_dispatch,
    collect_for_job,
    read_job_usage_file,
    upsert_job_usage_records,
    usage_file_path,
)

__all__ = [
    "DEFAULT_MODEL_PRICING",
    "ModelPrice",
    "TokenTurn",
    "UsageRecord",
    "aggregate_turns_to_records",
    "aggregate_usage_stats",
    "collect_agy_turns",
    "collect_claude_turns",
    "collect_codex_turns",
    "collect_for_dispatch",
    "collect_for_job",
    "collect_pi_turns",
    "estimate_cost_usd",
    "normalize_usage_role",
    "parse_agy_transcript",
    "parse_claude_transcript",
    "parse_codex_rollout",
    "parse_pi_session",
    "process_usage_hook_payload",
    "read_job_usage_file",
    "resolve_model_price",
    "run_usage_hook_stdin",
    "summarize_job_usage_compact",
    "summarize_job_usage_detail",
    "summarize_records",
    "upsert_job_usage_records",
    "usage_file_path",
]
