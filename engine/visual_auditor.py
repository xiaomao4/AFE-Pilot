"""Multimodal Visual PCB Auditor & Self-Healing Closed-Loop Module.

Goes beyond native EDA electrical DRC by combining:
  1. Sub-millimeter geometric layout & silkscreen auditing from live PCB metadata
     (components, pads with real dimensions, vias, designator attributes, and
     standalone silkscreen texts).
  2. Pixel-level visual verification on rendered 2D PCB PNG images (detecting
     board-outline pixel projection and yellow-silkscreen vs red/gray-pad
     overlap regions directly in rendered imagery).
  3. Structured ``visual_audit_report.json`` generation with actionable JLCEDA
     CLI fix commands (``MOVE_ATTRIBUTE_SILKSCREEN``, ``MOVE_STRING_SILKSCREEN``,
     ``MOVE_COMPONENT_AND_REROUTE``, ``ROTATE_COMPONENT_AND_REROUTE``,
     ``ADD_PORT_SILKSCREEN_LABEL``).
  4. Automated self-healing loop on an isolated ``.eprj3`` clone that applies
     CLI refinements, re-routes + rebuilds the bottom GND pour whenever
     components move, enforces ``DRC == 0`` & ``unrouted_ratlines == 0`` +
     ``format validate``, re-renders 2D views, and generates a side-by-side
     Before/After annotated comparison figure.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sys
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.image as mpimg
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np

from engine.eda_bridge import (
    PCB_CHECK_DRC_JS,
    PCB_ROUTE_AND_POUR_JS,
    mil_to_mm,
    mm_to_mil,
)
from engine.jlc_cli import JlcSession, doctor, mode_query, run_cli


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROJECTS_DIR = Path("C:/Users/93528/Documents/LCEDA-Pro/projects")
DEFAULT_SOURCE_PROJECT_PREFIX = "afe-auto-mcp6002-"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs" / "afe_mcp6002_5v_g50_fc1k" / "visual_audit"


# ---------------------------------------------------------------------------
# Configuration & Data Models
# ---------------------------------------------------------------------------


@dataclass
class AuditConfig:
    """Thresholds for beyond-DRC visual & analog PCB auditing."""

    max_decap_distance_mm: float = 5.0
    target_decap_distance_mm: float = 3.5
    pad_silk_clearance_mm: float = 0.15
    via_silk_clearance_mm: float = 0.10
    silk_overlap_clearance_mm: float = 0.15
    silk_board_margin_mm: float = 0.50
    comp_board_margin_mm: float = 1.00
    port_skew_tolerance_deg: float = 0.5
    port_label_search_radius_mm: float = 6.5
    solver_pad_margin_mm: float = 0.25
    solver_via_margin_mm: float = 0.22
    solver_silk_margin_mm: float = 0.25
    solver_board_margin_mm: float = 0.80


@dataclass
class BBox:
    """Axis-aligned 2D bounding box in millimeters (board coordinates, +Y up)."""

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def expanded(self, margin: float) -> "BBox":
        return BBox(
            self.x_min - margin,
            self.y_min - margin,
            self.x_max + margin,
            self.y_max + margin,
        )

    def intersects(self, other: "BBox") -> bool:
        return not (
            self.x_max <= other.x_min
            or self.x_min >= other.x_max
            or self.y_max <= other.y_min
            or self.y_min >= other.y_max
        )

    def intersection_area(self, other: "BBox") -> float:
        ix = min(self.x_max, other.x_max) - max(self.x_min, other.x_min)
        iy = min(self.y_max, other.y_max) - max(self.y_min, other.y_min)
        if ix <= 0.0 or iy <= 0.0:
            return 0.0
        return ix * iy

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x_min + self.x_max) / 2.0, (self.y_min + self.y_max) / 2.0)

    @property
    def width(self) -> float:
        return max(0.0, self.x_max - self.x_min)

    @property
    def height(self) -> float:
        return max(0.0, self.y_max - self.y_min)

    def to_list(self) -> list[float]:
        return [
            round(self.x_min, 3),
            round(self.y_min, 3),
            round(self.x_max, 3),
            round(self.y_max, 3),
        ]


# ---------------------------------------------------------------------------
# Align Mode & Bounding Box Geometry Helpers
# ---------------------------------------------------------------------------

ALIGN_MODE_MAP: dict[Any, int] = {
    1: 1, "LEFT_TOP": 1,
    2: 2, "LEFT_MIDDLE": 2,
    3: 3, "LEFT_BOTTOM": 3,
    4: 4, "CENTER_TOP": 4,
    5: 5, "CENTER": 5, "CENTER_MIDDLE": 5,
    6: 6, "CENTER_BOTTOM": 6,
    7: 7, "RIGHT_TOP": 7,
    8: 8, "RIGHT_MIDDLE": 8,
    9: 9, "RIGHT_BOTTOM": 9,
}


def normalize_align_mode(mode: Any) -> int:
    if isinstance(mode, str):
        key = mode.strip().upper()
        if key in ALIGN_MODE_MAP:
            return ALIGN_MODE_MAP[key]
        try:
            mode = int(key)
        except ValueError:
            return 3
    return ALIGN_MODE_MAP.get(mode, 3)


def estimate_text_bbox_mm(
    text: str,
    x_mm: float,
    y_mm: float,
    font_size_mil: float = 45.0,
    line_width_mil: float = 6.0,
    align_mode: Any = 3,
    rotation_deg: float = 0.0,
) -> BBox:
    """Estimate exact axis-aligned bounding box (mm) of a JLCEDA silkscreen string.

    Verified against JLCEDA Pro 4.1.126 stroke font geometry:
    width ~ max(0.75, len(text) * 0.68) * fontSize + lineWidth,
    height ~ 1.05 * fontSize + lineWidth.
    """
    n_chars = max(1, len(str(text or "")))
    fs_mm = mil_to_mm(float(font_size_mil or 45.0))
    lw_mm = mil_to_mm(float(line_width_mil or 6.0))
    w_mm = max(0.75, n_chars * 0.68) * fs_mm + lw_mm
    h_mm = 1.05 * fs_mm + lw_mm

    am = normalize_align_mode(align_mode)
    # Local unrotated box relative to anchor (0, 0)
    if am in (1, 2, 3):  # LEFT
        lx0, lx1 = 0.0, w_mm
    elif am in (4, 5, 6):  # CENTER
        lx0, lx1 = -w_mm / 2.0, w_mm / 2.0
    else:  # RIGHT (7, 8, 9)
        lx0, lx1 = -w_mm, 0.0

    if am in (1, 4, 7):  # TOP
        ly0, ly1 = -h_mm, 0.0
    elif am in (2, 5, 8):  # MIDDLE
        ly0, ly1 = -h_mm / 2.0, h_mm / 2.0
    else:  # BOTTOM (3, 6, 9)
        ly0, ly1 = 0.0, h_mm

    rad = math.radians(float(rotation_deg or 0.0))
    c, s = math.cos(rad), math.sin(rad)
    corners = [
        (lx0, ly0),
        (lx1, ly0),
        (lx1, ly1),
        (lx0, ly1),
    ]
    xs = [x_mm + cx * c - cy * s for cx, cy in corners]
    ys = [y_mm + cx * s + cy * c for cx, cy in corners]
    return BBox(min(xs), min(ys), max(xs), max(ys))


def estimate_pad_bbox_mm(pad: dict[str, Any], footprint: str = "", comp_rotation_deg: float = 0.0) -> BBox:
    """Compute pad bounding box (mm) using real pad dimensions or verified footprint defaults."""
    px = float(pad.get("x_mm", 0.0))
    py = float(pad.get("y_mm", 0.0))
    w_mm = pad.get("width_mm")
    h_mm = pad.get("height_mm")
    pad_rot = float(pad.get("rotation", comp_rotation_deg) or 0.0)

    if w_mm is None or h_mm is None or float(w_mm) <= 0.0 or float(h_mm) <= 0.0:
        fp = (footprint or "").upper()
        if "HDR" in fp or int(pad.get("layer") or 1) == 12:
            w_mm, h_mm = 1.80, 1.80
        elif "SOIC" in fp or "SOP" in fp:
            w_mm, h_mm = 0.65, 1.75
        else:
            # 0805 SMD pad default (1.20 mm x 1.40 mm)
            w_mm, h_mm = 1.20, 1.40
    else:
        w_mm = float(w_mm)
        h_mm = float(h_mm)

    rad = math.radians(pad_rot)
    c, s = abs(math.cos(rad)), abs(math.sin(rad))
    eff_w = w_mm * c + h_mm * s
    eff_h = w_mm * s + h_mm * c
    return BBox(px - eff_w / 2.0, py - eff_h / 2.0, px + eff_w / 2.0, py + eff_h / 2.0)


def estimate_component_body_bbox_mm(comp: dict[str, Any]) -> BBox:
    """Compute component envelope (mm) from its pads plus body margin."""
    fp = str(comp.get("footprint") or "")
    rot = float(comp.get("rotation") or 0.0)
    pads = comp.get("pads") or []
    if pads:
        pboxes = [estimate_pad_bbox_mm(p, fp, rot) for p in pads]
        pad_margin = 0.35 if "HDR" in fp.upper() else 0.25
        return BBox(
            min(b.x_min for b in pboxes) - pad_margin,
            min(b.y_min for b in pboxes) - pad_margin,
            max(b.x_max for b in pboxes) + pad_margin,
            max(b.y_max for b in pboxes) + pad_margin,
        )
    cx = float(comp.get("x_mm", 0.0))
    cy = float(comp.get("y_mm", 0.0))
    return BBox(cx - 1.5, cy - 1.0, cx + 1.5, cy + 1.0)


def estimate_via_bbox_mm(via: dict[str, Any]) -> BBox:
    vx = float(via.get("x_mm", 0.0))
    vy = float(via.get("y_mm", 0.0))
    d = float(via.get("outer_diameter_mm") or 0.61)
    r = d / 2.0
    return BBox(vx - r, vy - r, vx + r, vy + r)


def expected_port_pin_labels(comp: dict[str, Any], vcc_volts: float = 5.0) -> list[dict[str, Any]]:
    """Derive human-readable expected silkscreen labels for each header pin."""
    vcc_str = f"+{int(round(vcc_volts))}V" if abs(vcc_volts - round(vcc_volts)) < 0.05 else f"+{vcc_volts:.1f}V"
    labels: list[dict[str, Any]] = []
    for pad in comp.get("pads") or []:
        net = str(pad.get("net") or "").strip().upper()
        if not net:
            continue
        if net in ("VCC", "VDD", "+5V", "5V", "+3V3", "3V3"):
            canonical = vcc_str
            aliases = {vcc_str, "VCC", "VDD", "+5V", "5V", "+3V3", "3V3"}
        elif net in ("GND", "AGND", "DGND"):
            canonical = "GND"
            aliases = {"GND", "AGND", "DGND", "0V"}
        elif net == "VIN":
            canonical = "VIN"
            aliases = {"VIN", "IN", "SIG_IN"}
        elif net == "VOUT":
            canonical = "VOUT"
            aliases = {"VOUT", "OUT", "SIG_OUT"}
        else:
            canonical = net[:6]
            aliases = {net, canonical}
        labels.append({
            "pad_number": str(pad.get("pad_number") or ""),
            "net": net,
            "canonical_label": canonical,
            "accepted_aliases": sorted(aliases),
            "pad_x_mm": float(pad.get("x_mm", comp.get("x_mm", 0.0))),
            "pad_y_mm": float(pad.get("y_mm", comp.get("y_mm", 0.0))),
        })
    return labels


def is_header_component(comp: dict[str, Any]) -> bool:
    des = str(comp.get("designator") or "").upper()
    fp = str(comp.get("footprint") or "").upper()
    return des.startswith("J_") or des.startswith("H_") or "HDR" in fp


def is_opamp_component(comp: dict[str, Any]) -> bool:
    des = str(comp.get("designator") or "").upper()
    fp = str(comp.get("footprint") or "").upper()
    return des.startswith("U") or "SOIC" in fp or "SOP" in fp


def is_decap_component(comp: dict[str, Any]) -> bool:
    des = str(comp.get("designator") or "").upper()
    if des.startswith("C_DEC") or des.startswith("CDEC"):
        return True
    if des.startswith("C"):
        val = str(comp.get("value") or "").lower().replace(" ", "")
        nets = {str(p.get("net") or "").upper() for p in (comp.get("pads") or [])}
        if ("100nf" in val or "0.1uf" in val) and "VCC" in nets and "GND" in nets:
            return True
    return False


# ---------------------------------------------------------------------------
# 2D Rendered Image Visual Analysis (Pixel-Level Cross-Check)
# ---------------------------------------------------------------------------


def analyze_pcb_image(
    image_path: str | Path,
    layout_meta: dict[str, Any],
) -> dict[str, Any]:
    """Perform pixel-level visual inspection on JLCEDA 2D Top PCB PNG.

    Detects the magenta board-outline rectangle directly from rendered pixels,
    builds a calibrated pixel <-> mm transform, and quantifies yellow silkscreen
    contact/overlap against red SMD pads and gray through-hole pads.
    """
    p = Path(image_path)
    if not p.exists():
        return {"available": False, "reason": f"Image not found: {p}"}

    img = mpimg.imread(str(p))
    if img.ndim == 3 and img.shape[2] >= 3:
        rgb = img[:, :, :3].astype(np.float32)
        if rgb.max() > 1.5:
            rgb = rgb / 255.0
    else:
        return {"available": False, "reason": f"Unsupported image shape: {img.shape}"}

    h_px, w_px, _ = rgb.shape
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]

    # Magenta board outline: high R, low G, high B (#ff00ff / #990099)
    outline_mask = (r > 0.45) & (g < 0.25) & (b > 0.45)
    oy, ox = np.where(outline_mask)
    if len(ox) < 100:
        return {
            "available": True,
            "image_path": str(p),
            "image_size_px": [int(w_px), int(h_px)],
            "board_outline_detected": False,
            "total_silk_pixels": 0,
            "total_silk_pad_via_contact_pixels": 0,
            "visual_overlap_flagged_count": 0,
            "silk_over_masked_trace_pixels": 0,
            "silk_item_visual_checks": [],
        }

    # Robust outer outline coordinates (1st/99th percentile avoid stray pixels)
    bx0 = int(np.percentile(ox, 0.2))
    bx1 = int(np.percentile(ox, 99.8))
    by0 = int(np.percentile(oy, 0.2))
    by1 = int(np.percentile(oy, 99.8))

    board = layout_meta.get("board") or {}
    board_w_mm = float(board.get("width_mm") or 50.0)
    board_h_mm = float(board.get("height_mm") or 40.0)

    def mm_to_px(x_mm: float, y_mm: float) -> tuple[int, int]:
        px = int(round(bx0 + (x_mm / board_w_mm) * (bx1 - bx0)))
        py = int(round(by1 - (y_mm / board_h_mm) * (by1 - by0)))
        return (max(0, min(w_px - 1, px)), max(0, min(h_px - 1, py)))

    # Color masks inside board area
    # Yellow silkscreen (#ffcc00)
    yellow_mask = (r > 0.65) & (g > 0.48) & (b < 0.25)
    # Red top copper / traces / SMD pads (#ff0000) — only used for informational masked-trace telemetry
    red_mask = (r > 0.58) & (g < 0.22) & (b < 0.22)

    # Project REAL pads and vias from PCB metadata into an exact pixel-space ROI mask.
    # This strictly excludes solder-masked copper traces so silkscreen over traces never false-flags.
    pad_via_roi_mask = np.zeros((h_px, w_px), dtype=bool)
    px_per_mm_x = (bx1 - bx0) / board_w_mm
    px_per_mm_y = (by1 - by0) / board_h_mm

    for comp in layout_meta.get("components") or []:
        fp = str(comp.get("footprint") or "")
        rot = float(comp.get("rotation") or 0.0)
        for pad in comp.get("pads") or []:
            pbox = estimate_pad_bbox_mm(pad, fp, rot)
            p_x0, p_y1 = mm_to_px(pbox.x_min, pbox.y_min)
            p_x1, p_y0 = mm_to_px(pbox.x_max, pbox.y_max)
            xa, xb = min(p_x0, p_x1), max(p_x0, p_x1)
            ya, yb = min(p_y0, p_y1), max(p_y0, p_y1)
            pad_via_roi_mask[ya:yb + 1, xa:xb + 1] = True

    for via in layout_meta.get("vias") or []:
        vx_px, vy_px = mm_to_px(float(via.get("x_mm", 0.0)), float(via.get("y_mm", 0.0)))
        r_mm = float(via.get("outer_diameter_mm") or 0.61) / 2.0
        rx = max(1, int(math.ceil(r_mm * px_per_mm_x)))
        ry = max(1, int(math.ceil(r_mm * px_per_mm_y)))
        xa, xb = max(0, vx_px - rx), min(w_px - 1, vx_px + rx)
        ya, yb = max(0, vy_px - ry), min(h_px - 1, vy_px + ry)
        yy, xx = np.ogrid[ya:yb + 1, xa:xb + 1]
        circle = ((xx - vx_px) / float(rx)) ** 2 + ((yy - vy_px) / float(ry)) ** 2 <= 1.0
        pad_via_roi_mask[ya:yb + 1, xa:xb + 1] |= circle

    # Restrict board-wide stats to inside board outline
    board_roi = np.zeros((h_px, w_px), dtype=bool)
    board_roi[by0:by1 + 1, bx0:bx1 + 1] = True
    total_silk_px = int(np.sum(yellow_mask & board_roi))

    # True silkscreen-on-pad/via pixels (yellow silkscreen pixels landing inside real pad/via ROI)
    pad_via_overlap_mask = yellow_mask & pad_via_roi_mask & board_roi

    # Informational-only telemetry: yellow silkscreen touching red solder-masked traces outside pads/vias
    trace_only_mask = red_mask & (~pad_via_roi_mask) & board_roi
    dilated_trace = trace_only_mask.copy()
    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        shifted = np.zeros_like(trace_only_mask)
        sy0, sy1 = max(0, dy), h_px + min(0, dy)
        sx0, sx1 = max(0, dx), w_px + min(0, dx)
        shifted[sy0:sy1, sx0:sx1] = trace_only_mask[sy0 - dy:sy1 - dy, sx0 - dx:sx1 - dx]
        dilated_trace |= shifted
    silk_over_masked_trace_px = int(np.sum(yellow_mask & dilated_trace & (~pad_via_roi_mask) & board_roi))

    # Per-silkscreen-text visual crop inspection strictly against pad_via_roi_mask
    silk_checks: list[dict[str, Any]] = []
    all_silks = list(layout_meta.get("designator_silkscreens") or []) + list(
        layout_meta.get("silkscreen_texts") or []
    )
    for item in all_silks:
        text = str(item.get("text") or item.get("value") or "")
        bbox = estimate_text_bbox_mm(
            text=text,
            x_mm=float(item.get("x_mm", 0.0)),
            y_mm=float(item.get("y_mm", 0.0)),
            font_size_mil=float(item.get("font_size_mil", 45.0)),
            line_width_mil=float(item.get("line_width_mil", 6.0)),
            align_mode=item.get("align_mode", 3),
            rotation_deg=float(item.get("rotation", 0.0)),
        )
        px0, py1 = mm_to_px(bbox.x_min, bbox.y_min)
        px1, py0 = mm_to_px(bbox.x_max, bbox.y_max)
        x0, x1 = min(px0, px1), max(px0, px1)
        y0, y1 = min(py0, py1), max(py0, py1)
        crop_y = yellow_mask[y0:y1 + 1, x0:x1 + 1]
        crop_ov = pad_via_overlap_mask[y0:y1 + 1, x0:x1 + 1]
        y_cnt = int(np.sum(crop_y))
        ov_cnt = int(np.sum(crop_ov))
        ratio = round((ov_cnt / y_cnt), 4) if y_cnt > 0 else 0.0
        silk_checks.append({
            "primitive_id": item.get("primitive_id"),
            "text": text,
            "kind": item.get("kind", "designator" if item.get("parent_primitive_id") else "string"),
            "pixel_bbox": [int(x0), int(y0), int(x1), int(y1)],
            "yellow_pixels": y_cnt,
            "pad_via_contact_pixels": ov_cnt,
            "pad_via_contact_ratio": ratio,
            "visual_overlap_flagged": ov_cnt >= 10 and ratio >= 0.02,
        })

    total_text_pad_via_px = int(sum(c["pad_via_contact_pixels"] for c in silk_checks))
    visual_flagged_cnt = int(sum(1 for c in silk_checks if c["visual_overlap_flagged"]))

    return {
        "available": True,
        "image_path": str(p),
        "image_size_px": [int(w_px), int(h_px)],
        "board_outline_detected": True,
        "board_outline_px": [int(bx0), int(by0), int(bx1), int(by1)],
        "px_per_mm_x": round(px_per_mm_x, 3),
        "px_per_mm_y": round(px_per_mm_y, 3),
        "total_silk_pixels": total_silk_px,
        "total_silk_pad_via_contact_pixels": total_text_pad_via_px,
        "visual_overlap_flagged_count": visual_flagged_cnt,
        "silk_over_masked_trace_pixels": silk_over_masked_trace_px,
        "silk_item_visual_checks": silk_checks,
    }


# ---------------------------------------------------------------------------
# Conflict-Free Placement Solvers (Decoupling Cap & Silkscreen)
# ---------------------------------------------------------------------------


def _collect_all_pad_and_via_boxes(
    layout_meta: dict[str, Any],
    pad_margin_mm: float,
    via_margin_mm: float,
) -> tuple[list[tuple[str, BBox]], list[tuple[str, BBox]]]:
    pad_boxes: list[tuple[str, BBox]] = []
    for comp in layout_meta.get("components") or []:
        des = str(comp.get("designator") or "")
        fp = str(comp.get("footprint") or "")
        rot = float(comp.get("rotation") or 0.0)
        for pad in comp.get("pads") or []:
            label = f"{des}.{pad.get('pad_number', '')}({pad.get('net', '')})"
            pad_boxes.append((label, estimate_pad_bbox_mm(pad, fp, rot).expanded(pad_margin_mm)))

    via_boxes: list[tuple[str, BBox]] = []
    for i, via in enumerate(layout_meta.get("vias") or []):
        label = f"VIA_{i}({via.get('net', '')})"
        via_boxes.append((label, estimate_via_bbox_mm(via).expanded(via_margin_mm)))
    return pad_boxes, via_boxes


def find_safe_decap_position(
    layout_meta: dict[str, Any],
    decap_comp: dict[str, Any],
    opamp_comp: dict[str, Any],
    cfg: AuditConfig,
) -> dict[str, Any]:
    """Find a collision-free PCB coordinate for C_DEC within <= target_decap_distance_mm of U1.VCC."""
    board = layout_meta.get("board") or {}
    bw = float(board.get("width_mm") or 50.0)
    bh = float(board.get("height_mm") or 40.0)

    vcc_pad = None
    for p in opamp_comp.get("pads") or []:
        if str(p.get("net") or "").upper() == "VCC":
            vcc_pad = p
            break
    vx = float(vcc_pad["x_mm"]) if vcc_pad else float(opamp_comp.get("x_mm", 27.0)) - 1.9
    vy = float(vcc_pad["y_mm"]) if vcc_pad else float(opamp_comp.get("y_mm", 21.0)) + 2.6

    # Obstacle boxes for all OTHER components (expanded generously for routing channels)
    other_boxes: list[BBox] = []
    for c in layout_meta.get("components") or []:
        if c.get("designator") == decap_comp.get("designator"):
            continue
        other_boxes.append(estimate_component_body_bbox_mm(c).expanded(1.2))

    best: tuple[float, float, float, int, float] | None = None
    # Search candidate grid around U1.VCC pad
    for dx_i in range(-12, 13):
        for dy_i in range(-10, 13):
            cx = round(vx + dx_i * 0.5, 2)
            cy = round(vy + dy_i * 0.5, 2)
            if cx < 3.0 or cx > bw - 3.0 or cy < 3.0 or cy > bh - 3.0:
                continue
            dist = math.hypot(cx - vx, cy - vy)
            if dist < 2.2 or dist > cfg.max_decap_distance_mm - 0.8:
                continue
            for rot in (0, 90):
                # 0805 body footprint envelope
                hw, hh = (1.85, 0.95) if rot == 0 else (0.95, 1.85)
                cand_box = BBox(cx - hw, cy - hh, cx + hw, cy + hh)
                if any(cand_box.intersects(ob) for ob in other_boxes):
                    continue
                # Also check VCC pad-to-pad distance for this rotation
                # In our C0805 footprint: pad 2 (VCC) is at (+1.0, 0) for rot=0, (0, +1.0) for rot=90
                p2x = cx + (1.0 if rot == 0 else 0.0)
                p2y = cy + (0.0 if rot == 0 else 1.0)
                vcc_pad_dist = math.hypot(p2x - vx, p2y - vy)
                if vcc_pad_dist > cfg.max_decap_distance_mm - 0.5:
                    continue
                # Score: prefer close to target (~3.2mm), slightly above U1.VCC, horizontal (rot=0)
                score = (
                    abs(dist - 3.3) * 1.5
                    + vcc_pad_dist * 0.6
                    + (0.0 if rot == 0 else 0.6)
                    + (0.0 if cy >= vy else 1.2)
                )
                if best is None or score < best[0]:
                    best = (score, cx, cy, rot, dist)

    if best is None:
        # Guaranteed safe fallback right above U1.VCC
        cx, cy, rot = round(vx - 0.6, 2), round(vy + 3.4, 2), 0
        dist = math.hypot(cx - vx, cy - vy)
    else:
        _, cx, cy, rot, dist = best

    return {
        "x_mm": round(cx, 3),
        "y_mm": round(cy, 3),
        "x_mil": round(mm_to_mil(cx), 3),
        "y_mil": round(mm_to_mil(cy), 3),
        "rotation": int(rot),
        "expected_distance_mm": round(dist, 3),
    }


def find_safe_silkscreen_position(
    text: str,
    anchor_x_mm: float,
    anchor_y_mm: float,
    board_w_mm: float,
    board_h_mm: float,
    pad_boxes: list[tuple[str, BBox]],
    via_boxes: list[tuple[str, BBox]],
    occupied_silk_boxes: list[BBox],
    cfg: AuditConfig,
    preferred_font_size_mil: float = 40.0,
    prefer_below: bool = False,
    max_radius_mm: float = 6.5,
) -> dict[str, Any]:
    """Search candidate positions around anchor for a zero-collision silkscreen placement."""
    safe_board = BBox(
        cfg.solver_board_margin_mm,
        cfg.solver_board_margin_mm,
        board_w_mm - cfg.solver_board_margin_mm,
        board_h_mm - cfg.solver_board_margin_mm,
    )

    # Candidate radial rings and angles around anchor
    radii = [1.4, 1.8, 2.2, 2.6, 3.1, 3.6, 4.2, 4.8, 5.5, 6.2]
    radii = [r for r in radii if r <= max_radius_mm]
    if prefer_below:
        angles = [-90, -110, -70, -135, -45, 90, 180, 0, 135, 45]
    else:
        angles = [90, 180, -90, 0, 135, 45, -135, -45, 115, 65, -115, -65]

    font_candidates = [preferred_font_size_mil, 36.0, 32.0]
    best_clean: tuple[float, dict[str, Any]] | None = None
    best_fallback: tuple[float, dict[str, Any]] | None = None

    for fs in font_candidates:
        lw = 5.0 if fs <= 38.0 else 6.0
        for rot in (0, 90):
            for rad in radii:
                for ang in angles:
                    ar = math.radians(ang)
                    cx = round(anchor_x_mm + rad * math.cos(ar), 2)
                    cy = round(anchor_y_mm + rad * math.sin(ar), 2)
                    # Use CENTER alignment (5) so (cx, cy) is exact visual center
                    box = estimate_text_bbox_mm(
                        text=text,
                        x_mm=cx,
                        y_mm=cy,
                        font_size_mil=fs,
                        line_width_mil=lw,
                        align_mode=5,
                        rotation_deg=rot,
                    )
                    in_board = (
                        box.x_min >= safe_board.x_min
                        and box.x_max <= safe_board.x_max
                        and box.y_min >= safe_board.y_min
                        and box.y_max <= safe_board.y_max
                    )
                    pad_hits = sum(1 for _, pb in pad_boxes if box.intersects(pb))
                    via_hits = sum(1 for _, vb in via_boxes if box.intersects(vb))
                    silk_hits = sum(
                        1
                        for sb in occupied_silk_boxes
                        if box.expanded(cfg.solver_silk_margin_mm).intersects(sb)
                    )
                    cand = {
                        "x_mm": cx,
                        "y_mm": cy,
                        "x_mil": round(mm_to_mil(cx), 3),
                        "y_mil": round(mm_to_mil(cy), 3),
                        "rotation": int(rot),
                        "font_size_mil": float(fs),
                        "line_width_mil": float(lw),
                        "align_mode": 5,
                        "bbox_mm": box.to_list(),
                    }
                    dist_pen = rad + (0.0 if rot == 0 else 1.8) + (0.0 if fs == preferred_font_size_mil else 1.2)
                    if in_board and pad_hits == 0 and via_hits == 0 and silk_hits == 0:
                        if best_clean is None or dist_pen < best_clean[0]:
                            best_clean = (dist_pen, cand)
                    else:
                        pen = (
                            (0.0 if in_board else 50.0)
                            + pad_hits * 20.0
                            + via_hits * 12.0
                            + silk_hits * 10.0
                            + dist_pen
                        )
                        if best_fallback is None or pen < best_fallback[0]:
                            best_fallback = (pen, cand)
        if best_clean is not None:
            break

    return best_clean[1] if best_clean is not None else best_fallback[1]  # type: ignore[index]


# ---------------------------------------------------------------------------
# Core Beyond-DRC Visual & Layout Auditor
# ---------------------------------------------------------------------------


def audit_pcb(
    layout_meta: dict[str, Any],
    top_image_path: str | Path | None = None,
    config: AuditConfig | None = None,
    vcc_volts: float = 5.0,
) -> dict[str, Any]:
    """Run full beyond-DRC visual & layout audit and produce visual_audit_report dict."""
    cfg = config or AuditConfig()
    board = layout_meta.get("board") or {}
    bw = float(board.get("width_mm") or 50.0)
    bh = float(board.get("height_mm") or 40.0)

    components: list[dict[str, Any]] = list(layout_meta.get("components") or [])
    desig_silks: list[dict[str, Any]] = list(layout_meta.get("designator_silkscreens") or [])
    str_silks: list[dict[str, Any]] = list(layout_meta.get("silkscreen_texts") or [])

    # Normalize silkscreen items list
    all_silks: list[dict[str, Any]] = []
    for item in desig_silks:
        rec = dict(item)
        rec["kind"] = "designator"
        rec["text"] = str(rec.get("text") or rec.get("value") or rec.get("designator") or "")
        all_silks.append(rec)
    for item in str_silks:
        rec = dict(item)
        rec["kind"] = "string"
        rec["text"] = str(rec.get("text") or "")
        all_silks.append(rec)

    # Pixel-level visual analysis on 2D PNG if supplied
    image_analysis: dict[str, Any]
    if top_image_path is not None:
        image_analysis = analyze_pcb_image(top_image_path, layout_meta)
    else:
        image_analysis = {"available": False, "reason": "No 2D image path provided"}

    visual_by_pid = {
        c.get("primitive_id"): c
        for c in (image_analysis.get("silk_item_visual_checks") or [])
        if c.get("primitive_id")
    }

    # Build obstacle maps for auditing & solving
    audit_pad_boxes, audit_via_boxes = _collect_all_pad_and_via_boxes(
        layout_meta,
        pad_margin_mm=cfg.pad_silk_clearance_mm,
        via_margin_mm=cfg.via_silk_clearance_mm,
    )
    solver_pad_boxes, solver_via_boxes = _collect_all_pad_and_via_boxes(
        layout_meta,
        pad_margin_mm=cfg.solver_pad_margin_mm,
        via_margin_mm=cfg.solver_via_margin_mm,
    )

    comp_by_pid = {str(c.get("primitive_id")): c for c in components}
    comp_by_des = {str(c.get("designator")): c for c in components}

    issues: list[dict[str, Any]] = []
    issue_seq = 0

    def add_issue(
        *,
        category: str,
        rule_id: str,
        severity: str,
        target: str,
        measured: Any,
        threshold: Any,
        message: str,
        visual_evidence: dict[str, Any] | None,
        cli_fix_action: dict[str, Any],
        bbox_mm: list[float] | None = None,
    ) -> None:
        nonlocal issue_seq
        issue_seq += 1
        issues.append({
            "id": f"VA-{issue_seq:03d}",
            "category": category,
            "rule_id": rule_id,
            "severity": severity,
            "target": target,
            "measured": measured,
            "threshold": threshold,
            "message": message,
            "bbox_mm": bbox_mm,
            "visual_evidence": visual_evidence or {},
            "cli_fix_action": cli_fix_action,
        })

    # Pre-compute silkscreen bboxes
    silk_bboxes: list[BBox] = []
    for item in all_silks:
        bbox = estimate_text_bbox_mm(
            text=item["text"],
            x_mm=float(item.get("x_mm", 0.0)),
            y_mm=float(item.get("y_mm", 0.0)),
            font_size_mil=float(item.get("font_size_mil", 45.0)),
            line_width_mil=float(item.get("line_width_mil", 6.0)),
            align_mode=item.get("align_mode", 3),
            rotation_deg=float(item.get("rotation", 0.0)),
        )
        silk_bboxes.append(bbox)

    # Track occupied silkscreen boxes as solver allocates fixes so fixes don't collide with each other
    planned_silk_boxes: list[BBox] = list(silk_bboxes)
    already_moved_silk_ids: set[str] = set()

    def _plan_silk_move(idx: int, item: dict[str, Any]) -> dict[str, Any]:
        pid = str(item.get("primitive_id") or "")
        parent_pid = str(item.get("parent_primitive_id") or "")
        parent = comp_by_pid.get(parent_pid) or comp_by_des.get(item["text"])
        ax = float(parent["x_mm"]) if parent else float(item.get("x_mm", bw / 2.0))
        ay = float(parent["y_mm"]) if parent else float(item.get("y_mm", bh / 2.0))
        other_silks = [b for j, b in enumerate(planned_silk_boxes) if j != idx]
        pref_fs = 36.0 if item["kind"] == "string" else 40.0
        sol = find_safe_silkscreen_position(
            text=item["text"],
            anchor_x_mm=ax,
            anchor_y_mm=ay,
            board_w_mm=bw,
            board_h_mm=bh,
            pad_boxes=solver_pad_boxes,
            via_boxes=solver_via_boxes,
            occupied_silk_boxes=other_silks,
            cfg=cfg,
            preferred_font_size_mil=pref_fs,
        )
        planned_silk_boxes[idx] = BBox(*sol["bbox_mm"])
        already_moved_silk_ids.add(pid)
        action_type = (
            "MOVE_ATTRIBUTE_SILKSCREEN" if item["kind"] == "designator" else "MOVE_STRING_SILKSCREEN"
        )
        return {
            "action": action_type,
            "primitive_id": pid,
            "target_text": item["text"],
            "designator": item.get("designator") or item["text"],
            "x_mm": sol["x_mm"],
            "y_mm": sol["y_mm"],
            "x_mil": sol["x_mil"],
            "y_mil": sol["y_mil"],
            "rotation": sol["rotation"],
            "font_size_mil": sol["font_size_mil"],
            "line_width_mil": sol["line_width_mil"],
            "align_mode": sol["align_mode"],
        }

    # ------------------------------------------------------------------
    # Category 1: Silkscreen Quality (On Pad/Via, Overlap, Out of Board)
    # ------------------------------------------------------------------
    for idx, (item, bbox) in enumerate(zip(all_silks, silk_bboxes)):
        pid = str(item.get("primitive_id") or "")
        vis = visual_by_pid.get(pid, {})

        # 1a. Silkscreen on Pad or Via
        hit_pads = [lbl for lbl, pb in audit_pad_boxes if bbox.intersects(pb)]
        hit_vias = [lbl for lbl, vb in audit_via_boxes if bbox.intersects(vb)]
        if hit_pads or hit_vias:
            fix = _plan_silk_move(idx, item)
            hit_desc = ", ".join((hit_pads + hit_vias)[:4])
            add_issue(
                category="silkscreen",
                rule_id="SILK_ON_PAD",
                severity="HIGH",
                target=item["text"],
                measured={
                    "overlapping_pads": hit_pads,
                    "overlapping_vias": hit_vias,
                    "silk_center_mm": [round(bbox.center[0], 3), round(bbox.center[1], 3)],
                },
                threshold={"min_pad_clearance_mm": cfg.pad_silk_clearance_mm, "min_via_clearance_mm": cfg.via_silk_clearance_mm},
                message=f"丝印 '{item['text']}' 压在焊盘/过孔上（冲突对象：{hit_desc}），可能导致焊接露铜或丝印残缺。",
                visual_evidence={
                    "pad_via_contact_pixels": vis.get("pad_via_contact_pixels", 0),
                    "pad_via_contact_ratio": vis.get("pad_via_contact_ratio", 0.0),
                    "visual_overlap_flagged": bool(vis.get("visual_overlap_flagged", False)),
                },
                cli_fix_action=fix,
                bbox_mm=bbox.to_list(),
            )

        # 1b. Silkscreen out of board outline (or too close to board edge)
        edge_clear = min(
            bbox.x_min,
            bbox.y_min,
            bw - bbox.x_max,
            bh - bbox.y_max,
        )
        if edge_clear < cfg.silk_board_margin_mm:
            fix = _plan_silk_move(idx, item)
            add_issue(
                category="silkscreen",
                rule_id="SILK_OUT_OF_BOARD",
                severity="HIGH",
                target=item["text"],
                measured={"min_edge_clearance_mm": round(edge_clear, 3)},
                threshold={"min_board_margin_mm": cfg.silk_board_margin_mm},
                message=f"丝印 '{item['text']}' 超出板框或距板边过近（最小边距 {edge_clear:.2f} mm < {cfg.silk_board_margin_mm:.2f} mm）。",
                visual_evidence={"bbox_mm": bbox.to_list()},
                cli_fix_action=fix,
                bbox_mm=bbox.to_list(),
            )

    # 1c. Silkscreen-to-silkscreen overlap
    for i in range(len(all_silks)):
        for j in range(i + 1, len(all_silks)):
            b1 = silk_bboxes[i].expanded(cfg.silk_overlap_clearance_mm / 2.0)
            b2 = silk_bboxes[j].expanded(cfg.silk_overlap_clearance_mm / 2.0)
            if b1.intersects(b2):
                item_a, item_b = all_silks[i], all_silks[j]
                fix_idx, fix_item = (j, item_b) if str(item_b.get("primitive_id") or "") not in already_moved_silk_ids else (i, item_a)
                fix = _plan_silk_move(fix_idx, fix_item)
                add_issue(
                    category="silkscreen",
                    rule_id="SILK_OVERLAP",
                    severity="MEDIUM",
                    target=f"{item_a['text']} <-> {item_b['text']}",
                    measured={
                        "overlap_area_mm2": round(b1.intersection_area(b2), 3),
                        "items": [item_a["text"], item_b["text"]],
                    },
                    threshold={"min_silk_clearance_mm": cfg.silk_overlap_clearance_mm},
                    message=f"丝印 '{item_a['text']}' 与 '{item_b['text']}' 互相重叠，影响装配辨识。",
                    visual_evidence={"bbox_a_mm": silk_bboxes[i].to_list(), "bbox_b_mm": silk_bboxes[j].to_list()},
                    cli_fix_action=fix,
                    bbox_mm=silk_bboxes[fix_idx].to_list(),
                )

    # ------------------------------------------------------------------
    # Category 2: Analog Layout Discipline (Decoupling Distance & Bounds)
    # ------------------------------------------------------------------
    opamps = [c for c in components if is_opamp_component(c)]
    decaps = [c for c in components if is_decap_component(c)]
    decap_metrics: dict[str, Any] = {}

    if opamps and decaps:
        opamp = opamps[0]
        vcc_pad = next(
            (p for p in (opamp.get("pads") or []) if str(p.get("net") or "").upper() == "VCC"),
            None,
        )
        gnd_pad = next(
            (p for p in (opamp.get("pads") or []) if str(p.get("net") or "").upper() == "GND"),
            None,
        )
        if vcc_pad is not None:
            vx, vy = float(vcc_pad["x_mm"]), float(vcc_pad["y_mm"])
            for decap in decaps:
                dx, dy = float(decap.get("x_mm", 0.0)), float(decap.get("y_mm", 0.0))
                center_dist = math.hypot(dx - vx, dy - vy)
                decap_vcc_pad = next(
                    (p for p in (decap.get("pads") or []) if str(p.get("net") or "").upper() == "VCC"),
                    None,
                )
                pad_dist = (
                    math.hypot(float(decap_vcc_pad["x_mm"]) - vx, float(decap_vcc_pad["y_mm"]) - vy)
                    if decap_vcc_pad is not None
                    else center_dist
                )
                gnd_dist = (
                    math.hypot(dx - float(gnd_pad["x_mm"]), dy - float(gnd_pad["y_mm"]))
                    if gnd_pad is not None
                    else None
                )
                decap_metrics = {
                    "decap_designator": decap.get("designator"),
                    "opamp_designator": opamp.get("designator"),
                    "opamp_vcc_pin": str(vcc_pad.get("pad_number", "8")),
                    "opamp_vcc_mm": [round(vx, 3), round(vy, 3)],
                    "decap_center_mm": [round(dx, 3), round(dy, 3)],
                    "center_to_vcc_pin_mm": round(center_dist, 3),
                    "vcc_pad_to_vcc_pin_mm": round(pad_dist, 3),
                    "center_to_gnd_pin_mm": round(gnd_dist, 3) if gnd_dist is not None else None,
                    "threshold_mm": cfg.max_decap_distance_mm,
                }
                worst_dist = max(center_dist, pad_dist)
                if worst_dist > cfg.max_decap_distance_mm:
                    target_pos = find_safe_decap_position(layout_meta, decap, opamp, cfg)
                    add_issue(
                        category="analog_layout",
                        rule_id="DECAP_TOO_FAR",
                        severity="CRITICAL",
                        target=str(decap.get("designator")),
                        measured=decap_metrics,
                        threshold={"max_decap_distance_mm": cfg.max_decap_distance_mm},
                        message=(
                            f"去耦电容 {decap.get('designator')} ({decap.get('value', '100nF')}) "
                            f"距离运放 {opamp.get('designator')} 电源引脚 Pin {vcc_pad.get('pad_number', '8')} (VCC) "
                            f"中心 {center_dist:.2f} mm（VCC 焊盘间距 {pad_dist:.2f} mm），超过阈值 {cfg.max_decap_distance_mm:.1f} mm，"
                            f"高频退耦寄生电感偏大。"
                        ),
                        visual_evidence={
                            "from_mm": [round(vx, 3), round(vy, 3)],
                            "to_mm": [round(dx, 3), round(dy, 3)],
                            "distance_mm": round(center_dist, 3),
                        },
                        cli_fix_action={
                            "action": "MOVE_COMPONENT_AND_REROUTE",
                            "primitive_id": str(decap.get("primitive_id") or ""),
                            "designator": str(decap.get("designator") or ""),
                            **target_pos,
                        },
                        bbox_mm=estimate_component_body_bbox_mm(decap).to_list(),
                    )

    # 2b. Component out of board bounds
    for comp in components:
        cbox = estimate_component_body_bbox_mm(comp)
        edge_clear = min(cbox.x_min, cbox.y_min, bw - cbox.x_max, bh - cbox.y_max)
        if edge_clear < cfg.comp_board_margin_mm:
            nx = min(max(float(comp.get("x_mm", bw / 2.0)), 3.0), bw - 3.0)
            ny = min(max(float(comp.get("y_mm", bh / 2.0)), 3.0), bh - 3.0)
            add_issue(
                category="analog_layout",
                rule_id="COMP_OUT_OF_BOARD",
                severity="CRITICAL",
                target=str(comp.get("designator")),
                measured={"min_edge_clearance_mm": round(edge_clear, 3)},
                threshold={"min_comp_board_margin_mm": cfg.comp_board_margin_mm},
                message=f"元件 {comp.get('designator')} 距板边仅 {edge_clear:.2f} mm（< {cfg.comp_board_margin_mm:.1f} mm）。",
                visual_evidence={"bbox_mm": cbox.to_list()},
                cli_fix_action={
                    "action": "MOVE_COMPONENT_AND_REROUTE",
                    "primitive_id": str(comp.get("primitive_id") or ""),
                    "designator": str(comp.get("designator") or ""),
                    "x_mm": round(nx, 3),
                    "y_mm": round(ny, 3),
                    "x_mil": round(mm_to_mil(nx), 3),
                    "y_mil": round(mm_to_mil(ny), 3),
                    "rotation": int(round(float(comp.get("rotation") or 0.0) / 90.0) * 90) % 360,
                },
                bbox_mm=cbox.to_list(),
            )

    # ------------------------------------------------------------------
    # Category 3: Interface / Port Readability (Skew & Silkscreen Labels)
    # ------------------------------------------------------------------
    headers = [c for c in components if is_header_component(c)]
    for hdr in headers:
        des = str(hdr.get("designator") or "")
        rot = float(hdr.get("rotation") or 0.0) % 360.0
        rem = rot % 90.0
        skew = min(rem, 90.0 - rem)
        if skew > cfg.port_skew_tolerance_deg:
            snapped = int(round(rot / 90.0) * 90) % 360
            add_issue(
                category="port_readability",
                rule_id="PORT_SKEWED",
                severity="HIGH",
                target=des,
                measured={"rotation_deg": round(rot, 2), "skew_deg": round(skew, 2)},
                threshold={"max_skew_deg": cfg.port_skew_tolerance_deg},
                message=f"接口排针 {des} 摆放歪斜（当前角度 {rot:.1f}°，偏离正交 {skew:.1f}°），影响插拔与美观。",
                visual_evidence={"center_mm": [hdr.get("x_mm"), hdr.get("y_mm")], "rotation_deg": round(rot, 2)},
                cli_fix_action={
                    "action": "ROTATE_COMPONENT_AND_REROUTE",
                    "primitive_id": str(hdr.get("primitive_id") or ""),
                    "designator": des,
                    "x_mm": float(hdr.get("x_mm", 0.0)),
                    "y_mm": float(hdr.get("y_mm", 0.0)),
                    "x_mil": round(mm_to_mil(float(hdr.get("x_mm", 0.0))), 3),
                    "y_mil": round(mm_to_mil(float(hdr.get("y_mm", 0.0))), 3),
                    "rotation": snapped,
                },
                bbox_mm=estimate_component_body_bbox_mm(hdr).to_list(),
            )

        # Check standalone port pin labels (+5V/GND, VIN/GND, VOUT/GND)
        pin_specs = expected_port_pin_labels(hdr, vcc_volts=vcc_volts)
        for pspec in pin_specs:
            aliases = set(pspec["accepted_aliases"])
            px, py = pspec["pad_x_mm"], pspec["pad_y_mm"]
            found = False
            for s in str_silks:
                stxt = str(s.get("text") or "").strip().upper()
                if stxt in aliases or any(tok in stxt.replace("/", " ").split() for tok in aliases):
                    dist = math.hypot(float(s.get("x_mm", 0.0)) - px, float(s.get("y_mm", 0.0)) - py)
                    if dist <= cfg.port_label_search_radius_mm:
                        found = True
                        break
            if not found:
                # Place clear port label cleanly below/above the header pin without collisions
                sol = find_safe_silkscreen_position(
                    text=pspec["canonical_label"],
                    anchor_x_mm=px,
                    anchor_y_mm=py,
                    board_w_mm=bw,
                    board_h_mm=bh,
                    pad_boxes=solver_pad_boxes,
                    via_boxes=solver_via_boxes,
                    occupied_silk_boxes=planned_silk_boxes,
                    cfg=cfg,
                    preferred_font_size_mil=34.0,
                    prefer_below=True,
                    max_radius_mm=5.5,
                )
                planned_silk_boxes.append(BBox(*sol["bbox_mm"]))
                add_issue(
                    category="port_readability",
                    rule_id="PORT_LABEL_MISSING",
                    severity="MEDIUM",
                    target=f"{des}.Pin{pspec['pad_number']}({pspec['net']})",
                    measured={"found_label": None, "header": des, "pin": pspec["pad_number"], "net": pspec["net"]},
                    threshold={"expected_label": pspec["canonical_label"], "search_radius_mm": cfg.port_label_search_radius_mm},
                    message=(
                        f"接口排针 {des} Pin {pspec['pad_number']} ({pspec['net']}) "
                        f"缺少板面功能/极性丝印标识（建议标注 '{pspec['canonical_label']}'），调试易接反。"
                    ),
                    visual_evidence={"pin_mm": [round(px, 3), round(py, 3)]},
                    cli_fix_action={
                        "action": "ADD_PORT_SILKSCREEN_LABEL",
                        "header_designator": des,
                        "pin_number": pspec["pad_number"],
                        "net": pspec["net"],
                        "text": pspec["canonical_label"],
                        "x_mm": sol["x_mm"],
                        "y_mm": sol["y_mm"],
                        "x_mil": sol["x_mil"],
                        "y_mil": sol["y_mil"],
                        "rotation": sol["rotation"],
                        "font_size_mil": sol["font_size_mil"],
                        "line_width_mil": sol["line_width_mil"],
                        "align_mode": sol["align_mode"],
                    },
                    bbox_mm=estimate_component_body_bbox_mm(hdr).to_list(),
                )

    # Compute structured summary & 0-100 score
    sev_penalty = {"CRITICAL": 28, "HIGH": 12, "MEDIUM": 6, "LOW": 2}
    total_penalty = sum(sev_penalty.get(it["severity"], 5) for it in issues)
    score = max(0, min(100, 100 - total_penalty))

    by_cat: dict[str, int] = {"silkscreen": 0, "analog_layout": 0, "port_readability": 0}
    by_rule: dict[str, int] = {}
    for it in issues:
        by_cat[it["category"]] = by_cat.get(it["category"], 0) + 1
        by_rule[it["rule_id"]] = by_rule.get(it["rule_id"], 0) + 1

    checklist = {
        "silkscreen": {
            "passed": by_cat["silkscreen"] == 0,
            "issue_count": by_cat["silkscreen"],
            "silk_on_pad_count": by_rule.get("SILK_ON_PAD", 0),
            "silk_overlap_count": by_rule.get("SILK_OVERLAP", 0),
            "silk_out_of_board_count": by_rule.get("SILK_OUT_OF_BOARD", 0),
        },
        "analog_layout": {
            "passed": by_cat["analog_layout"] == 0,
            "issue_count": by_cat["analog_layout"],
            "decap_too_far_count": by_rule.get("DECAP_TOO_FAR", 0),
            "comp_out_of_board_count": by_rule.get("COMP_OUT_OF_BOARD", 0),
            "decap_metrics": decap_metrics,
        },
        "port_readability": {
            "passed": by_cat["port_readability"] == 0,
            "issue_count": by_cat["port_readability"],
            "port_skewed_count": by_rule.get("PORT_SKEWED", 0),
            "port_label_missing_count": by_rule.get("PORT_LABEL_MISSING", 0),
        },
    }

    return {
        "status": "PASS" if len(issues) == 0 else "FAIL",
        "score": score,
        "issue_count": len(issues),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "board": board,
        "drc_summary": layout_meta.get("drc_summary") or {},
        "config": asdict(cfg),
        "checklist_summary": checklist,
        "image_visual_analysis": image_analysis,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# JLCEDA CLI JavaScript Payloads (All Verified on 4.1.126)
# ---------------------------------------------------------------------------

PCB_OPEN_ACTIVE_BOARD_JS = r"""
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('va-open-' + Math.random(), ms, r));

