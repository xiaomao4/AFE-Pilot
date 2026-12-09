"""Offline unit tests for engine.visual_auditor (no JLCEDA GUI required)."""

from __future__ import annotations

import copy
from pathlib import Path

import matplotlib.image as mpimg
import numpy as np

from engine.visual_auditor import (
    AuditConfig,
    analyze_pcb_image,
    audit_pcb,
    estimate_text_bbox_mm,
    find_safe_decap_position,
)


def _make_clean_board_meta() -> dict:
    """Build a minimal 50x40mm AFE PCB metadata fixture that passes all visual rules."""
    return {
        "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2, "bottom_gnd_pour": True},
        "drc_summary": {"state": "passed", "total_count": 0, "failed_items": 0, "unrouted_ratlines": 0},
        "components": [
            {
                "primitive_id": "u1_id",
                "designator": "U1",
                "value": "MCP6002",
                "footprint": "SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL",
                "x_mm": 27.0,
                "y_mm": 21.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "8", "net": "VCC", "layer": 1, "x_mm": 25.095, "y_mm": 23.6},
                    {"pad_number": "4", "net": "GND", "layer": 1, "x_mm": 28.905, "y_mm": 18.4},
                    {"pad_number": "1", "net": "S1_OUT", "layer": 1, "x_mm": 25.095, "y_mm": 18.4},
                ],
            },
            {
                "primitive_id": "cdec_id",
                "designator": "C_DEC",
                "value": "100nF",
                "footprint": "C0805",
                "x_mm": 24.5,
                "y_mm": 27.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "GND", "layer": 1, "x_mm": 23.5, "y_mm": 27.0},
                    {"pad_number": "2", "net": "VCC", "layer": 1, "x_mm": 25.5, "y_mm": 27.0},
                ],
            },
            {
                "primitive_id": "jpwr_id",
                "designator": "J_PWR",
                "value": "PWR_5V",
                "footprint": "HDR-TH_2P-P2.54-V-M",
                "x_mm": 5.0,
                "y_mm": 31.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "VCC", "layer": 12, "x_mm": 3.73, "y_mm": 31.0},
                    {"pad_number": "2", "net": "GND", "layer": 12, "x_mm": 6.27, "y_mm": 31.0},
                ],
            },
            {
                "primitive_id": "jin_id",
                "designator": "J_IN",
                "value": "VIN_PORT",
                "footprint": "HDR-TH_2P-P2.54-V-M",
                "x_mm": 5.0,
                "y_mm": 12.0,
                "rotation": 0,
                "pads": [
                    {"pad_number": "1", "net": "VIN", "layer": 12, "x_mm": 3.73, "y_mm": 12.0},
                    {"pad_number": "2", "net": "GND", "layer": 12, "x_mm": 6.27, "y_mm": 12.0},
                ],
            },
        ],
        "designator_silkscreens": [
            {
                "primitive_id": "attr_u1",
                "parent_primitive_id": "u1_id",
                "designator": "U1",
                "text": "U1",
                "x_mm": 22.0,
                "y_mm": 21.0,
                "font_size_mil": 40,
                "line_width_mil": 5,
                "align_mode": 5,
                "rotation": 0,
            },
            {
                "primitive_id": "attr_cdec",
                "parent_primitive_id": "cdec_id",
                "designator": "C_DEC",
                "text": "C_DEC",
                "x_mm": 24.5,
                "y_mm": 29.2,
                "font_size_mil": 40,
                "line_width_mil": 5,
                "align_mode": 5,
                "rotation": 0,
            },
            {
                "primitive_id": "attr_jpwr",
                "parent_primitive_id": "jpwr_id",
                "designator": "J_PWR",
                "text": "J_PWR",
                "x_mm": 5.0,
                "y_mm": 33.8,
                "font_size_mil": 40,
                "line_width_mil": 5,
                "align_mode": 5,
                "rotation": 0,
            },
            {
                "primitive_id": "attr_jin",
                "parent_primitive_id": "jin_id",
                "designator": "J_IN",
                "text": "J_IN",
                "x_mm": 5.0,
                "y_mm": 14.8,
                "font_size_mil": 40,
                "line_width_mil": 5,
                "align_mode": 5,
                "rotation": 0,
            },
        ],
        "silkscreen_texts": [
            {"primitive_id": "s1", "text": "+5V", "x_mm": 3.4, "y_mm": 28.4, "font_size_mil": 34, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "s2", "text": "GND", "x_mm": 7.0, "y_mm": 28.4, "font_size_mil": 34, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "s3", "text": "VIN", "x_mm": 3.4, "y_mm": 9.4, "font_size_mil": 34, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
            {"primitive_id": "s4", "text": "GND", "x_mm": 7.0, "y_mm": 9.4, "font_size_mil": 34, "line_width_mil": 5, "align_mode": 5, "rotation": 0},
        ],
        "vias": [],
    }


def test_clean_board_passes_visual_audit() -> None:
    meta = _make_clean_board_meta()
    report = audit_pcb(meta)
    assert report["status"] == "PASS", f"Unexpected issues: {report['issues']}"
    assert report["score"] == 100
    assert report["issue_count"] == 0
    assert report["checklist_summary"]["silkscreen"]["passed"] is True
    assert report["checklist_summary"]["analog_layout"]["passed"] is True
    assert report["checklist_summary"]["port_readability"]["passed"] is True


