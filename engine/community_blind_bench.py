"""Pre-Registered Community Open-Source `.eprj3` Blind Benchmark Harness (Phase 11D / S3).

Prevents post-hoc rule tuning ("peeking at external boards and tweaking thresholds") via a strict
two-phase cryptographic pre-registration workflow:

  1. `--freeze`:
     Computes individual + aggregate SHA-256 fingerprints across the frozen core rule & physics
     modules (`project_auditor.py`, `red_team_critic.py`, `netlist_translator.py`,
     `stability_analyzer.py`, `verify_sim.py`, `calc_afe.py`, `jlc_basic_parts.json`,
     `spice_model_provenance.json`) and writes `configs/community_blind_manifest.json` so the user
     can `git commit` and lock the ruleset BEFORE downloading/evaluating external `.eprj3` boards.
  2. `--run --manifest <path> --out-dir <dir>`:
     - Verifies live engine files match `frozen_ruleset.ruleset_fingerprint_sha256` (blocks with
       `RULESET_TAMPERED_AFTER_FREEZE` if any rule file was modified after freeze).
     - Verifies every registered `.eprj3` archive matches its pre-registered `archive_sha256` and
       proves byte-for-byte source immutability before and after execution.
     - Computes blind Recall / Precision / FPR against `human_ground_truth_labels` and exports
       structured `"ERC/DRC missed, AFE-Pilot caught"` (`erc_missed_afe_caught`) case cards.

Anti-fabrication red line:
  - When `projects` is empty (no third-party open-source boards registered yet), NEVER fabricates
    community URLs, projects, or scores; reports `NO_EXTERNAL_PROJECTS_REGISTERED` honestly.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from engine.calc_afe import DEFAULT_PARTS_PATH, PROJECT_ROOT, load_parts_catalog
from engine.netlist_translator import extract_native_netlist_esch2
from engine.project_auditor import audit_project, clone_project_isolated, compute_source_hashes

DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "configs" / "community_blind_manifest.json"

FROZEN_RULESET_REL_PATHS: tuple[str, ...] = (
    "engine/project_auditor.py",
    "engine/red_team_critic.py",
    "engine/netlist_translator.py",
    "engine/stability_analyzer.py",
    "engine/verify_sim.py",
    "engine/calc_afe.py",
    "configs/jlc_basic_parts.json",
    "configs/spice_model_provenance.json",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _aggregate_hash(file_hashes: dict[str, str]) -> str:
    canonical = "".join(f"{k}:{file_hashes[k]}\n" for k in sorted(file_hashes))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _git_head_commit(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return "unknown"


def compute_ruleset_fingerprint(
    repo_root: Path = PROJECT_ROOT,
    rel_paths: tuple[str, ...] = FROZEN_RULESET_REL_PATHS,
) -> dict[str, Any]:
    """Compute per-file and aggregate SHA-256 fingerprint of the frozen audit & physics ruleset."""
    root = Path(repo_root).resolve()
    file_hashes: dict[str, str] = {}
    missing: list[str] = []
    for rel in rel_paths:
        p = root / rel
        if not p.exists():
            missing.append(rel)
        else:
            file_hashes[rel] = _sha256_file(p)
    return {
        "ruleset_fingerprint_sha256": _aggregate_hash(file_hashes),
        "file_count": len(file_hashes),
        "missing_files": missing,
        "files_sha256": file_hashes,
    }


def verify_ruleset_integrity(
    manifest: dict[str, Any],
    repo_root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    """Compare live engine files against the manifest's frozen ruleset SHA-256 fingerprint."""
    frozen = manifest.get("frozen_ruleset") or {}
    expected_files: dict[str, str] = dict(frozen.get("files_sha256") or {})
    expected_agg = str(frozen.get("ruleset_fingerprint_sha256") or "")

    rel_paths = tuple(expected_files.keys()) if expected_files else FROZEN_RULESET_REL_PATHS
    live = compute_ruleset_fingerprint(repo_root=repo_root, rel_paths=rel_paths)

    drifted: list[dict[str, str]] = []
    for rel, exp_hash in sorted(expected_files.items()):
        got_hash = live["files_sha256"].get(rel, "<MISSING>")
        if got_hash != exp_hash:
            drifted.append({"file": rel, "expected_sha256": exp_hash, "actual_sha256": got_hash})

    ok = (not drifted) and (live["ruleset_fingerprint_sha256"] == expected_agg) and (not live["missing_files"])
    return {
        "ok": ok,
        "error_code": None if ok else "RULESET_TAMPERED_AFTER_FREEZE",
        "expected_fingerprint_sha256": expected_agg,
        "actual_fingerprint_sha256": live["ruleset_fingerprint_sha256"],
        "drifted_files": drifted,
    }