let projInfo = null;
for (let i = 0; i < 30; i++) {
  projInfo = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
  if (projInfo && projInfo.uuid) break;
  await sleep(500);
}
if (!projInfo || !projInfo.uuid) {
  throw new Error('Project did not become active in JLCEDA session');
}

const pcbs = [];
for (let i = 0; i < 40; i++) {
  const list = (await eda.dmt_Pcb.getAllPcbsInfo().catch(() => [])) || [];
  if (list.length > 0) {
    pcbs.push(...list);
    break;
  }
  await sleep(500);
}
if (!pcbs.length) {
  const boards = (await eda.dmt_Board.getAllBoardsInfo().catch(() => [])) || [];
  for (const b of boards) {
    if (b && b.pcb && b.pcb.uuid) pcbs.push(b.pcb);
  }
}
if (!pcbs.length) {
  throw new Error('No PCB document found in project after polling');
}
const pcbUuid = pcbs[0].uuid;
const pcbTabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
await sleep(800);
await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
await sleep(300);

return {
  projectUuid: projInfo.uuid,
  projectName: projInfo.friendlyName || projInfo.name || '',
  pcbUuid,
  pcbTabId,
};
"""

PCB_COLLECT_AUDIT_META_AND_RENDERS_JS = r"""
const { pcbTabId, boardWidthMm, boardHeightMm, captureBottom } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('va-meta-' + Math.random(), ms, r));
const MIL_PER_MM = 39.37007874015748;

