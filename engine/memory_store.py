"""Persistent cross-task engineering experience store (`memory/lessons_learned.json`).

Records real hardware/SPICE/red-team failure lessons with structured trigger predicates
and actionable avoidance constraints, and queries applicable lessons before starting a
new AFE design so the agent skips known pitfalls on the very first iteration.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.calc_afe import AFESpec, PROJECT_ROOT

DEFAULT_MEMORY_PATH = PROJECT_ROOT / "memory" / "lessons_learned.json"


def _default_store() -> dict[str, Any]:
    return {
        "schema_version": "2.0.0",
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "lessons": [],
    }


def load_memory_store(store_path: Path = DEFAULT_MEMORY_PATH) -> dict[str, Any]:
    if not store_path.exists():
        return _default_store()
    data = json.loads(store_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "lessons" not in data:
        return _default_store()
    return data


def save_memory_store(data: dict[str, Any], store_path: Path = DEFAULT_MEMORY_PATH) -> Path:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    store_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return store_path


def record_lesson(
    *,
    lesson_id: str,
    source: str,
    symptom_code: str,
    trigger_conditions: dict[str, Any],
    root_cause: str,
    avoidance_action: dict[str, Any],
    store_path: Path = DEFAULT_MEMORY_PATH,
) -> dict[str, Any]:
    """Idempotently record or update a lesson learned (increments hit_count on duplicate lesson_id)."""
    store = load_memory_store(store_path)
    now = datetime.now(timezone.utc).isoformat()

    for existing in store["lessons"]:
        if existing.get("lesson_id") == lesson_id:
            existing["hit_count"] = int(existing.get("hit_count", 1)) + 1
            existing["last_seen_utc"] = now
            existing["trigger_conditions"] = trigger_conditions
            existing["avoidance_action"] = avoidance_action
            existing["root_cause"] = root_cause
            save_memory_store(store, store_path)
            return existing

    entry = {
        "lesson_id": lesson_id,
        "source": source,
        "symptom_code": symptom_code,
        "trigger_conditions": trigger_conditions,
        "root_cause": root_cause,
        "avoidance_action": avoidance_action,
        "hit_count": 1,
        "created_at_utc": now,
        "last_seen_utc": now,
    }
    store["lessons"].append(entry)
    save_memory_store(store, store_path)
    return entry


def _matches_spec(trigger: dict[str, Any], spec: AFESpec) -> bool:
    vcc_range = trigger.get("vcc_range_v")
    if vcc_range and not (float(vcc_range[0]) <= spec.vcc_v <= float(vcc_range[1])):
        return False

    min_vout_pp_ratio = trigger.get("min_vout_pp_ratio")
    if min_vout_pp_ratio is not None:
        expected_vout_pp = spec.vin_pp_v * spec.target_gain_vv
        if (expected_vout_pp / spec.vcc_v) < float(min_vout_pp_ratio):
            return False

    min_vout_peak_v = trigger.get("min_vout_peak_margin_to_vcc_v")
    if min_vout_peak_v is not None:
        vout_peak_hi = spec.target_vbias_v + 0.5 * spec.vin_pp_v * spec.target_gain_vv
        if (spec.vcc_v - vout_peak_hi) > float(min_vout_peak_v):
            return False

    if trigger.get("opamp_if_selected"):
        allowed_src = set(trigger["opamp_if_selected"])
        if spec.opamp not in allowed_src:
            return False

    return True


def query_lessons(
    spec: AFESpec,
    store_path: Path = DEFAULT_MEMORY_PATH,
) -> dict[str, Any]:
    """Query persistent memory for matching pitfalls and synthesize pre-design avoidance overrides."""
    store = load_memory_store(store_path)
    matched: list[dict[str, Any]] = []
    avoid_opamps: set[str] = set()
    preferred_opamp: str | None = None
    enforce_filter_dielectric: str | None = None

    for lesson in store.get("lessons", []):
        trig = lesson.get("trigger_conditions") or {}
        if _matches_spec(trig, spec):
            matched.append(lesson)
            act = lesson.get("avoidance_action") or {}
            for op in act.get("avoid_opamps", []):
                avoid_opamps.add(str(op))
            if act.get("prefer_opamp"):
                preferred_opamp = str(act["prefer_opamp"])
            if act.get("enforce_filter_dielectric"):
                enforce_filter_dielectric = str(act["enforce_filter_dielectric"])

    overrides: dict[str, Any] = {}
    if preferred_opamp and (spec.opamp in avoid_opamps or spec.opamp == "auto"):
        overrides["opamp"] = preferred_opamp
    if enforce_filter_dielectric:
        overrides["enforce_filter_dielectric"] = enforce_filter_dielectric

    return {
        "matched_count": len(matched),
        "matched_lesson_ids": [m["lesson_id"] for m in matched],
        "matched_lessons": matched,
        "avoid_opamps": sorted(avoid_opamps),
        "recommended_overrides": overrides,
    }