def test_detects_all_three_defect_categories_and_generates_valid_fixes() -> None:
    meta = _make_clean_board_meta()

    # 1. Inject SILK_ON_PAD on U1 (right onto Pin 8 VCC pad)
    meta["designator_silkscreens"][0]["x_mm"] = 25.1
    meta["designator_silkscreens"][0]["y_mm"] = 23.6

    # 2. Inject SILK_OUT_OF_BOARD on J_PWR
    meta["designator_silkscreens"][2]["x_mm"] = 0.2
    meta["designator_silkscreens"][2]["y_mm"] = 39.8

    # 3. Inject DECAP_TOO_FAR (~19.5 mm away from U1.VCC)
    meta["components"][1]["x_mm"] = 42.5
    meta["components"][1]["y_mm"] = 33.5
    meta["components"][1]["pads"][0]["x_mm"] = 41.5
    meta["components"][1]["pads"][0]["y_mm"] = 33.5
    meta["components"][1]["pads"][1]["x_mm"] = 43.5
    meta["components"][1]["pads"][1]["y_mm"] = 33.5

    # 4. Inject PORT_SKEWED (15 deg) & remove port labels
    meta["components"][3]["rotation"] = 15.0
    meta["silkscreen_texts"] = []

    report = audit_pcb(meta)
    assert report["status"] == "FAIL"
    assert report["score"] < 50

    rule_ids = {iss["rule_id"] for iss in report["issues"]}
    assert "SILK_ON_PAD" in rule_ids
    assert "SILK_OUT_OF_BOARD" in rule_ids
    assert "DECAP_TOO_FAR" in rule_ids
    assert "PORT_SKEWED" in rule_ids
    assert "PORT_LABEL_MISSING" in rule_ids

    # Verify CLI fix actions are well-formed and move C_DEC back within <= 5.0 mm
    decap_issue = next(iss for iss in report["issues"] if iss["rule_id"] == "DECAP_TOO_FAR")
    act = decap_issue["cli_fix_action"]
    assert act["action"] == "MOVE_COMPONENT_AND_REROUTE"
    assert act["expected_distance_mm"] <= 5.0

    # Verify silkscreen solver moves U1 silk off the pad
    u1_issue = next(iss for iss in report["issues"] if iss["rule_id"] == "SILK_ON_PAD" and iss["target"] == "U1")
    u1_fix = u1_issue["cli_fix_action"]
    assert u1_fix["action"] == "MOVE_ATTRIBUTE_SILKSCREEN"
    new_box = estimate_text_bbox_mm(
        "U1",
        u1_fix["x_mm"],
        u1_fix["y_mm"],
        font_size_mil=u1_fix["font_size_mil"],
        line_width_mil=u1_fix["line_width_mil"],
        align_mode=u1_fix["align_mode"],
        rotation_deg=u1_fix["rotation"],
    )
    assert new_box.x_min >= 0.5 and new_box.y_min >= 0.5


def test_pixel_visual_analyzer_detects_outline_and_yellow_on_red_overlap(tmp_path: Path) -> None:
    meta = _make_clean_board_meta()
    # Synthesize a 500x400 JLCEDA-colored image: black bg, magenta board outline, red pad, yellow silk overlapping it
    img = np.zeros((440, 540, 3), dtype=np.float32)
    # Magenta outline from x=20..520, y=20..420 (10 px per mm for 50x40 mm board)
    img[20:23, 20:521] = [1.0, 0.0, 1.0]
    img[418:421, 20:521] = [1.0, 0.0, 1.0]
    img[20:421, 20:23] = [1.0, 0.0, 1.0]
    img[20:421, 518:521] = [1.0, 0.0, 1.0]

    # Place U1 silk right onto U1 Pin 8 (25.1, 23.6 mm -> px x=271, y=184)
    meta["designator_silkscreens"][0]["x_mm"] = 25.1
    meta["designator_silkscreens"][0]["y_mm"] = 23.6
    # Draw red pad around (271, 184) and yellow silk crossing right over it (TRUE pad overlap)
    img[175:195, 263:279] = [1.0, 0.0, 0.0]
    img[180:188, 260:285] = [1.0, 0.8, 0.0]

    # Also draw a red solder-masked copper trace under C_DEC silk (24.5, 29.2 mm -> px x=265, y=128)
    # where NO pad or via exists -> MUST NOT false-flag!
    img[124:132, 240:290] = [1.0, 0.0, 0.0]
    img[125:131, 248:282] = [1.0, 0.8, 0.0]

    png_path = tmp_path / "synth_top.png"
    mpimg.imsave(str(png_path), img)

    vis = analyze_pcb_image(png_path, meta)
    assert vis["available"] is True
    assert vis["board_outline_detected"] is True
    assert vis["total_silk_pad_via_contact_pixels"] > 20
    assert vis["visual_overlap_flagged_count"] == 1
    assert vis["silk_over_masked_trace_pixels"] > 0
    u1_check = next(c for c in vis["silk_item_visual_checks"] if c["text"] == "U1")
    assert u1_check["visual_overlap_flagged"] is True
    assert u1_check["pad_via_contact_pixels"] > 20
    cdec_check = next(c for c in vis["silk_item_visual_checks"] if c["text"] == "C_DEC")
    assert cdec_check["visual_overlap_flagged"] is False
    assert cdec_check["pad_via_contact_pixels"] == 0


def test_find_safe_decap_position_respects_distance_and_clearance() -> None:
    meta = copy.deepcopy(_make_clean_board_meta())
    cfg = AuditConfig(max_decap_distance_mm=5.0)
    sol = find_safe_decap_position(meta, meta["components"][1], meta["components"][0], cfg)
    assert sol["expected_distance_mm"] <= 4.5
    assert 3.0 <= sol["x_mm"] <= 47.0
    assert 3.0 <= sol["y_mm"] <= 37.0