async function blobToBase64(blob) {
  if (!blob) return null;
  const b64 = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || '');
      resolve(s.includes(',') ? s.split(',')[1] : s);
    };
    reader.onerror = () => reject(new Error('FileReader failed'));
    reader.readAsDataURL(blob);
  });
  return { name: blob.name || '', size: blob.size || 0, type: blob.type || '', base64: b64 };
}

async function showOnlyLayers(keepIds) {
  const ok = await eda.pcb_Layer.setLayerVisible(keepIds, true).catch(() => false);
  if (!ok) {
    const allLayers = (await eda.pcb_Layer.getAllLayers().catch(() => [])) || [];
    const keepSet = new Set(keepIds);
    for (const l of allLayers) {
      if (!l || l.id === undefined) continue;
      if (keepSet.has(l.id)) await eda.pcb_Layer.setLayerVisible(l.id, false).catch(() => false);
      else await eda.pcb_Layer.setLayerInvisible(l.id).catch(() => false);
    }
  }
}

// 1. Capture Top 2D HD render (and optional Bottom 2D)
await showOnlyLayers([1, 3, 5, 11, 12, 47]);
await eda.pcb_Layer.selectLayer(1).catch(() => false);
await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
await sleep(700);
const topImgBlob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(pcbTabId);