def freeze_manifest(
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    repo_root: Path = PROJECT_ROOT,
    preserve_projects: bool = True,
) -> dict[str, Any]:
    """Freeze current ruleset SHA-256 fingerprint into the pre-registration blind benchmark manifest."""
    existing_projects: list[dict[str, Any]] = []
    if preserve_projects and manifest_path.exists():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(old.get("projects"), list):
                existing_projects = old["projects"]
        except Exception:
            existing_projects = []

    fp = compute_ruleset_fingerprint(repo_root=repo_root)
    manifest: dict[str, Any] = {
        "schema_version": "3.0.0",
        "protocol": "pre_registered_community_blind_benchmark",
        "status": "PRE_REGISTERED_READY" if existing_projects else "PRE_REGISTERED_AWAITING_EXTERNAL_PROJECTS",
        "frozen_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_head_at_freeze": _git_head_commit(repo_root),
        "anti_fabrication_policy": "External community .eprj3 projects must be manually registered with real source_url, spdx_license, archive_sha256, and human_ground_truth_labels before running --run. Never fabricate entries.",
        "frozen_ruleset": fp,
        "project_entry_schema": {
            "project_id": "OSHWHUB_001",
            "title": "Human-readable open-source board title",
            "source_url": "https://oshwhub.com/...",
            "spdx_license": "CERN-OHL-S-2.0 | MIT | CC-BY-SA-4.0",
            "archive_rel_path": "relative/path/to/board.eprj3",
            "archive_sha256": "<sha256 of immutable .eprj3 file or canonical folder tree>",
            "erc_drc_baseline_defects": 0,
            "human_ground_truth_labels": {
                "has_analog_defect": True,
                "expected_defect_codes": ["CLIPPING_HIGH_RAIL", "FILTER_CAP_DIELECTRIC_X7R"],
                "reviewer_notes": "Manual schematic review ground truth recorded prior to running AFE-Pilot",
            },
        },
        "projects": existing_projects,
    }

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def _compute_entry_hash(target_path: Path) -> str:
    hashes = compute_source_hashes(target_path)
    return _aggregate_hash(hashes)


