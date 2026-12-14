"""Structured Engineering Decision Ledger (`decisions.jsonl`) for AFE-Pilot v3.0 (Phase 11A / S0).

Enforces a clean boundary between:
  - LLM cognitive decisions (spec boundary checks, topology choice, Pareto trade-offs, fault/repair
    hypotheses, clarification stops)
  - Deterministic tool verification (`ngspice-47`, Red-Team critic, JLCEDA format/ERC/DRC, FFT
    fault inversion), which objectively stamps every model decision as `PASS`, `REJECTED`, or
    `STOPPED_FOR_CLARIFICATION`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_DECISION_POINTS = {
    "SPEC_BOUNDARY_CHECK",
    "TOPOLOGY_SELECTION",
    "PARETO_PART_SELECTION",
    "FAULT_REPAIR_HYPOTHESIS",
    "EPRJ3_REFACTOR_PATCH",
    "BENCH_FAULT_INVERSION",
    "FINAL_SIGN_OFF",
}

VALID_VERIFICATION_STATUSES = {
    "PASS",
    "REJECTED",
    "STOPPED_FOR_CLARIFICATION",
}

VALID_ACTORS = {"model", "script_baseline"}

_LEAK_PATTERNS = (
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]" + "Program" + "Data" + r"[/\\]", re.IGNORECASE),
    re.compile("file:" + "///", re.IGNORECASE),
)


def sanitize_evidence_ref(ref: str, *, workspace_root: Path | None = None) -> str:
    """Convert any accidental absolute filesystem path into a clean relative evidence reference."""
    raw = str(ref or "").strip().replace("\\", "/")
    if not raw:
        return ""
    anchor = ""
    path_part = raw
    if "#" in raw and not raw.startswith("#"):
        path_part, anchor = raw.split("#", 1)
        anchor = "#" + anchor

    # Keep symbolic references like datasheet:LM358:VOH or rule:OPAMP_SUPPLY_VIOLATION intact
    if re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*:", path_part) and not re.match(r"^[A-Za-z]:/", path_part):
        return path_part + anchor

    for root in [r for r in (workspace_root, PROJECT_ROOT) if r is not None]:
        root_s = root.resolve().as_posix().rstrip("/")
        if path_part.lower().startswith(root_s.lower() + "/"):
            return path_part[len(root_s) + 1 :] + anchor

    if re.match(r"^[A-Za-z]:/", path_part):
        return Path(path_part).name + anchor
    return path_part + anchor


class DecisionLedger:
    """Append-only / two-phase verified JSONL decision ledger (`decisions.jsonl`)."""

    def __init__(
        self,
        jsonl_path: Path,
        *,
        run_id: str,
        actor: str = "model",
        workspace_root: Path | None = None,
    ) -> None:
        if actor not in VALID_ACTORS:
            raise ValueError(f"Invalid actor {actor!r}; expected one of {sorted(VALID_ACTORS)}")
        self.jsonl_path = Path(jsonl_path)
        self.run_id = str(run_id).strip() or "run_default"
        self.actor = actor
        self.workspace_root = workspace_root
        self._entries: list[dict[str, Any]] = []
        if self.jsonl_path.exists():
            self._entries = self.load_entries()

    def load_entries(self) -> list[dict[str, Any]]:
        if not self.jsonl_path.exists():
            return []
        items: list[dict[str, Any]] = []
        for ln in self.jsonl_path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if s:
                items.append(json.loads(s))
        return items

    def _flush(self) -> None:
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in self._entries]
        self.jsonl_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")

    def record_decision(
        self,
        *,
        decision_point: str,
        candidates: list[str],
        selected: str,
        rationale: str,
        evidence_refs: list[str],
        verification_status: str = "PASS",
        verifier_tool: str = "deterministic_gate",
        observed_metrics: dict[str, Any] | None = None,
        evidence_path: str | Path | None = None,
        observed_summary: str = "",
        step: int | None = None,
    ) -> dict[str, Any]:
        """Record one structured cognitive decision and its objective tool verification outcome."""
        if decision_point not in VALID_DECISION_POINTS:
            raise ValueError(f"Invalid decision_point {decision_point!r}; expected {sorted(VALID_DECISION_POINTS)}")
        if verification_status not in (VALID_VERIFICATION_STATUSES | {"PENDING"}):
            raise ValueError(
                f"Invalid verification_status {verification_status!r}; expected {sorted(VALID_VERIFICATION_STATUSES | {'PENDING'})}"
            )
        clean_candidates = [str(c).strip() for c in candidates if str(c).strip()]
        if not clean_candidates:
            raise ValueError("Decision must list at least 1 candidate.")
        sel = str(selected).strip()
        if sel not in clean_candidates:
            clean_candidates.append(sel)
        clean_refs = [
            sanitize_evidence_ref(r, workspace_root=self.workspace_root)
            for r in evidence_refs
            if sanitize_evidence_ref(r, workspace_root=self.workspace_root)
        ]
        if not clean_refs:
            raise ValueError("Decision must cite at least 1 non-empty evidence_ref.")
        rat = str(rationale or "").strip()
        if not rat:
            raise ValueError("Decision rationale must be non-empty.")

        next_step = int(step) if step is not None else (len(self._entries) + 1)
        dec_id = f"DEC-{len(self._entries) + 1:03d}"
        now_utc = datetime.now(timezone.utc).isoformat()

        entry: dict[str, Any] = {
            "decision_id": dec_id,
            "run_id": self.run_id,
            "timestamp_utc": now_utc,
            "step": next_step,
            "actor": self.actor,
            "decision_point": decision_point,
            "candidates": clean_candidates,
            "selected": sel,
            "rationale": rat,
            "evidence_refs": clean_refs,
            "tool_verification": {
                "status": verification_status,
                "verifier_tool": str(verifier_tool).strip() or "deterministic_gate",
                "evidence_path": sanitize_evidence_ref(str(evidence_path), workspace_root=self.workspace_root)
                if evidence_path
                else "",
                "observed_summary": str(observed_summary or "").strip(),
                "observed_metrics": observed_metrics or {},
                "verified_at_utc": now_utc,
            },
        }
        self._entries.append(entry)
        self._flush()
        return entry

    def update_verification(
        self,
        decision_id: str,
        *,
        status: str,
        verifier_tool: str,
        observed_metrics: dict[str, Any] | None = None,
        additional_evidence_refs: list[str] | None = None,
        evidence_path: str | Path | None = None,
        observed_summary: str = "",
    ) -> dict[str, Any]:
        """Update an existing decision after a deterministic tool confirms (`PASS`) or overturns (`REJECTED`) it."""
        if status not in VALID_VERIFICATION_STATUSES:
            raise ValueError(f"Invalid verification status {status!r}")
        for entry in self._entries:
            if entry.get("decision_id") == decision_id:
                safe_ev_path = (
                    sanitize_evidence_ref(str(evidence_path), workspace_root=self.workspace_root)
                    if evidence_path
                    else ""
                )
                extra_refs = list(additional_evidence_refs or [])
                if safe_ev_path:
                    extra_refs.append(safe_ev_path)
                for r in extra_refs:
                    cr = sanitize_evidence_ref(r, workspace_root=self.workspace_root)
                    if cr and cr not in entry["evidence_refs"]:
                        entry["evidence_refs"].append(cr)
                entry["tool_verification"] = {
                    "status": status,
                    "verifier_tool": str(verifier_tool).strip() or "deterministic_gate",
                    "evidence_path": safe_ev_path,
                    "observed_summary": str(observed_summary or "").strip(),
                    "observed_metrics": observed_metrics or {},
                    "verified_at_utc": datetime.now(timezone.utc).isoformat(),
                }
                self._flush()
                return entry
        raise KeyError(f"Decision ID {decision_id!r} not found in ledger.")


def validate_decision_ledger(jsonl_path: Path) -> dict[str, Any]:
    """Validate structural integrity, evidence references, verification outcomes, and path hygiene of `decisions.jsonl`."""
    p = Path(jsonl_path)
    errors: list[str] = []
    if not p.exists():
        return {
            "valid": False,
            "entry_count": 0,
            "pass_count": 0,
            "rejected_count": 0,
            "clarification_stop_count": 0,
            "errors": [f"Ledger file does not exist: {p.name}"],
        }

    raw_text = p.read_text(encoding="utf-8")
    for pat in _LEAK_PATTERNS:
        m = pat.search(raw_text)
        if m:
            errors.append(f"Local absolute path leak in decisions.jsonl: {m.group(0)!r}")

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        errors.append("decisions.jsonl contains 0 entries.")

    seen_ids: set[str] = set()
    prev_step = 0
    pass_cnt = 0
    rej_cnt = 0
    stop_cnt = 0

    for idx, ln in enumerate(lines, 1):
        try:
            obj = json.loads(ln)
        except Exception as exc:
            errors.append(f"Line {idx}: invalid JSON ({exc})")
            continue
        if not isinstance(obj, dict):
            errors.append(f"Line {idx}: expected JSON object")
            continue

        did = str(obj.get("decision_id") or "")
        if not did or did in seen_ids:
            errors.append(f"Line {idx}: missing or duplicate decision_id {did!r}")
        seen_ids.add(did)

        step = obj.get("step")
        if not isinstance(step, int) or step < prev_step or step < 1:
            errors.append(f"Line {idx} ({did}): step {step!r} must be monotonic integer >= 1")
        else:
            prev_step = step

        actor = obj.get("actor")
        if actor not in VALID_ACTORS:
            errors.append(f"Line {idx} ({did}): invalid actor {actor!r}")

        dp = obj.get("decision_point")
        if dp not in VALID_DECISION_POINTS:
            errors.append(f"Line {idx} ({did}): invalid decision_point {dp!r}")

        cands = obj.get("candidates")
        sel = obj.get("selected")
        if not isinstance(cands, list) or len(cands) == 0 or not all(isinstance(c, str) and c.strip() for c in cands):
            errors.append(f"Line {idx} ({did}): 'candidates' must be a non-empty list of strings")
        elif sel not in cands:
            errors.append(f"Line {idx} ({did}): 'selected' ({sel!r}) not present in 'candidates' {cands!r}")

        if not isinstance(obj.get("rationale"), str) or not obj["rationale"].strip():
            errors.append(f"Line {idx} ({did}): 'rationale' must be non-empty")

        refs = obj.get("evidence_refs")
        if not isinstance(refs, list) or len(refs) == 0 or not all(isinstance(r, str) and r.strip() for r in refs):
            errors.append(f"Line {idx} ({did}): 'evidence_refs' must cite >= 1 verifiable source/artifact")

        tv = obj.get("tool_verification")
        if not isinstance(tv, dict):
            errors.append(f"Line {idx} ({did}): missing 'tool_verification' object")
        else:
            st = tv.get("status")
            if st not in VALID_VERIFICATION_STATUSES:
                errors.append(f"Line {idx} ({did}): invalid tool_verification.status {st!r}")
            elif st == "PASS":
                pass_cnt += 1
            elif st == "REJECTED":
                rej_cnt += 1
            elif st == "STOPPED_FOR_CLARIFICATION":
                stop_cnt += 1
            if not isinstance(tv.get("verifier_tool"), str) or not tv["verifier_tool"].strip():
                errors.append(f"Line {idx} ({did}): missing tool_verification.verifier_tool")

    return {
        "valid": len(errors) == 0,
        "entry_count": len(lines),
        "pass_count": pass_cnt,
        "rejected_count": rej_cnt,
        "clarification_stop_count": stop_cnt,
        "errors": errors,
    }