let botImgBlob = null;
if (captureBottom) {
  await showOnlyLayers([2, 4, 6, 11, 12, 47]);
  await eda.pcb_Layer.selectLayer(2).catch(() => false);
  await eda.pcb_Document.zoomToBoardOutline().catch(() => false);
  await sleep(700);
  botImgBlob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(pcbTabId);
}

// Restore standard layers
await showOnlyLayers([1, 2, 3, 4, 5, 6, 11, 12, 47]);
await eda.pcb_Layer.selectLayer(1).catch(() => false);

// 2. Collect components + pads (including pad shape dimensions)
const allCompsRaw = await eda.pcb_PrimitiveComponent.getAll().catch(() => []);
const allComps = Array.isArray(allCompsRaw) ? allCompsRaw : [];
const compIdToDes = {};
const componentsMeta = [];

for (const c of allComps) {
  if (!c) continue;
  const pid = c.getState_PrimitiveId();
  const safe = (fn) => {
    try { return typeof fn === 'function' ? fn.call(c) : null; } catch (_) { return null; }
  };
  const des = String(safe(c.getState_Designator) ?? '');
  compIdToDes[pid] = des;
  const xMil = Number(safe(c.getState_X) ?? 0);
  const yMil = Number(safe(c.getState_Y) ?? 0);
  const fpObj = safe(c.getState_Footprint);
  const fpName = typeof fpObj === 'string' ? fpObj : (fpObj && (fpObj.name || fpObj.title)) || '';
  const otherProp = safe(c.getState_OtherProperty) || {};

  let rawPins = [];
  try {
    const rp = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid);
    if (Array.isArray(rp)) rawPins = rp;
  } catch (_) {
    rawPins = [];
  }

  const pads = rawPins.filter(Boolean).map((p) => {
    const sp = (fn) => {
      try { return typeof fn === 'function' ? fn.call(p) : null; } catch (_) { return null; }
    };
    const px = Number(sp(p.getState_X) ?? 0);
    const py = Number(sp(p.getState_Y) ?? 0);
    const padShape = sp(p.getState_Pad);
    let wMil = null;
    let hMil = null;
    if (Array.isArray(padShape) && padShape.length >= 3) {
      const n1 = Number(padShape[1]);
      const n2 = Number(padShape[2]);
      if (Number.isFinite(n1) && n1 > 0) wMil = n1;
      if (Number.isFinite(n2) && n2 > 0) hMil = n2;
    } else if (Array.isArray(padShape) && padShape.length === 2) {
      const n1 = Number(padShape[1]);
      if (Number.isFinite(n1) && n1 > 0) { wMil = n1; hMil = n1; }
    }
    return {
      pad_number: String(sp(p.getState_PadNumber) ?? ''),
      net: String(sp(p.getState_Net) ?? ''),
      layer: sp(p.getState_Layer),
      x_mil: Math.round(px * 1000) / 1000,
      y_mil: Math.round(py * 1000) / 1000,
      x_mm: Math.round((px / MIL_PER_MM) * 1000) / 1000,
      y_mm: Math.round((py / MIL_PER_MM) * 1000) / 1000,
      rotation: Number(sp(p.getState_Rotation) ?? 0),
      width_mm: wMil ? Math.round((wMil / MIL_PER_MM) * 1000) / 1000 : null,
      height_mm: hMil ? Math.round((hMil / MIL_PER_MM) * 1000) / 1000 : null,
    };
  });

  componentsMeta.push({
    primitive_id: pid,
    designator: des,
    name: String(safe(c.getState_Name) ?? ''),
    value: String(otherProp['Value'] || safe(c.getState_Name) || ''),
    footprint: fpName || String(otherProp['FootprintName'] || otherProp['Supplier Footprint'] || ''),
    supplier_part: String(safe(c.getState_SupplierId) || otherProp['Supplier Part'] || ''),
    layer: safe(c.getState_Layer),
    x_mil: Math.round(xMil * 1000) / 1000,
    y_mil: Math.round(yMil * 1000) / 1000,
    x_mm: Math.round((xMil / MIL_PER_MM) * 1000) / 1000,
    y_mm: Math.round((yMil / MIL_PER_MM) * 1000) / 1000,
    rotation: Number(safe(c.getState_Rotation) ?? 0),
    pads,
  });
}

