"""Normalized data models and aggregation helpers for LLM token usage tracking."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

from factory_kit.token_usage.pricing import estimate_cost_usd

ROLE_NORMALIZE_MAP: dict[str, str] = {
    "factory-spec-writer": "spec_writer",
    "spec-writer": "spec_writer",
    "spec_writer": "spec_writer",
    "spec": "spec_writer",
    "factory-builder": "builder",
    "builder": "builder",
    "factory-principal": "principal",
    "principal": "principal",
    "factory-security": "security",
    "security": "security",
    "factory-uiux": "uiux",
    "ui-ux": "uiux",
    "uiux": "uiux",
    "factory-e2e": "e2e",
    "e2e": "e2e",
    "orchestrator": "orchestrator",
    "main": "orchestrator",
}


def normalize_usage_role(raw: str | None, default: str = "orchestrator") -> str:
    key = str(raw or "").strip().lower()
    if not key:
        return default
    if key in ROLE_NORMALIZE_MAP:
        return ROLE_NORMALIZE_MAP[key]
    cleaned = re.sub(r"^factory[-_]", "", key)
    return ROLE_NORMALIZE_MAP.get(cleaned, cleaned or default)


def parse_iso_utc(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)
    except ValueError:
        return None


def timestamp_in_window(
    ts: str | None,
    since_dt: dt.datetime | None,
    until_dt: dt.datetime | None,
) -> bool:
    if since_dt is None and until_dt is None:
        return True
    parsed = parse_iso_utc(ts)
    if parsed is None:
        return True
    if since_dt is not None and parsed < since_dt:
        return False
    if until_dt is not None and parsed > until_dt:
        return False
    return True


@dataclass
class TokenTurn:
    """Single deduplicated LLM turn/request from a runtime transcript."""

    runtime: str
    model: str
    session_id: str
    turn_key: str
    timestamp: str | None = None
    provider: str = ""
    agent_id: str = ""
    role: str = ""
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    reported_cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return (
            max(0, self.input_tokens)
            + max(0, self.cache_write_tokens)
            + max(0, self.cache_read_tokens)
            + max(0, self.output_tokens)
        )


@dataclass
class UsageRecord:
    """Aggregated usage slice persisted in `factory/jobs/<job-id>/usage.json`."""

    record_key: str
    runtime: str
    model: str
    provider: str = ""
    role: str = "orchestrator"
    round: int = 0
    session_id: str = ""
    agent_id: str = ""
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    turn_count: int = 0
    estimated_cost_usd: float = 0.0
    pricing_source: str = "unpriced"
    reported_cost_usd: float | None = None
    started_at: str | None = None
    finished_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return (
            max(0, int(self.input_tokens))
            + max(0, int(self.cache_write_tokens))
            + max(0, int(self.cache_read_tokens))
            + max(0, int(self.output_tokens))
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "record_key": self.record_key,
            "runtime": self.runtime,
            "model": self.model,
            "provider": self.provider,
            "role": self.role,
            "round": int(self.round),
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "input_tokens": int(self.input_tokens),
            "cache_write_tokens": int(self.cache_write_tokens),
            "cache_read_tokens": int(self.cache_read_tokens),
            "output_tokens": int(self.output_tokens),
            "reasoning_tokens": int(self.reasoning_tokens),
            "total_tokens": self.total_tokens,
            "turn_count": int(self.turn_count),
            "estimated_cost_usd": round(float(self.estimated_cost_usd), 6),
            "pricing_source": self.pricing_source,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
        if self.reported_cost_usd is not None:
            payload["reported_cost_usd"] = round(float(self.reported_cost_usd), 6)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> UsageRecord:
        rep_raw = raw.get("reported_cost_usd")
        rep = float(rep_raw) if isinstance(rep_raw, (int, float)) else None
        return cls(
            record_key=str(raw.get("record_key") or ""),
            runtime=str(raw.get("runtime") or "unknown"),
            model=str(raw.get("model") or "unknown"),
            provider=str(raw.get("provider") or ""),
            role=normalize_usage_role(raw.get("role")),
            round=int(raw.get("round") or 0),
            session_id=str(raw.get("session_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            input_tokens=max(0, int(raw.get("input_tokens") or 0)),
            cache_write_tokens=max(0, int(raw.get("cache_write_tokens") or 0)),
            cache_read_tokens=max(0, int(raw.get("cache_read_tokens") or 0)),
            output_tokens=max(0, int(raw.get("output_tokens") or 0)),
            reasoning_tokens=max(0, int(raw.get("reasoning_tokens") or 0)),
            turn_count=max(0, int(raw.get("turn_count") or 0)),
            estimated_cost_usd=float(raw.get("estimated_cost_usd") or 0.0),
            pricing_source=str(raw.get("pricing_source") or "unpriced"),
            reported_cost_usd=rep,
            started_at=str(raw["started_at"]) if raw.get("started_at") else None,
            finished_at=str(raw["finished_at"]) if raw.get("finished_at") else None,
        )


def aggregate_turns_to_records(
    turns: list[TokenTurn],
    *,
    role: str | None = None,
    round_num: int = 0,
    pricing_overrides: dict[str, dict[str, float]] | None = None,
) -> list[UsageRecord]:
    """Group deduplicated `TokenTurn` entries into `UsageRecord` buckets per (runtime, session, agent, role, round, model)."""
    if not turns:
        return []

    buckets: dict[tuple[str, str, str, str, int, str], dict[str, Any]] = {}
    for t in turns:
        if t.total_tokens <= 0:
            continue
        eff_role = normalize_usage_role(role or t.role)
        eff_model = (t.model or "unknown").strip() or "unknown"
        key = (t.runtime, t.session_id, t.agent_id, eff_role, int(round_num), eff_model)
        b = buckets.get(key)
        if b is None:
            b = {
                "runtime": t.runtime,
                "session_id": t.session_id,
                "agent_id": t.agent_id,
                "role": eff_role,
                "round": int(round_num),
                "model": eff_model,
                "provider": t.provider,
                "input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "turn_count": 0,
                "reported_cost_sum": 0.0,
                "has_reported_cost": False,
                "started_at": t.timestamp,
                "finished_at": t.timestamp,
            }
            buckets[key] = b
        b["input_tokens"] += max(0, int(t.input_tokens))
        b["cache_write_tokens"] += max(0, int(t.cache_write_tokens))
        b["cache_read_tokens"] += max(0, int(t.cache_read_tokens))
        b["output_tokens"] += max(0, int(t.output_tokens))
        b["reasoning_tokens"] += max(0, int(t.reasoning_tokens))
        b["turn_count"] += 1
        if t.provider and not b["provider"]:
            b["provider"] = t.provider
        if t.reported_cost_usd is not None and t.reported_cost_usd >= 0:
            b["reported_cost_sum"] += float(t.reported_cost_usd)
            b["has_reported_cost"] = True
        if t.timestamp:
            if not b["started_at"] or t.timestamp < b["started_at"]:
                b["started_at"] = t.timestamp
            if not b["finished_at"] or t.timestamp > b["finished_at"]:
                b["finished_at"] = t.timestamp

    records: list[UsageRecord] = []
    for key in sorted(buckets.keys()):
        b = buckets[key]
        rep_cost = b["reported_cost_sum"] if b["has_reported_cost"] else None
        cost_usd, pricing_source = estimate_cost_usd(
            model=b["model"],
            input_tokens=b["input_tokens"],
            cache_write_tokens=b["cache_write_tokens"],
            cache_read_tokens=b["cache_read_tokens"],
            output_tokens=b["output_tokens"],
            reported_cost_usd=rep_cost,
            overrides=pricing_overrides,
        )
        record_key = "|".join(
            [
                b["runtime"],
                b["session_id"],
                b["agent_id"],
                b["role"],
                str(b["round"]),
                b["model"],
            ]
        )
        records.append(
            UsageRecord(
                record_key=record_key,
                runtime=b["runtime"],
                model=b["model"],
                provider=b["provider"],
                role=b["role"],
                round=b["round"],
                session_id=b["session_id"],
                agent_id=b["agent_id"],
                input_tokens=b["input_tokens"],
                cache_write_tokens=b["cache_write_tokens"],
                cache_read_tokens=b["cache_read_tokens"],
                output_tokens=b["output_tokens"],
                reasoning_tokens=b["reasoning_tokens"],
                turn_count=b["turn_count"],
                estimated_cost_usd=cost_usd,
                pricing_source=pricing_source,
                reported_cost_usd=rep_cost,
                started_at=b["started_at"],
                finished_at=b["finished_at"],
            )
        )
    return records


def summarize_records(records: list[UsageRecord] | list[dict[str, Any]]) -> dict[str, Any]:
    """Compute overall totals and breakdowns by model, role/round, and runtime."""
    normalized: list[UsageRecord] = [
        r if isinstance(r, UsageRecord) else UsageRecord.from_dict(r) for r in records
    ]
    total_input = 0
    total_cache_write = 0
    total_cache_read = 0
    total_output = 0
    total_reasoning = 0
    total_turns = 0
    total_cost = 0.0
    unpriced_models: set[str] = set()

    by_model_map: dict[tuple[str, str], dict[str, Any]] = {}
    by_role_map: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    by_runtime_map: dict[str, dict[str, Any]] = {}

    for rec in normalized:
        total_input += rec.input_tokens
        total_cache_write += rec.cache_write_tokens
        total_cache_read += rec.cache_read_tokens
        total_output += rec.output_tokens
        total_reasoning += rec.reasoning_tokens
        total_turns += rec.turn_count
        total_cost += rec.estimated_cost_usd
        if rec.pricing_source == "unpriced":
            unpriced_models.add(rec.model)

        m_key = (rec.model, rec.runtime)
        mb = by_model_map.setdefault(
            m_key,
            {
                "model": rec.model,
                "runtime": rec.runtime,
                "provider": rec.provider,
                "input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "turn_count": 0,
                "estimated_cost_usd": 0.0,
                "pricing_source": rec.pricing_source,
            },
        )
        mb["input_tokens"] += rec.input_tokens
        mb["cache_write_tokens"] += rec.cache_write_tokens
        mb["cache_read_tokens"] += rec.cache_read_tokens
        mb["output_tokens"] += rec.output_tokens
        mb["reasoning_tokens"] += rec.reasoning_tokens
        mb["total_tokens"] += rec.total_tokens
        mb["turn_count"] += rec.turn_count
        mb["estimated_cost_usd"] += rec.estimated_cost_usd
        if rec.provider and not mb["provider"]:
            mb["provider"] = rec.provider

        r_key = (rec.role, rec.round, rec.runtime, rec.model)
        rb = by_role_map.setdefault(
            r_key,
            {
                "role": rec.role,
                "round": rec.round,
                "runtime": rec.runtime,
                "model": rec.model,
                "input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "turn_count": 0,
                "estimated_cost_usd": 0.0,
            },
        )
        rb["input_tokens"] += rec.input_tokens
        rb["cache_write_tokens"] += rec.cache_write_tokens
        rb["cache_read_tokens"] += rec.cache_read_tokens
        rb["output_tokens"] += rec.output_tokens
        rb["reasoning_tokens"] += rec.reasoning_tokens
        rb["total_tokens"] += rec.total_tokens
        rb["turn_count"] += rec.turn_count
        rb["estimated_cost_usd"] += rec.estimated_cost_usd

        rtb = by_runtime_map.setdefault(
            rec.runtime,
            {
                "runtime": rec.runtime,
                "input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "turn_count": 0,
                "estimated_cost_usd": 0.0,
            },
        )
        rtb["input_tokens"] += rec.input_tokens
        rtb["cache_write_tokens"] += rec.cache_write_tokens
        rtb["cache_read_tokens"] += rec.cache_read_tokens
        rtb["output_tokens"] += rec.output_tokens
        rtb["reasoning_tokens"] += rec.reasoning_tokens
        rtb["total_tokens"] += rec.total_tokens
        rtb["turn_count"] += rec.turn_count
        rtb["estimated_cost_usd"] += rec.estimated_cost_usd

    total_tokens = total_input + total_cache_write + total_cache_read + total_output
    prompt_total = total_input + total_cache_write + total_cache_read
    cache_hit_rate = round((total_cache_read / prompt_total) * 100.0, 1) if prompt_total > 0 else 0.0

    by_model = sorted(by_model_map.values(), key=lambda x: (-x["estimated_cost_usd"], -x["total_tokens"], x["model"]))
    for m in by_model:
        m["estimated_cost_usd"] = round(float(m["estimated_cost_usd"]), 6)

    by_role = sorted(by_role_map.values(), key=lambda x: (x["round"], x["role"], x["runtime"], x["model"]))
    for r in by_role:
        r["estimated_cost_usd"] = round(float(r["estimated_cost_usd"]), 6)

    by_runtime = sorted(by_runtime_map.values(), key=lambda x: (-x["estimated_cost_usd"], -x["total_tokens"], x["runtime"]))
    for rt in by_runtime:
        rt["estimated_cost_usd"] = round(float(rt["estimated_cost_usd"]), 6)

    return {
        "input_tokens": total_input,
        "cache_write_tokens": total_cache_write,
        "cache_read_tokens": total_cache_read,
        "output_tokens": total_output,
        "reasoning_tokens": total_reasoning,
        "total_tokens": total_tokens,
        "cache_hit_rate": cache_hit_rate,
        "turn_count": total_turns,
        "estimated_cost_usd": round(total_cost, 6),
        "unpriced_models": sorted(unpriced_models),
        "models": sorted({m["model"] for m in by_model}),
        "runtimes": sorted({rt["runtime"] for rt in by_runtime}),
        "by_model": by_model,
        "by_role": by_role,
        "by_runtime": by_runtime,
    }
