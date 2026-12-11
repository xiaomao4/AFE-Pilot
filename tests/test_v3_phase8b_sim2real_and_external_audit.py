"""End-to-end regression tests for AFE-Pilot v2.0 Phase 8B:
  1. Dual-Board Sim-to-Real real Gerber/BOM/CPL manufacturing pack validation (Board A vs Board B)
  2. Negative fault-injection tests proving manufacturing validator catches missing layers / OOB CPL / blank LCSC / missing TP
  3. External `.eprj3` ZIP archive read-only SHA-256 isolation + reverse audit & auto-refactor (zero memory/catalog pollution)
  4. External `.eprj3` multi-file folder SHA-256 guard + Zip-Slip path traversal defense
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import zipfile

import pytest

from engine.audit_refactor import create_sample_eprj3_project, run_audit_and_refactor
from engine.project_auditor import clone_project_isolated, compute_source_hashes
from engine.sim_to_real_pack import (
    DEFAULT_BENCH_CHECKLIST_MD,
    DEFAULT_BOARD_A_DIR,
    DEFAULT_BOARD_B_DIR,
    DEFAULT_PACK_REPORT_JSON,
    run_sim_to_real_pack,
    validate_manufacturing_pack,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEAK_PATTERNS = [
    re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE),
    re.compile(r"[A-Za-z]:[/\\]ProgramData[/\\]", re.IGNORECASE),
    re.compile(r"file:///", re.IGNORECASE),
]


def _assert_no_path_leaks(text: str, label: str) -> None:
    for pat in LEAK_PATTERNS:
        m = pat.search(text)
        assert m is None, f"Local absolute path leak in {label}: {m.group(0)!r}"


def test_sim_to_real_dual_boards_real_gerber_bom_cpl_validation(tmp_path: Path) -> None:
    """Verify real CLI-generated Board A (LM358+X7R) and Board B (MCP6002+C0G+4xTP_*) packs pass all 5 gates."""
    rep = run_sim_to_real_pack(
        mode="verify",
        report_json=tmp_path / "sim2real_report.json",
        checklist_md=tmp_path / "sim2real_checklist.md",
    )
    assert rep["overall_status"] == "PASS", f"Sim-to-Real pack failed: {rep}"

    ba = rep["board_a_before"]
    bb = rep["board_b_after"]
    assert ba["manufacturing_validation"]["status"] == "PASS"
    assert bb["manufacturing_validation"]["status"] == "PASS"

    # Board A: LM358 non-R2R clipping control
    assert ba["spice_benchmark"]["opamp"] == "LM358"
    assert ba["spice_benchmark"]["clipping_top"] is True
    assert ba["spice_benchmark"]["thd_pct"] > 15.0
    assert ba["manufacturing_validation"]["counts"]["gerber_files"] >= 10
    assert ba["manufacturing_validation"]["counts"]["test_points"] == 0

    # Board B: MCP6002 + C0G + 4 forced TP_* test points
    assert bb["spice_benchmark"]["opamp"] == "MCP6002"
    assert bb["spice_benchmark"]["clipping_top"] is False
    assert bb["spice_benchmark"]["thd_pct"] < 1.0
    assert bb["manufacturing_validation"]["counts"]["gerber_files"] >= 10
    assert bb["manufacturing_validation"]["counts"]["test_points"] == 4

    # Domestic alt TP5552 drop-in BOM exists on Board B
    dom_bom = DEFAULT_BOARD_B_DIR / "manufacturing" / "bom_jlc_smt_domestic_tp5552.csv"
    assert dom_bom.exists()
    dom_txt = dom_bom.read_text(encoding="utf-8")
    assert "TP5552" in dom_txt and "C139523" in dom_txt

    # Committed report & bench checklist exist and leak zero local absolute paths
    assert DEFAULT_PACK_REPORT_JSON.exists()
    assert DEFAULT_BENCH_CHECKLIST_MD.exists()
    _assert_no_path_leaks(DEFAULT_PACK_REPORT_JSON.read_text(encoding="utf-8"), "sim_to_real_pack_report.json")
    chk_txt = DEFAULT_BENCH_CHECKLIST_MD.read_text(encoding="utf-8")
    _assert_no_path_leaks(chk_txt, "sim_to_real_bench_checklist.md")
    for tok in ("TP_GND", "TP_VBIAS", "TP_S1", "TP_VOUT", "LM358", "MCP6002", "TP5552", "diagnose_bench_measurements"):
        assert tok in chk_txt, f"Missing token {tok!r} in sim_to_real_bench_checklist.md"


def test_manufacturing_pack_validator_rejects_injected_defects(tmp_path: Path) -> None:
    """Prove the 5-gate manufacturing validator rejects missing Gerber layers, OOB CPL, blank LCSC, and missing TP."""
    assert DEFAULT_BOARD_B_DIR.exists()

    # 1. Missing Gerber outline layer (.GKO)
    d1 = tmp_path / "bad_gerber"
    shutil.copytree(DEFAULT_BOARD_B_DIR, d1)
    gz = d1 / "manufacturing" / "gerber.zip"
    tmp_gz = d1 / "manufacturing" / "gerber_tmp.zip"
    with zipfile.ZipFile(gz, "r") as zin, zipfile.ZipFile(tmp_gz, "w") as zout:
        for item in zin.infolist():
            if Path(item.filename).name != "Gerber_BoardOutlineLayer.GKO":
                zout.writestr(item, zin.read(item.filename))
    tmp_gz.replace(gz)
    v1 = validate_manufacturing_pack(
        d1, expected_opamp="MCP6002", expected_opamp_lcsc="C116706", expected_filter_dielectric="C0G", require_test_points=True
    )
    assert v1["status"] == "FAIL" and v1["checks"]["gerber_zip_valid"] is False

    # 2. Out-of-board CPL coordinate (58.5mm > 50mm)
    d2 = tmp_path / "bad_cpl"
    shutil.copytree(DEFAULT_BOARD_B_DIR, d2)
    cpl_p = d2 / "manufacturing" / "cpl_utf8.csv"
    lines = cpl_p.read_text(encoding="utf-8-sig").splitlines()
    for idx in range(1, len(lines)):
        if '"U1"' in lines[idx] or lines[idx].startswith("U1\t"):
            parts = lines[idx].split("\t")
            parts[3] = '"58.5mm"'
            lines[idx] = "\t".join(parts)
            break
    cpl_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    v2 = validate_manufacturing_pack(
        d2, expected_opamp="MCP6002", expected_opamp_lcsc="C116706", expected_filter_dielectric="C0G", require_test_points=True
    )
    assert v2["status"] == "FAIL" and v2["checks"]["cpl_valid"] is False

    # 3. Blank LCSC Part # in SMT BOM
    d3 = tmp_path / "bad_bom_lcsc"
    shutil.copytree(DEFAULT_BOARD_B_DIR, d3)
    bom_p = d3 / "manufacturing" / "bom_jlc_smt.csv"
    rows = list(csv.DictReader(bom_p.open("r", encoding="utf-8")))
    for r in rows:
        if r["Designator"] == "R_F":
            r["LCSC Part #"] = ""
    with bom_p.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    v3 = validate_manufacturing_pack(
        d3, expected_opamp="MCP6002", expected_opamp_lcsc="C116706", expected_filter_dielectric="C0G", require_test_points=True
    )
    assert v3["status"] == "FAIL" and v3["checks"]["bom_valid"] is False

    # 4. Missing mandatory TP_VOUT on Board B
    d4 = tmp_path / "bad_missing_tp"
    shutil.copytree(DEFAULT_BOARD_B_DIR, d4)
    bom_p4 = d4 / "manufacturing" / "bom_jlc_smt.csv"
    rows4 = [r for r in csv.DictReader(bom_p4.open("r", encoding="utf-8")) if r["Designator"] != "TP_VOUT"]
    with bom_p4.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows4[0].keys()))
        w.writeheader()
        w.writerows(rows4)
    v4 = validate_manufacturing_pack(
        d4, expected_opamp="MCP6002", expected_opamp_lcsc="C116706", expected_filter_dielectric="C0G", require_test_points=True
    )
    assert v4["status"] == "FAIL" and v4["checks"]["bom_valid"] is False


def test_external_eprj3_zip_archive_readonly_isolation_and_refactor(tmp_path: Path) -> None:
    """Audit & auto-refactor a real-structured external `.eprj3` ZIP archive with strict SHA-256 immutability."""
    mem_path = PROJECT_ROOT / "memory" / "lessons_learned.json"
    parts_path = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
    mem_before = mem_path.read_bytes()
    parts_before = parts_path.read_bytes()

    # Build an external multi-file `.eprj3` project folder and archive it as a single `.eprj3` ZIP file
    raw_proj = create_sample_eprj3_project(
        tmp_path / "ext_raw",
        project_name="external-legacy-afe",
        opamp_key="LM358",
        vcc_v=5.0,
        filter_cap_dielectric="X7R",
        resistor_5pct=True,
        include_bad_u_question_tp=True,
        include_all_valid_tps=False,
    )
    raw_dir = raw_proj.parent
    (raw_dir / "pcb").mkdir(exist_ok=True)
    (raw_dir / "pcb" / "PCB1.epcb2").write_text('["DOCTYPE","PCB","1.0"]\n', encoding="utf-8")
    (raw_dir / "eprj3-intro.md").write_text("# External Legacy AFE Project\n", encoding="utf-8")

    ext_zip = tmp_path / "external_legacy_afe.eprj3"
    with zipfile.ZipFile(ext_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(raw_dir.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=f"external-legacy-afe/{p.relative_to(raw_dir).as_posix()}")

    zip_sha_before = hashlib.sha256(ext_zip.read_bytes()).hexdigest()

    rep = run_audit_and_refactor(
        ext_zip,
        work_root=tmp_path / "iso_work",
        mode="offline",
        mc_trials=15,
        validate_format=True,
        memory_path=tmp_path / "iso_memory.json",
        out_report_json=tmp_path / "ext_audit_report.json",
        out_summary_md=tmp_path / "ext_audit_summary.md",
        out_plot_png=tmp_path / "ext_audit_plot.png",
    )

    zip_sha_after = hashlib.sha256(ext_zip.read_bytes()).hexdigest()
    assert zip_sha_before == zip_sha_after
    assert rep["source_immutable_verified"] is True
    assert rep["before_audit"]["overall_status"] == "FAIL"
    assert rep["before_audit"]["defect_count"] >= 5
    assert rep["final_status"] == "PASS"
    assert rep["after_audit"]["defect_count"] == 0
    assert rep["after_audit"]["red_team"]["score_100"] == 100
    assert rep["after_audit"]["visual_audit"]["score_100"] == 100
    assert rep["after_audit"]["format_validate"]["ok"] is True

    # Strict isolation: repo memory and parts catalog must remain byte-for-byte unchanged
    assert mem_path.read_bytes() == mem_before
    assert parts_path.read_bytes() == parts_before


def test_external_eprj3_folder_and_zip_slip_guard(tmp_path: Path) -> None:
    """Verify folder-based external project full-tree SHA-256 hashing and Zip-Slip path traversal rejection."""
    raw_proj = create_sample_eprj3_project(
        tmp_path / "ext_folder",
        project_name="ext-folder-check",
        opamp_key="MCP6002",
        vcc_v=5.0,
        filter_cap_dielectric="C0G",
        resistor_5pct=False,
        include_bad_u_question_tp=False,
        include_all_valid_tps=True,
    )
    (raw_proj.parent / "eprj3-intro.md").write_text("# Folder fixture\n", encoding="utf-8")
    h1 = compute_source_hashes(raw_proj)
    cloned = clone_project_isolated(raw_proj, tmp_path / "clones", clone_prefix="ext-check")
    h2 = compute_source_hashes(raw_proj)
    assert h1 == h2
    assert cloned.exists() and cloned.parent != raw_proj.parent
    assert (cloned.parent / "eprj3-intro.md").exists()

    # Zip-Slip archive must be strictly rejected
    bad_zip = tmp_path / "evil_slip.eprj3"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "malicious")
    with pytest.raises(ValueError, match="Unsafe ZIP|Zip-Slip"):
        clone_project_isolated(bad_zip, tmp_path / "clones")