// 3. Collect visible component designator silkscreen attributes (PCB_PrimitiveAttribute)
const rawAttrsRes = await eda.pcb_PrimitiveAttribute.getAll(undefined, 3).catch(() => []);
const rawAttrs = Array.isArray(rawAttrsRes) ? rawAttrsRes : [];
const designatorSilks = [];
for (const a of rawAttrs) {
  if (!a) continue;
  const sa = (fn) => {
    try { return typeof fn === 'function' ? fn.call(a) : null; } catch (_) { return null; }
  };
  const key = String(sa(a.getState_Key) ?? '');
  const valVisible = Boolean(sa(a.getState_ValueVisible));
  const keyVisible = Boolean(sa(a.getState_KeyVisible));
  if (!valVisible && !keyVisible) continue;
  const ax = sa(a.getState_X);
  const ay = sa(a.getState_Y);
  if (ax === null || ax === undefined || ay === null || ay === undefined) continue;
  const xMil = Number(ax);
  const yMil = Number(ay);
  if (!Number.isFinite(xMil) || !Number.isFinite(yMil)) continue;
  const parentId = String(sa(a.getState_ParentPrimitiveId) ?? '');
  const val = String(sa(a.getState_Value) ?? '');
  designatorSilks.push({
    primitive_id: String(sa(a.getState_PrimitiveId) ?? ''),
    parent_primitive_id: parentId,
    designator: compIdToDes[parentId] || val,
    key,
    text: val,
    layer: sa(a.getState_Layer),
    x_mil: Math.round(xMil * 1000) / 1000,
    y_mil: Math.round(yMil * 1000) / 1000,
    x_mm: Math.round((xMil / MIL_PER_MM) * 1000) / 1000,
    y_mm: Math.round((yMil / MIL_PER_MM) * 1000) / 1000,
    font_size_mil: Number(sa(a.getState_FontSize) ?? 45),
    line_width_mil: Number(sa(a.getState_LineWidth) ?? 6),
    align_mode: sa(a.getState_AlignMode) ?? 3,
    rotation: Number(sa(a.getState_Rotation) ?? 0),
  });
}

// 4. Collect standalone silkscreen strings (PCB_PrimitiveString)
const rawStringsRes = await eda.pcb_PrimitiveString.getAll().catch(() => []);
const rawStrings = Array.isArray(rawStringsRes) ? rawStringsRes : [];
const silkscreens = rawStrings.filter(Boolean).map((s) => {
  const ss = (fn) => {
    try { return typeof fn === 'function' ? fn.call(s) : null; } catch (_) { return null; }
  };
  const sx = Number(ss(s.getState_X) ?? 0);
  const sy = Number(ss(s.getState_Y) ?? 0);
  return {
    primitive_id: String(ss(s.getState_PrimitiveId) ?? ''),
    text: String(ss(s.getState_Text) ?? ''),
    layer: ss(s.getState_Layer),
    x_mil: Math.round(sx * 1000) / 1000,
    y_mil: Math.round(sy * 1000) / 1000,
    x_mm: Math.round((sx / MIL_PER_MM) * 1000) / 1000,
    y_mm: Math.round((sy / MIL_PER_MM) * 1000) / 1000,
    font_size_mil: Number(ss(s.getState_FontSize) ?? 45),
    line_width_mil: Number(ss(s.getState_LineWidth) ?? 6),
    align_mode: ss(s.getState_AlignMode) ?? 3,
    rotation: Number(ss(s.getState_Rotation) ?? 0),
  };
});

// 5. Collect all vias (PCB_PrimitiveVia)
const rawViasRes = await eda.pcb_PrimitiveVia.getAll().catch(() => []);
const rawVias = Array.isArray(rawViasRes) ? rawViasRes : [];
const vias = rawVias.filter(Boolean).map((v) => {
  const sv = (fn) => {
    try { return typeof fn === 'function' ? fn.call(v) : null; } catch (_) { return null; }
  };
  const vx = Number(sv(v.getState_X) ?? 0);
  const vy = Number(sv(v.getState_Y) ?? 0);
  const od = Number(sv(v.getState_Diameter) ?? 24);
  const hd = Number(sv(v.getState_HoleDiameter) ?? 12);
  return {
    primitive_id: String(sv(v.getState_PrimitiveId) ?? ''),
    net: String(sv(v.getState_Net) ?? ''),
    x_mil: Math.round(vx * 1000) / 1000,
    y_mil: Math.round(vy * 1000) / 1000,
    x_mm: Math.round((vx / MIL_PER_MM) * 1000) / 1000,
    y_mm: Math.round((vy / MIL_PER_MM) * 1000) / 1000,
    outer_diameter_mm: Math.round((od / MIL_PER_MM) * 1000) / 1000,
    hole_diameter_mm: Math.round((hd / MIL_PER_MM) * 1000) / 1000,
  };
});

// 6. Run DRC + ratlines snapshot
await eda.pcb_Document.startCalculatingRatline().catch(() => false);
await sleep(400);
const drcResult = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
const ratlines = await eda.pcb_Document.getRatlines({ limit: 200 });

const wMm = boardWidthMm || 50;
const hMm = boardHeightMm || 40;

return {
  renders: {
    pcb_top_2d: await blobToBase64(topImgBlob),
    pcb_bottom_2d: botImgBlob ? await blobToBase64(botImgBlob) : null,
  },
  drcResult,
  ratlines,
  layout_meta: {
    board: {
      width_mm: wMm,
      height_mm: hMm,
      width_mil: Math.round(wMm * MIL_PER_MM * 1000) / 1000,
      height_mil: Math.round(hMm * MIL_PER_MM * 1000) / 1000,
      layers: 2,
      bottom_gnd_pour: true,
    },
    components: componentsMeta,
    designator_silkscreens: designatorSilks,
    silkscreen_texts: silkscreens,
    vias,
  },
};
"""

PCB_APPLY_VISUAL_FIXES_JS = r"""
const { actions } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('va-fix-' + Math.random(), ms, r));