def run_blind_benchmark(
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    *,
    out_dir: Path,
    repo_root: Path = PROJECT_ROOT,
    allow_unfrozen_dev: bool = False,
    validate_format: bool = False,
    mc_trials: int = 15,
    parts_path: Path = DEFAULT_PARTS_PATH,
) -> dict[str, Any]:
    """Execute pre-registered blind benchmark in read-only SHA-256-isolated mode."""
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    integrity = verify_ruleset_integrity(manifest, repo_root=repo_root)
    if (not integrity["ok"]) and (not allow_unfrozen_dev):
        raise RuntimeError(
            f"RULESET_TAMPERED_AFTER_FREEZE: {len(integrity['drifted_files'])} frozen rule file(s) changed since manifest freeze."
        )

    projects = list(manifest.get("projects") or [])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not projects:
        empty_report = {
            "schema_version": "3.0.0",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "status": "NO_EXTERNAL_PROJECTS_REGISTERED",
            "ruleset_integrity": integrity,
            "summary": {
                "total_projects": 0,
                "tp": 0,
                "fp": 0,
                "tn": 0,
                "fn": 0,
                "recall_pct": None,
                "precision_pct": None,
                "false_positive_rate_pct": None,
                "erc_missed_afe_caught_count": 0,
                "all_sources_immutable": True,
            },
            "projects": [],
            "erc_missed_afe_caught_cases": [],
        }
        (out_dir / "blind_benchmark_report.json").write_text(
            json.dumps(empty_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return empty_report

    cat = load_parts_catalog(parts_path)
    manifest_base = Path(manifest_path).resolve().parent
    tp = fp = tn = fn = 0
    all_immutable = True
    case_reports: list[dict[str, Any]] = []
    erc_missed_cases: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="afe_blind_bench_") as td:
        troot = Path(td)
        for entry in projects:
            pid = str(entry["project_id"])
            rel_p = Path(entry["archive_rel_path"])
            src_path = rel_p if rel_p.is_absolute() else (manifest_base / rel_p).resolve()
            if not src_path.exists():
                src_path = (Path(repo_root).resolve() / rel_p).resolve()
            if not src_path.exists():
                raise FileNotFoundError(f"Registered blind-bench project {pid} not found: {entry['archive_rel_path']}")

            before_hashes = compute_source_hashes(src_path)
            actual_agg_hash = _aggregate_hash(before_hashes)
            expected_hash = str(entry.get("archive_sha256") or "").strip()
            if expected_hash and expected_hash != actual_agg_hash:
                # Also accept raw single-file sha256 when source is a single .eprj3 archive
                single_sha = _sha256_file(src_path) if src_path.is_file() else ""
                if expected_hash != single_sha:
                    raise RuntimeError(
                        f"ARCHIVE_HASH_MISMATCH for {pid}: expected={expected_hash}, actual={actual_agg_hash}"
                    )

            iso_eprj3 = clone_project_isolated(src_path, troot / pid / "iso")
            audit_res = audit_project(
                iso_eprj3,
                work_dir=troot / pid / "audit",
                mode="offline",
                mc_trials=mc_trials,
                validate_format=validate_format,
                check_decoupling=True,
                require_high_precision=False,
                parts_path=parts_path,
            )
            native_nl = extract_native_netlist_esch2(iso_eprj3.parent, catalog=cat)

            after_hashes = compute_source_hashes(src_path)
            immutable = before_hashes == after_hashes
            if not immutable:
                all_immutable = False

            found_codes = [d["code"] for d in (audit_res.get("defects") or [])]
            predicted_defective = audit_res.get("overall_status") != "PASS"
            gt = entry.get("human_ground_truth_labels") or {}
            gt_defective = bool(gt.get("has_analog_defect", False))
            erc_baseline = int(entry.get("erc_drc_baseline_defects", 0))

            if gt_defective and predicted_defective:
                outcome = "TP"
                tp += 1
            elif gt_defective and not predicted_defective:
                outcome = "FN"
                fn += 1
            elif (not gt_defective) and predicted_defective:
                outcome = "FP"
                fp += 1
            else:
                outcome = "TN"
                tn += 1

            erc_missed_caught = (erc_baseline == 0) and gt_defective and predicted_defective and (len(found_codes) > 0)
            c_rec = {
                "project_id": pid,
                "title": str(entry.get("title", pid)),
                "spdx_license": str(entry.get("spdx_license", "")),
                "source_immutable": immutable,
                "pages": len(native_nl.get("pages") or []),
                "erc_drc_baseline_defects": erc_baseline,
                "ground_truth_defective": gt_defective,
                "predicted_defective": predicted_defective,
                "outcome": outcome,
                "found_defect_codes": found_codes,
                "erc_missed_afe_caught": erc_missed_caught,
            }
            case_reports.append(c_rec)
            if erc_missed_caught:
                erc_missed_cases.append(
                    {
                        "project_id": pid,
                        "title": c_rec["title"],
                        "erc_drc_baseline_defects": erc_baseline,
                        "afe_pilot_caught_codes": found_codes,
                        "reviewer_notes": str(gt.get("reviewer_notes", "")),
                    }
                )

    pos = tp + fn
    neg = tn + fp
    recall = round(tp / pos * 100.0, 2) if pos > 0 else None
    precision = round(tp / (tp + fp) * 100.0, 2) if (tp + fp) > 0 else None
    fpr = round(fp / neg * 100.0, 2) if neg > 0 else None

    report = {
        "schema_version": "3.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "COMPLETED",
        "ruleset_integrity": integrity,
        "summary": {
            "total_projects": len(case_reports),
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
            "recall_pct": recall,
            "precision_pct": precision,
            "false_positive_rate_pct": fpr,
            "erc_missed_afe_caught_count": len(erc_missed_cases),
            "all_sources_immutable": all_immutable,
        },
        "projects": case_reports,
        "erc_missed_afe_caught_cases": erc_missed_cases,
    }
    (out_dir / "blind_benchmark_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-registered community .eprj3 blind benchmark CLI.")
    parser.add_argument("--freeze", action="store_true", help="Freeze current ruleset SHA-256 fingerprint into manifest.")
    parser.add_argument("--run", action="store_true", help="Run read-only blind benchmark against a pre-registered manifest.")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--out-dir", type=Path, default=PROJECT_ROOT / "outputs" / "community_blind_run")
    parser.add_argument("--allow-unfrozen-dev", action="store_true")
    args = parser.parse_args()

    if args.freeze:
        m = freeze_manifest(manifest_path=args.manifest)
        fp = m["frozen_ruleset"]["ruleset_fingerprint_sha256"]
        print(f"[S3-BLIND-FREEZE] Status={m['status']} | Files={m['frozen_ruleset']['file_count']} | SHA256={fp[:16]}...")
        return 0
    if args.run:
        r = run_blind_benchmark(args.manifest, out_dir=args.out_dir, allow_unfrozen_dev=args.allow_unfrozen_dev)
        print(f"[S3-BLIND-RUN] Status={r['status']} | Projects={r['summary']['total_projects']} | RulesetOK={r['ruleset_integrity']['ok']}")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