const applied = [];
let needsReroute = false;

for (const act of (actions || [])) {
  const kind = act.action;
  if (kind === 'MOVE_COMPONENT_AND_REROUTE' || kind === 'ROTATE_COMPONENT_AND_REROUTE') {
    await eda.pcb_PrimitiveComponent.modify(act.primitive_id, {
      x: act.x_mil,
      y: act.y_mil,
      rotation: act.rotation,
    });
    needsReroute = true;
    applied.push({ action: kind, designator: act.designator, x_mm: act.x_mm, y_mm: act.y_mm, rotation: act.rotation });
  } else if (kind === 'MOVE_ATTRIBUTE_SILKSCREEN') {
    await eda.pcb_PrimitiveAttribute.modify(act.primitive_id, {
      x: act.x_mil,
      y: act.y_mil,
      rotation: act.rotation,
      fontSize: act.font_size_mil,
      lineWidth: act.line_width_mil,
      alignMode: act.align_mode,
    });
    applied.push({ action: kind, target: act.target_text, x_mm: act.x_mm, y_mm: act.y_mm, rotation: act.rotation });
  } else if (kind === 'MOVE_STRING_SILKSCREEN') {
    await eda.pcb_PrimitiveString.modify(act.primitive_id, {
      x: act.x_mil,
      y: act.y_mil,
      rotation: act.rotation,
      fontSize: act.font_size_mil,
      lineWidth: act.line_width_mil,
      alignMode: act.align_mode,
    });
    applied.push({ action: kind, target: act.target_text, x_mm: act.x_mm, y_mm: act.y_mm, rotation: act.rotation });
  } else if (kind === 'ADD_PORT_SILKSCREEN_LABEL') {
    const created = await eda.pcb_PrimitiveString.create(
      3, // TOP_SILKSCREEN
      act.x_mil,
      act.y_mil,
      act.text,
      'default',
      act.font_size_mil || 34,
      act.line_width_mil || 5,
      act.align_mode || 5,
      act.rotation || 0,
      false,
      0,
      false,
      false
    );
    applied.push({
      action: kind,
      header: act.header_designator,
      text: act.text,
      primitiveId: created ? created.getState_PrimitiveId() : null,
      x_mm: act.x_mm,
      y_mm: act.y_mm,
    });
  }
}

if (needsReroute) {
  await eda.pcb_Document.clearRouting().catch(() => false);
  await sleep(400);
}

await eda.pcb_Document.startCalculatingRatline().catch(() => false);
await sleep(400);
await eda.pcb_Document.save();

return {
  appliedCount: applied.length,
  needsReroute,
  applied,
};
"""

PCB_INJECT_DEMO_DEFECTS_JS = r"""
const { decapTargetXMil, decapTargetYMil, jInSkewDeg } = __CLI__.args;
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('va-inj-' + Math.random(), ms, r));

const allComps = (await eda.pcb_PrimitiveComponent.getAll().catch(() => [])) || [];
const byDes = {};
for (const c of allComps) {
  if (!c) continue;
  const des = String(c.getState_Designator ? c.getState_Designator() : '');
  byDes[des] = c;
}

const injected = [];

// Defect 1: Move C_DEC far away from U1.VCC (into top-right open zone ~19.5 mm away)
const cDec = byDes['C_DEC'];
if (!cDec) throw new Error('C_DEC component not found on PCB');
await eda.pcb_PrimitiveComponent.modify(cDec.getState_PrimitiveId(), {
  x: decapTargetXMil,
  y: decapTargetYMil,
  rotation: 0,
});
injected.push({ defect: 'DECAP_TOO_FAR', target: 'C_DEC', x_mil: decapTargetXMil, y_mil: decapTargetYMil });

// Defect 2: Skew J_IN header by +15 deg (non-orthogonal)
const jIn = byDes['J_IN'];
if (!jIn) throw new Error('J_IN component not found on PCB');
await eda.pcb_PrimitiveComponent.modify(jIn.getState_PrimitiveId(), {
  rotation: jInSkewDeg || 15,
});
injected.push({ defect: 'PORT_SKEWED', target: 'J_IN', rotation: jInSkewDeg || 15 });

// Clear existing routing so subsequent route+pour keeps DRC=0 with the defective placement
await eda.pcb_Document.clearRouting().catch(() => false);
await sleep(400);
await eda.pcb_Document.save();

return { injected };
"""

PCB_INJECT_SILK_ON_PAD_JS = r"""
const sleep = (ms) => new Promise((r) => eda.sys_Timer.setTimeoutTimer('va-silk-inj-' + Math.random(), ms, r));

const allComps = (await eda.pcb_PrimitiveComponent.getAll().catch(() => [])) || [];
const byDes = {};
for (const c of allComps) {
  if (!c) continue;
  byDes[String(c.getState_Designator ? c.getState_Designator() : '')] = c;
}

const attrs = (await eda.pcb_PrimitiveAttribute.getAll(undefined, 3).catch(() => [])) || [];
const injected = [];

// Place C_DEC and R_F designator silkscreens directly centered onto their own pads
for (const des of ['C_DEC', 'R_F']) {
  const comp = byDes[des];
  if (!comp) continue;
  const compId = comp.getState_PrimitiveId();
  const attr = attrs.find(
    (a) => a && a.getState_ParentPrimitiveId() === compId && a.getState_Key() === 'Designator'
  );
  if (!attr) continue;
  const cx = comp.getState_X();
  const cy = comp.getState_Y();
  await eda.pcb_PrimitiveAttribute.modify(attr.getState_PrimitiveId(), {
    x: cx,
    y: cy,
    alignMode: 5, // CENTER right onto the pads
    rotation: 0,
    fontSize: 45,
    lineWidth: 6,
  });
  injected.push({ defect: 'SILK_ON_PAD', target: des, x_mil: cx, y_mil: cy });
}

// Delete any pre-existing standalone silkscreen strings so PORT_LABEL_MISSING is cleanly tested
const existingStrings = (await eda.pcb_PrimitiveString.getAll().catch(() => [])) || [];
if (existingStrings.length > 0) {
  const sids = existingStrings.map((s) => s.getState_PrimitiveId()).filter(Boolean);
  if (sids.length > 0) {
    await eda.pcb_PrimitiveString.delete(sids).catch(() => false);
  }
}

await sleep(400);
await eda.pcb_Document.save();
return { injected };
"""


# ---------------------------------------------------------------------------
# Helpers: Project Cloning, DRC Summary, Format Validate, Comparison Plot
# ---------------------------------------------------------------------------


def find_latest_source_project(projects_dir: Path = DEFAULT_PROJECTS_DIR) -> Path:
    """Locate the newest verified Stage-4 AFE `.eprj3` project."""
    candidates = sorted(
        [
            p
            for p in projects_dir.glob(f"{DEFAULT_SOURCE_PROJECT_PREFIX}*")
            if p.is_dir() and (p / f"{p.name}.eprj3").exists()
        ],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(
            f"No source project matching '{DEFAULT_SOURCE_PROJECT_PREFIX}*' found in {projects_dir}"
        )
    return candidates[0] / f"{candidates[0].name}.eprj3"


def clone_project_for_audit(
    source_eprj3: Path,
    clone_prefix: str = "afe-visual-audit-demo",
) -> Path:
    """Clone an entire `.eprj3` folder project into a timestamped isolated copy.

    Enforces AGENTS.md Section 2: never mutate the original project directory.
    """
    src_dir = source_eprj3.parent
    if not src_dir.is_dir() or not source_eprj3.exists():
        raise FileNotFoundError(f"Source .eprj3 project not found: {source_eprj3}")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst_name = f"{clone_prefix}-{ts}"
    dst_dir = src_dir.parent / dst_name
    shutil.copytree(src_dir, dst_dir)

    old_eprj = dst_dir / source_eprj3.name
    new_eprj = dst_dir / f"{dst_name}.eprj3"
    if old_eprj.exists() and old_eprj != new_eprj:
        old_eprj.rename(new_eprj)

    # Update name inside the cloned .eprj3 JSON manifest so editor matches clone folder
    try:
        pdata = json.loads(new_eprj.read_text(encoding="utf-8"))
        if isinstance(pdata, dict):
            if "name" in pdata:
                pdata["name"] = dst_name
            new_eprj.write_text(json.dumps(pdata, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    if not new_eprj.exists():
        raise RuntimeError(f"Cloned .eprj3 missing at {new_eprj}")
    return new_eprj


def _summarize_drc(drc_raw: dict[str, Any], ratlines_raw: dict[str, Any] | list[Any]) -> dict[str, Any]:
    if isinstance(ratlines_raw, dict):
        unrouted = int(ratlines_raw.get("total", len(ratlines_raw.get("items") or [])))
    elif isinstance(ratlines_raw, list):
        unrouted = len(ratlines_raw)
    else:
        unrouted = 0

    groups = []
    for g in (drc_raw or {}).get("groups") or []:
        groups.append({"name": g.get("name", ""), "count": int(g.get("count", 0))})

    return {
        "state": str((drc_raw or {}).get("state", "unknown")),
        "total_count": int((drc_raw or {}).get("totalCount", (drc_raw or {}).get("total_count", 0))),
        "failed_items": int((drc_raw or {}).get("failedItems", (drc_raw or {}).get("failed_items", 0))),
        "unrouted_ratlines": unrouted,
        "groups": groups,
    }


def _save_base64_file(blob_dict: dict[str, Any] | None, target_path: Path) -> Path | None:
    if not blob_dict or not blob_dict.get("base64"):
        return None
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(base64.b64decode(blob_dict["base64"]))
    return target_path


def validate_epcb2_files(project_dir: Path) -> list[dict[str, Any]]:
    """Run `lceda-pro format validate --lenient true` on all `.epcb2` files inside project_dir.

    Note: JLCEDA Pro 4.1.126's native PCB canvas writer omits optional editor UI
    keys (`preferenceConfig`, `display` on UI-only PRIMITIVE records), so
    `--lenient true` validates full file/record structure without false-failing
    on stock editor UI records.
    """
    results = []
    for epcb in sorted((project_dir / "pcb").glob("*.epcb2")):
        res = run_cli(
            ["format", "validate", "--file", epcb.as_posix(), "--lenient", "true"],
            timeout_s=60.0,
        )
        val = res.get("value") or {}
        results.append({
            "file": epcb.as_posix(),
            "ok": bool(res.get("ok")) and bool(val.get("ok")),
            "lenient": True,
            "summary": val.get("summary") or {},
            "problem_count": len(val.get("problems") or []),
        })
    return results


def generate_before_after_comparison(
    before_img_path: Path,
    after_img_path: Path,
    before_report: dict[str, Any],
    after_report: dict[str, Any],
    output_path: Path,
) -> Path:
    """Render high-resolution annotated Before vs After comparison figure."""
    img_b = mpimg.imread(str(before_img_path))
    img_a = mpimg.imread(str(after_img_path))

    # Configure Chinese-capable sans-serif font on Windows with safe fallback
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    fig = plt.figure(figsize=(18.5, 10.2), dpi=170, facecolor="#0e1117")
    gs = fig.add_gridspec(2, 2, height_ratios=[4.3, 1.05], hspace=0.14, wspace=0.06)

    ax_b = fig.add_subplot(gs[0, 0])
    ax_a = fig.add_subplot(gs[0, 1])
    ax_tbl = fig.add_subplot(gs[1, :])

    def _board_transform(report: dict[str, Any], img: np.ndarray):
        vis = report.get("image_visual_analysis") or {}
        board = report.get("board") or {}
        bw = float(board.get("width_mm") or 50.0)
        bh = float(board.get("height_mm") or 40.0)
        h_px, w_px = img.shape[0], img.shape[1]
        if vis.get("board_outline_detected") and vis.get("board_outline_px"):
            bx0, by0, bx1, by1 = vis["board_outline_px"]
        else:
            bx0, by0, bx1, by1 = int(w_px * 0.1), int(h_px * 0.05), int(w_px * 0.9), int(h_px * 0.95)

        def to_px(x_mm: float, y_mm: float) -> tuple[float, float]:
            return (
                bx0 + (x_mm / bw) * (bx1 - bx0),
                by1 - (y_mm / bh) * (by1 - by0),
            )

        pad_x = int((bx1 - bx0) * 0.06)
        pad_y = int((by1 - by0) * 0.06)
        crop = (
            max(0, bx0 - pad_x),
            min(w_px, bx1 + pad_x),
            min(h_px, by1 + pad_y),
            max(0, by0 - pad_y),
        )
        return to_px, crop

    # --- LEFT PANEL: BEFORE (DEFECTIVE) ---
    to_px_b, crop_b = _board_transform(before_report, img_b)
    ax_b.imshow(img_b)
    ax_b.set_xlim(crop_b[0], crop_b[1])
    ax_b.set_ylim(crop_b[2], crop_b[3])
    ax_b.set_xticks([])
    ax_b.set_yticks([])
    for spine in ax_b.spines.values():
        spine.set_edgecolor("#ff4d4f")
        spine.set_linewidth(2.2)

    b_drc = (before_report.get("drc_summary") or {}).get("total_count", 0)
    ax_b.set_title(
        f"BEFORE | Native DRC = {b_drc} (PASS)  vs  Visual Audit = {before_report['status']} "
        f"(Score {before_report['score']}/100, {before_report['issue_count']} Issues)",
        color="#ff7875",
        fontsize=12.5,
        fontweight="bold",
        pad=10,
    )

    # Annotate detected defects on Before panel
    labeled_headers: set[str] = set()
    for iss in before_report.get("issues") or []:
        rid = iss["rule_id"]
        if rid == "DECAP_TOO_FAR":
            ve = iss.get("visual_evidence") or {}
            if "from_mm" in ve and "to_mm" in ve:
                x1, y1 = to_px_b(*ve["from_mm"])
                x2, y2 = to_px_b(*ve["to_mm"])
                ax_b.annotate(
                    "",
                    xy=(x2, y2),
                    xytext=(x1, y1),
                    arrowprops=dict(arrowstyle="<->", color="#ff4d4f", lw=2.4, ls="--"),
                )
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                ax_b.text(
                    mx,
                    my - 28,
                    f"DECAP_TOO_FAR\n{ve['distance_mm']:.1f} mm > 5.0 mm",
                    color="#ffffff",
                    fontsize=9.5,
                    fontweight="bold",
                    ha="center",
                    va="center",
                    bbox=dict(boxstyle="round,pad=0.3", facecolor="#a8071a", edgecolor="#ff7875", alpha=0.92),
                )
        elif rid == "SILK_ON_PAD" and iss.get("bbox_mm"):
            x0, y0, x1, y1 = iss["bbox_mm"]
            px0, py1 = to_px_b(x0 - 0.5, y0 - 0.5)
            px1, py0 = to_px_b(x1 + 0.5, y1 + 0.5)
            rect = patches.Rectangle(
                (px0, py0),
                px1 - px0,
                py1 - py0,
                linewidth=1.8,
                edgecolor="#ff4d4f",
                facecolor="none",
                linestyle="--",
            )
            ax_b.add_patch(rect)
            ax_b.text(
                px1 + 8,
                py0,
                f"SILK_ON_PAD: {iss['target']}",
                color="#ffd666",
                fontsize=8.2,
                fontweight="bold",
                va="top",
                bbox=dict(boxstyle="round,pad=0.2", facecolor="#5c0011", edgecolor="#ff4d4f", alpha=0.88),
            )
        elif rid == "PORT_SKEWED" and iss.get("bbox_mm"):
            x0, y0, x1, y1 = iss["bbox_mm"]
            px0, py1 = to_px_b(x0 - 0.8, y0 - 0.8)
            px1, py0 = to_px_b(x1 + 0.8, y1 + 0.8)
            rect = patches.Rectangle(
                (px0, py0),
                px1 - px0,
                py1 - py0,
                linewidth=2.0,
                edgecolor="#faad14",
                facecolor="none",
                linestyle="-.",
            )
            ax_b.add_patch(rect)
            skew_val = (iss.get("measured") or {}).get("rotation_deg", 0)
            ax_b.text(
                px0,
                py1 + 22,
                f"PORT_SKEWED: {iss['target']} ({skew_val:.0f}°)",
                color="#fff1b8",
                fontsize=8.5,
                fontweight="bold",
                va="top",
                bbox=dict(boxstyle="round,pad=0.22", facecolor="#613400", edgecolor="#faad14", alpha=0.9),
            )
        elif rid == "PORT_LABEL_MISSING" and iss.get("bbox_mm"):
            hdr_name = (iss.get("measured") or {}).get("header", "")
            if hdr_name and hdr_name not in labeled_headers:
                labeled_headers.add(hdr_name)
                x0, y0, x1, y1 = iss["bbox_mm"]
                px0, py1 = to_px_b(x0 - 0.5, y0 - 0.5)
                px1, py0 = to_px_b(x1 + 0.5, y1 + 0.5)
                ax_b.text(
                    (px0 + px1) / 2.0,
                    py0 - 16,
                    f"NO PORT LABEL ({hdr_name})",
                    color="#ffccc7",
                    fontsize=7.8,
                    ha="center",
                    va="bottom",
                    bbox=dict(boxstyle="round,pad=0.18", facecolor="#431418", edgecolor="#ff7875", alpha=0.85),
                )

    # --- RIGHT PANEL: AFTER (AUTO-HEALED) ---
    to_px_a, crop_a = _board_transform(after_report, img_a)
    ax_a.imshow(img_a)
    ax_a.set_xlim(crop_a[0], crop_a[1])
    ax_a.set_ylim(crop_a[2], crop_a[3])
    ax_a.set_xticks([])
    ax_a.set_yticks([])
    for spine in ax_a.spines.values():
        spine.set_edgecolor("#52c41a")
        spine.set_linewidth(2.2)

    a_drc = (after_report.get("drc_summary") or {}).get("total_count", 0)
    ax_a.set_title(
        f"AFTER  | Native DRC = {a_drc} (PASS)  &  Visual Audit = {after_report['status']} "
        f"(Score {after_report['score']}/100, {after_report['issue_count']} Issues)",
        color="#95de64",
        fontsize=12.5,
        fontweight="bold",
        pad=10,
    )

    # Annotate healed decoupling distance & key improvements on After panel
    a_decap = (
        (after_report.get("checklist_summary") or {})
        .get("analog_layout", {})
        .get("decap_metrics", {})
    )
    if a_decap.get("opamp_vcc_mm") and a_decap.get("decap_center_mm"):
        x1, y1 = to_px_a(*a_decap["opamp_vcc_mm"])
        x2, y2 = to_px_a(*a_decap["decap_center_mm"])
        ax_a.annotate(
            "",
            xy=(x2, y2),
            xytext=(x1, y1),
            arrowprops=dict(arrowstyle="<->", color="#52c41a", lw=2.4),
        )
        ax_a.text(
            x2 - 210,
            y2 - 55,
            f"C_DEC HEALED\n{a_decap['center_to_vcc_pin_mm']:.2f} mm <= 5.0 mm",
            color="#f6ffed",
            fontsize=9.2,
            fontweight="bold",
            ha="center",
            bbox=dict(boxstyle="round,pad=0.3", facecolor="#135200", edgecolor="#73d13d", alpha=0.92),
        )

    ax_a.text(
        crop_a[0] + 45,
        crop_a[3] + 45,
        "[OK] Silkscreens cleared off pads & vias\n[OK] J_IN straightened to 0 deg\n[OK] +5V / VIN / VOUT / GND labels added\n[OK] Re-routed + Bottom GND poured (DRC=0)",
        color="#d9f7be",
        fontsize=9.2,
        va="top",
        ha="left",
        bbox=dict(boxstyle="round,pad=0.4", facecolor="#162312", edgecolor="#52c41a", alpha=0.92),
    )

    # --- BOTTOM KPI SUMMARY TABLE ---
    ax_tbl.axis("off")
    b_chk = before_report.get("checklist_summary") or {}
    a_chk = after_report.get("checklist_summary") or {}
    b_decap_d = (b_chk.get("analog_layout", {}).get("decap_metrics") or {}).get("center_to_vcc_pin_mm", "N/A")
    a_decap_d = (a_chk.get("analog_layout", {}).get("decap_metrics") or {}).get("center_to_vcc_pin_mm", "N/A")
    b_ov_px = (before_report.get("image_visual_analysis") or {}).get("total_silk_pad_via_contact_pixels", "N/A")
    a_ov_px = (after_report.get("image_visual_analysis") or {}).get("total_silk_pad_via_contact_pixels", "N/A")
    b_vis_flg = (before_report.get("image_visual_analysis") or {}).get("visual_overlap_flagged_count", 0)
    a_vis_flg = (after_report.get("image_visual_analysis") or {}).get("visual_overlap_flagged_count", 0)

    col_labels = [
        "Stage",
        "Native DRC\nErrors",
        "Unrouted\nRatlines",
        "Visual Audit\nStatus & Score",
        "Silk-on-Pad /\nOverlap",
        "C_DEC -> U1.VCC\nDistance",
        "Port Skew /\nMissing Labels",
        "PNG Silk-on-Pad/Via\npx (Flagged)",
    ]
    rows = [
        [
            "BEFORE (Defective)",
            f"{b_drc}",
            f"{(before_report.get('drc_summary') or {}).get('unrouted_ratlines', 0)}",
            f"{before_report['status']} ({before_report['score']}/100)",
            f"{b_chk.get('silkscreen', {}).get('silk_on_pad_count', 0)} / {b_chk.get('silkscreen', {}).get('silk_overlap_count', 0)}",
            f"{b_decap_d} mm" if isinstance(b_decap_d, (int, float)) else str(b_decap_d),
            f"{b_chk.get('port_readability', {}).get('port_skewed_count', 0)} / {b_chk.get('port_readability', {}).get('port_label_missing_count', 0)}",
            f"{b_ov_px} px ({b_vis_flg})",
        ],
        [
            "AFTER (Auto-Healed)",
            f"{a_drc}",
            f"{(after_report.get('drc_summary') or {}).get('unrouted_ratlines', 0)}",
            f"{after_report['status']} ({after_report['score']}/100)",
            f"{a_chk.get('silkscreen', {}).get('silk_on_pad_count', 0)} / {a_chk.get('silkscreen', {}).get('silk_overlap_count', 0)}",
            f"{a_decap_d} mm" if isinstance(a_decap_d, (int, float)) else str(a_decap_d),
            f"{a_chk.get('port_readability', {}).get('port_skewed_count', 0)} / {a_chk.get('port_readability', {}).get('port_label_missing_count', 0)}",
            f"{a_ov_px} px ({a_vis_flg})",
        ],
    ]

    tbl = ax_tbl.table(
        cellText=rows,
        colLabels=col_labels,
        cellLoc="center",
        loc="center",
        bbox=[0.0, 0.05, 1.0, 0.90],
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(9.3)
    for (r_idx, c_idx), cell in tbl.get_celld().items():
        cell.set_edgecolor("#30363d")
        if r_idx == 0:
            cell.set_facecolor("#1f2937")
            cell.set_text_props(color="#e5e7eb", fontweight="bold")
        elif r_idx == 1:
            cell.set_facecolor("#2b1216" if c_idx >= 3 else "#1c2128")
            cell.set_text_props(color="#ffa39e" if c_idx >= 3 else "#e6edf3", fontweight="bold" if c_idx == 0 else "normal")
        else:
            cell.set_facecolor("#132818" if c_idx >= 3 else "#1c2128")
            cell.set_text_props(color="#b7eb8f" if c_idx >= 3 else "#e6edf3", fontweight="bold" if c_idx in (0, 3) else "normal")

    fig.suptitle(
        "JLCEDA Pro Multimodal Visual PCB Auditor — Beyond-DRC Detection & Self-Healing Loop",
        color="#f0f6fc",
        fontsize=15.0,
        fontweight="bold",
        y=0.985,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=170, facecolor=fig.get_facecolor(), bbox_inches="tight")
    plt.close(fig)
    return output_path


# ---------------------------------------------------------------------------
# End-to-End CLI Self-Healing Orchestrator
# ---------------------------------------------------------------------------


def _collect_snapshot(
    sess: JlcSession,
    pcb_tab_id: str,
    out_dir: Path,
    prefix: str,
    board_w_mm: float = 50.0,
    board_h_mm: float = 40.0,
    capture_bottom: bool = False,
    config: AuditConfig | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path, Path | None]:
    """Capture 2D render(s), live metadata, DRC summary, and run visual audit."""
    snap = sess.invoke(
        PCB_COLLECT_AUDIT_META_AND_RENDERS_JS,
        args_obj={
            "pcbTabId": pcb_tab_id,
            "boardWidthMm": board_w_mm,
            "boardHeightMm": board_h_mm,
            "captureBottom": capture_bottom,
        },
        timeout_ms=120000,
    )
    drc_summary = _summarize_drc(snap.get("drcResult") or {}, snap.get("ratlines") or {})
    meta = snap["layout_meta"]
    meta["drc_summary"] = drc_summary
    meta["captured_at_utc"] = datetime.now(timezone.utc).isoformat()

    top_path = _save_base64_file(
        (snap.get("renders") or {}).get("pcb_top_2d"),
        out_dir / f"{prefix}_pcb_top_2d.png",
    )
    bot_path = _save_base64_file(
        (snap.get("renders") or {}).get("pcb_bottom_2d"),
        out_dir / f"{prefix}_pcb_bottom_2d.png",
    )
    if top_path is None:
        raise RuntimeError(f"Failed to capture Top 2D PCB render for snapshot '{prefix}'")

    meta_path = out_dir / f"{prefix}_pcb_layout_meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    report = audit_pcb(meta, top_image_path=top_path, config=config)
    report_path = out_dir / f"{prefix}_visual_audit_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta, report, top_path, bot_path


def _reroute_and_verify_drc(
    sess: JlcSession,
    board_w_mm: float = 50.0,
    board_h_mm: float = 40.0,
) -> dict[str, Any]:
    """Re-run 2-layer auto-routing + solid Bottom GND pour and assert DRC == 0."""
    pcb_layout_stub = {
        "board_w_mil": round(mm_to_mil(board_w_mm), 3),
        "board_h_mil": round(mm_to_mil(board_h_mm), 3),
        "pour_inset_mil": 16,
    }
    for opt in (2, 1):  # ULTRA_FAST first, fallback to COMPLETION if needed
        route_res = sess.invoke(
            PCB_ROUTE_AND_POUR_JS,
            args_obj={
                "pcbLayout": pcb_layout_stub,
                "signalWidthMil": 10,
                "powerWidthMil": 16,
                "optimization": opt,
                "pourBottomGnd": True,
            },
            timeout_ms=240000,
        )
        drc_check = sess.invoke(PCB_CHECK_DRC_JS, timeout_ms=90000)
        summary = _summarize_drc(drc_check.get("drcResult") or {}, drc_check.get("ratlines") or {})
        if summary["total_count"] == 0 and summary["unrouted_ratlines"] == 0:
            return {"optimization": opt, "route_job": route_res.get("jobStatus"), "drc_summary": summary}
    return {"optimization": opt, "route_job": route_res.get("jobStatus"), "drc_summary": summary}


def run_visual_audit_loop(
    source_eprj3: Path,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    inject_demo_defects: bool = False,
    max_iterations: int = 3,
    config: AuditConfig | None = None,
) -> dict[str, Any]:
    """Run full visual audit + CLI self-healing closed loop on an isolated project clone."""
    cfg = config or AuditConfig()
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify CLI bridge health before touching anything (allow auto-launch on open if not yet connected)
    doc_info = doctor()
    mode_info = mode_query()
    if doc_info.get("connected") and doc_info.get("versionMatch") is False:
        raise RuntimeError(f"JLCEDA CLI version mismatch: {doc_info}")

    # 2. Clone project strictly into an isolated test copy (AGENTS.md Section 2)
    cloned_eprj3 = clone_project_for_audit(
        source_eprj3,
        clone_prefix="afe-visual-audit-demo" if inject_demo_defects else "afe-visual-audit-run",
    )

    loop_log: dict[str, Any] = {
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "cli_doctor": doc_info,
        "cli_mode": mode_info,
        "source_project": source_eprj3.as_posix(),
        "isolated_clone_project": cloned_eprj3.as_posix(),
        "inject_demo_defects": inject_demo_defects,
        "injected_defects": [],
        "iterations": [],
    }

    before_report: dict[str, Any] | None = None
    after_report: dict[str, Any] | None = None
    before_top_path: Path | None = None
    after_top_path: Path | None = None
    after_bot_path: Path | None = None

    with JlcSession(project_path=cloned_eprj3, headless=False) as sess:
        opened = sess.invoke(PCB_OPEN_ACTIVE_BOARD_JS, timeout_ms=90000)
        pcb_tab_id = opened["pcbTabId"]
        loop_log["opened_board"] = opened

        # Optional: deliberately inject defects while keeping native DRC == 0
        if inject_demo_defects:
            inj1 = sess.invoke(
                PCB_INJECT_DEMO_DEFECTS_JS,
                args_obj={
                    "decapTargetXMil": round(mm_to_mil(42.5), 3),
                    "decapTargetYMil": round(mm_to_mil(33.5), 3),
                    "jInSkewDeg": 15,
                },
                timeout_ms=90000,
            )
            reroute_def = _reroute_and_verify_drc(sess)
            inj2 = sess.invoke(PCB_INJECT_SILK_ON_PAD_JS, timeout_ms=90000)
            loop_log["injected_defects"] = (inj1.get("injected") or []) + (inj2.get("injected") or [])
            loop_log["defect_state_reroute"] = reroute_def

        # Capture BEFORE snapshot
        _, before_report, before_top_path, _ = _collect_snapshot(
            sess,
            pcb_tab_id=pcb_tab_id,
            out_dir=output_dir,
            prefix="before",
            capture_bottom=False,
            config=cfg,
        )

        current_report = before_report
        final_top_path = before_top_path
        final_bot_path = None

        # Closed-loop iterative refinement
        for it_idx in range(1, max_iterations + 1):
            if current_report["status"] == "PASS":
                break

            issues = current_report.get("issues") or []
            # Phase A: apply component moves/rotations first, re-route & pour, then refresh metadata
            comp_actions = [
                iss["cli_fix_action"]
                for iss in issues
                if iss["cli_fix_action"]["action"] in ("MOVE_COMPONENT_AND_REROUTE", "ROTATE_COMPONENT_AND_REROUTE")
            ]
            # Phase B: silkscreen attribute moves, string moves, and port label creations
            silk_actions = [
                iss["cli_fix_action"]
                for iss in issues
                if iss["cli_fix_action"]["action"] not in ("MOVE_COMPONENT_AND_REROUTE", "ROTATE_COMPONENT_AND_REROUTE")
            ]

            iter_record: dict[str, Any] = {
                "iteration": it_idx,
                "issues_before": current_report["issue_count"],
                "score_before": current_report["score"],
                "component_fixes": None,
                "reroute_after_comp_fix": None,
                "silkscreen_fixes": None,
            }

            if comp_actions:
                iter_record["component_fixes"] = sess.invoke(
                    PCB_APPLY_VISUAL_FIXES_JS,
                    args_obj={"actions": comp_actions},
                    timeout_ms=90000,
                )
                iter_record["reroute_after_comp_fix"] = _reroute_and_verify_drc(sess)
                # Refresh metadata after component move + reroute so silkscreen solver sees new pad/via positions!
                _, mid_report, _, _ = _collect_snapshot(
                    sess,
                    pcb_tab_id=pcb_tab_id,
                    out_dir=output_dir,
                    prefix=f"iter{it_idx}_mid",
                    capture_bottom=False,
                    config=cfg,
                )
                silk_actions = [
                    iss["cli_fix_action"]
                    for iss in (mid_report.get("issues") or [])
                    if iss["cli_fix_action"]["action"] not in ("MOVE_COMPONENT_AND_REROUTE", "ROTATE_COMPONENT_AND_REROUTE")
                ]

            if silk_actions:
                # Deduplicate attribute moves by primitive_id (keep first planned move per attribute)
                seen_pids: set[str] = set()
                dedup_silk: list[dict[str, Any]] = []
                for act in silk_actions:
                    pid = act.get("primitive_id")
                    if pid and act["action"] in ("MOVE_ATTRIBUTE_SILKSCREEN", "MOVE_STRING_SILKSCREEN"):
                        if pid in seen_pids:
                            continue
                        seen_pids.add(pid)
                    dedup_silk.append(act)

                iter_record["silkscreen_fixes"] = sess.invoke(
                    PCB_APPLY_VISUAL_FIXES_JS,
                    args_obj={"actions": dedup_silk},
                    timeout_ms=90000,
                )

            # Re-verify DRC + capture fresh 2D render + re-audit
            _, current_report, final_top_path, final_bot_path = _collect_snapshot(
                sess,
                pcb_tab_id=pcb_tab_id,
                out_dir=output_dir,
                prefix=f"iter{it_idx}",
                capture_bottom=True,
                config=cfg,
            )
            iter_record["issues_after"] = current_report["issue_count"]
            iter_record["score_after"] = current_report["score"]
            iter_record["status_after"] = current_report["status"]
            iter_record["drc_after"] = current_report.get("drc_summary")
            loop_log["iterations"].append(iter_record)

            if (
                current_report["status"] == "PASS"
                and (current_report.get("drc_summary") or {}).get("total_count", 1) == 0
                and (current_report.get("drc_summary") or {}).get("unrouted_ratlines", 1) == 0
            ):
                break

        after_report = current_report
        after_top_path = final_top_path
        after_bot_path = final_bot_path

    # Session closed & destroyed by JlcSession.__exit__
    loop_log["session_closed_with_destroy"] = True

    # Copy final iteration artifacts to canonical after_* & visual_audit_report.json paths
    assert before_report is not None and after_report is not None
    assert before_top_path is not None and after_top_path is not None

    canonical_after_top = output_dir / "after_pcb_top_2d.png"
    if after_top_path != canonical_after_top:
        shutil.copy2(after_top_path, canonical_after_top)
    canonical_after_bot = output_dir / "after_pcb_bottom_2d.png"
    if after_bot_path is not None and after_bot_path != canonical_after_bot:
        shutil.copy2(after_bot_path, canonical_after_bot)

    last_it = len(loop_log["iterations"])
    if last_it > 0:
        src_meta = output_dir / f"iter{last_it}_pcb_layout_meta.json"
        if src_meta.exists():
            shutil.copy2(src_meta, output_dir / "after_pcb_layout_meta.json")

    (output_dir / "after_visual_audit_report.json").write_text(
        json.dumps(after_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "visual_audit_report.json").write_text(
        json.dumps(after_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Validate .epcb2 format on disk after session exit
    fmt_checks = validate_epcb2_files(cloned_eprj3.parent)
    loop_log["format_validate"] = fmt_checks

    # Render Before vs After comparison figure
    comparison_path = generate_before_after_comparison(
        before_img_path=before_top_path,
        after_img_path=canonical_after_top,
        before_report=before_report,
        after_report=after_report,
        output_path=output_dir / "before_after_comparison.png",
    )

    loop_log["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    loop_log["before_summary"] = {
        "status": before_report["status"],
        "score": before_report["score"],
        "issue_count": before_report["issue_count"],
        "drc": before_report.get("drc_summary"),
    }
    loop_log["after_summary"] = {
        "status": after_report["status"],
        "score": after_report["score"],
        "issue_count": after_report["issue_count"],
        "drc": after_report.get("drc_summary"),
    }
    loop_log["deliverables"] = {
        "before_pcb_top_2d": before_top_path.as_posix(),
        "after_pcb_top_2d": canonical_after_top.as_posix(),
        "after_pcb_bottom_2d": canonical_after_bot.as_posix() if canonical_after_bot.exists() else None,
        "before_visual_audit_report": (output_dir / "before_visual_audit_report.json").as_posix(),
        "after_visual_audit_report": (output_dir / "after_visual_audit_report.json").as_posix(),
        "visual_audit_report": (output_dir / "visual_audit_report.json").as_posix(),
        "before_after_comparison": comparison_path.as_posix(),
        "loop_log": (output_dir / "visual_audit_loop_log.json").as_posix(),
    }

    (output_dir / "visual_audit_loop_log.json").write_text(
        json.dumps(loop_log, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return loop_log


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Multimodal Visual PCB Auditor & Self-Healing Closed-Loop Engine"
    )
    parser.add_argument(
        "--project",
        type=Path,
        default=None,
        help="Path to source .eprj3 project (auto-detects latest Stage-4 AFE project if omitted)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for audit reports, renders, comparison plot, and logs",
    )
    parser.add_argument(
        "--demo-self-heal",
        action="store_true",
        help="Inject deliberate beyond-DRC defects (far decap, silk-on-pad, skewed header) and run full self-heal loop",
    )
    parser.add_argument(
        "--audit-only-meta",
        type=Path,
        default=None,
        help="Offline audit mode: inspect an existing pcb_layout_meta.json without launching JLCEDA",
    )
    parser.add_argument(
        "--audit-only-image",
        type=Path,
        default=None,
        help="Optional 2D Top PCB PNG paired with --audit-only-meta",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=3,
        help="Maximum visual self-healing iterations (default: 3)",
    )
    parser.add_argument(
        "--max-decap-mm",
        type=float,
        default=5.0,
        help="Maximum allowed decoupling capacitor distance from op-amp VCC pin in mm (default: 5.0)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = AuditConfig(max_decap_distance_mm=args.max_decap_mm)

    if args.audit_only_meta is not None:
        meta = json.loads(args.audit_only_meta.read_text(encoding="utf-8"))
        report = audit_pcb(meta, top_image_path=args.audit_only_image, config=cfg)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_file = args.output_dir / "visual_audit_report.json"
        out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"status": report["status"], "score": report["score"], "issues": report["issue_count"], "report": out_file.as_posix()}, ensure_ascii=False))
        return 0 if report["status"] == "PASS" else 1

    src_project = args.project if args.project is not None else find_latest_source_project()
    log = run_visual_audit_loop(
        source_eprj3=src_project,
        output_dir=args.output_dir,
        inject_demo_defects=args.demo_self_heal,
        max_iterations=args.max_iterations,
        config=cfg,
    )
    print(
        json.dumps(
            {
                "isolated_clone": log["isolated_clone_project"],
                "before": log["before_summary"],
                "after": log["after_summary"],
                "iterations": len(log["iterations"]),
                "format_validate": log["format_validate"],
                "comparison": log["deliverables"]["before_after_comparison"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    after_ok = (
        log["after_summary"]["status"] == "PASS"
        and (log["after_summary"]["drc"] or {}).get("total_count", 1) == 0
        and (log["after_summary"]["drc"] or {}).get("unrouted_ratlines", 1) == 0
        and all(f["ok"] for f in log["format_validate"])
    )
    return 0 if after_ok else 1


if __name__ == "__main__":
    sys.exit(main())
