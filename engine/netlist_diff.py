"""Semantic Netlist Diff Engine & Strict Intent Guard for Phase 11B (S1).

Compares a Before `NativeNetlistSnapshot` against a Cold-Reopened After `NativeNetlistSnapshot` across
four dimensions:
  1. `added_components`
  2. `removed_components`
  3. `value_or_part_changed`
  4. `net_connectivity_changes` (pin-level connectivity with anonymous-net equivalence normalization)

Enforces an `Intent Guard`: any mutation outside the declared `expected_intent` immediately fails
(`diff_pass = False`) and enumerates every unexpected mutation so silent regressions or collateral
wiring breaks cannot slip through.
"""

from __future__ import annotations

import math
import re
from typing import Any

_ANON_NET_RE = re.compile(r"^(?:N\$|NET\d+|UNNAMED)", re.IGNORECASE)


def _norm_pin_pair(item: Any) -> tuple[str, str]:
    if isinstance(item, str) and "." in item:
        d, p = item.rsplit(".", 1)
        return (d.strip(), p.strip())
    if isinstance(item, (list, tuple)) and len(item) == 2:
        return (str(item[0]).strip(), str(item[1]).strip())
    raise ValueError(f"Invalid pin pair spec: {item!r}; expected [designator, pin] or 'DES.PIN'")


def _is_anon_net(net_name: str) -> bool:
    return bool(_ANON_NET_RE.match(str(net_name or "").strip()))


def _values_equivalent(b_comp: dict[str, Any], a_comp: dict[str, Any]) -> bool:
    b_si = b_comp.get("value_si")
    a_si = a_comp.get("value_si")
    if isinstance(b_si, (int, float)) and isinstance(a_si, (int, float)) and math.isfinite(b_si) and math.isfinite(a_si):
        if b_si == 0 and a_si == 0:
            return True
        denom = max(abs(b_si), abs(a_si), 1e-18)
        return abs(b_si - a_si) / denom <= 1e-6
    return str(b_comp.get("raw_value") or "").strip().upper() == str(a_comp.get("raw_value") or "").strip().upper()


def _peer_set_for_pin(
    pin_to_net: dict[str, dict[str, str]],
    net_to_pins: dict[str, list[list[str]]],
    des: str,
    pin: str,
    exclude_designators: set[str],
) -> set[tuple[str, str]]:
    net = (pin_to_net.get(des) or {}).get(pin, "")
    if not net:
        return set()
    peers: set[tuple[str, str]] = set()
    for p_des, p_num in net_to_pins.get(net) or []:
        if p_des in exclude_designators:
            continue
        if (p_des, str(p_num)) != (des, pin):
            peers.add((p_des, str(p_num)))
    return peers


def compute_semantic_netlist_diff(
    before_snapshot: dict[str, Any],
    after_snapshot: dict[str, Any],
    *,
    expected_intent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute structured 4-dimension semantic diff between two native netlists and apply Intent Guard."""
    b_comps: dict[str, dict[str, Any]] = before_snapshot.get("components") or {}
    a_comps: dict[str, dict[str, Any]] = after_snapshot.get("components") or {}
    b_p2n: dict[str, dict[str, str]] = before_snapshot.get("pin_to_net") or {}
    a_p2n: dict[str, dict[str, str]] = after_snapshot.get("pin_to_net") or {}
    b_n2p: dict[str, list[list[str]]] = before_snapshot.get("net_to_pins") or {}
    a_n2p: dict[str, list[list[str]]] = after_snapshot.get("net_to_pins") or {}

    b_keys = set(b_comps.keys())
    a_keys = set(a_comps.keys())
    added_keys = sorted(a_keys - b_keys)
    removed_keys = sorted(b_keys - a_keys)
    common_keys = sorted(b_keys & a_keys)

    added_components = [
        {
            "designator": k,
            "catalog_key": a_comps[k].get("catalog_key"),
            "lcsc_part_id": a_comps[k].get("lcsc_part_id"),
            "raw_value": a_comps[k].get("raw_value"),
            "category": a_comps[k].get("category"),
        }
        for k in added_keys
    ]
    removed_components = [
        {
            "designator": k,
            "catalog_key": b_comps[k].get("catalog_key"),
            "lcsc_part_id": b_comps[k].get("lcsc_part_id"),
            "raw_value": b_comps[k].get("raw_value"),
            "category": b_comps[k].get("category"),
        }
        for k in removed_keys
    ]

    value_or_part_changed: list[dict[str, Any]] = []
    for k in common_keys:
        bc = b_comps[k]
        ac = a_comps[k]
        field_diffs: dict[str, dict[str, Any]] = {}
        if str(bc.get("catalog_key") or "") != str(ac.get("catalog_key") or ""):
            field_diffs["catalog_key"] = {"before": bc.get("catalog_key"), "after": ac.get("catalog_key")}
        if str(bc.get("lcsc_part_id") or "").upper() != str(ac.get("lcsc_part_id") or "").upper():
            field_diffs["lcsc_part_id"] = {"before": bc.get("lcsc_part_id"), "after": ac.get("lcsc_part_id")}
        if not _values_equivalent(bc, ac):
            field_diffs["raw_value"] = {"before": bc.get("raw_value"), "after": ac.get("raw_value")}
        if str(bc.get("dielectric") or "").upper() != str(ac.get("dielectric") or "").upper():
            field_diffs["dielectric"] = {"before": bc.get("dielectric"), "after": ac.get("dielectric")}
        if field_diffs:
            value_or_part_changed.append({"designator": k, "changes": field_diffs})

    # Pin-level net connectivity comparison across all common components
    non_common = set(added_keys) | set(removed_keys)
    net_connectivity_changes: list[dict[str, Any]] = []
    for k in common_keys:
        bp = b_p2n.get(k) or {}
        ap = a_p2n.get(k) or {}
        all_pins = sorted(set(bp.keys()) | set(ap.keys()), key=lambda x: (len(x), x))
        for pnum in all_pins:
            bnet = str(bp.get(pnum, "")).strip()
            anet = str(ap.get(pnum, "")).strip()

            same_net = False
            if bnet.upper() == anet.upper():
                same_net = True
            elif _is_anon_net(bnet) and _is_anon_net(anet):
                # Normalize anonymous auto-generated nets by topological peer-pin equivalence
                b_peers = _peer_set_for_pin(b_p2n, b_n2p, k, pnum, non_common)
                a_peers = _peer_set_for_pin(a_p2n, a_n2p, k, pnum, non_common)
                same_net = (b_peers == a_peers)

            if not same_net:
                if bnet and not anet:
                    kind = "DISCONNECTED"
                elif anet and not bnet:
                    kind = "CONNECTED"
                else:
                    kind = "REWIRED"
                net_connectivity_changes.append(
                    {
                        "designator": k,
                        "pin_number": pnum,
                        "before_net": bnet or "<FLOATING>",
                        "after_net": anet or "<FLOATING>",
                        "change_kind": kind,
                    }
                )

    # Strict Intent Guard evaluation
    unexpected_mutations: list[dict[str, Any]] = []
    intent_checked = expected_intent is not None
    if expected_intent is not None:
        allow_add = {str(x).strip() for x in (expected_intent.get("allowed_added_designators") or [])}
        allow_rem = {str(x).strip() for x in (expected_intent.get("allowed_removed_designators") or [])}
        allow_mod = {str(x).strip() for x in (expected_intent.get("allowed_modified_designators") or [])}
        allow_rewire = {_norm_pin_pair(x) for x in (expected_intent.get("allowed_rewired_pins") or [])}

        for item in added_components:
            if item["designator"] not in allow_add:
                unexpected_mutations.append({"kind": "UNEXPECTED_ADDED_COMPONENT", "detail": item})
        for item in removed_components:
            if item["designator"] not in allow_rem:
                unexpected_mutations.append({"kind": "UNEXPECTED_REMOVED_COMPONENT", "detail": item})
        for item in value_or_part_changed:
            if item["designator"] not in allow_mod:
                unexpected_mutations.append({"kind": "UNEXPECTED_PART_OR_VALUE_CHANGE", "detail": item})
        for item in net_connectivity_changes:
            pair = (item["designator"], item["pin_number"])
            if pair not in allow_rewire:
                unexpected_mutations.append({"kind": "UNEXPECTED_NET_CONNECTIVITY_CHANGE", "detail": item})

    diff_pass = (len(unexpected_mutations) == 0) if intent_checked else True
    return {
        "schema_version": "3.0.0",
        "intent_guard_applied": intent_checked,
        "diff_pass": diff_pass,
        "summary_counts": {
            "added_components": len(added_components),
            "removed_components": len(removed_components),
            "value_or_part_changed": len(value_or_part_changed),
            "net_connectivity_changes": len(net_connectivity_changes),
            "unexpected_mutations": len(unexpected_mutations),
        },
        "added_components": added_components,
        "removed_components": removed_components,
        "value_or_part_changed": value_or_part_changed,
        "net_connectivity_changes": net_connectivity_changes,
        "unexpected_mutations": unexpected_mutations,
    }


def format_netlist_diff_markdown(diff_report: dict[str, Any]) -> str:
    """Render a compact Markdown summary table of semantic netlist changes for one-page S1 reports."""
    rows: list[str] = [
        "| 变更维度 | 位号 / 引脚 | 修复前 (Before) | 冷重开后 (After) | Intent Guard |",
        "| :--- | :--- | :--- | :--- | :---: |",
    ]
    unexpected_strs = {str(u.get("detail")) for u in (diff_report.get("unexpected_mutations") or [])}

    for item in diff_report.get("added_components") or []:
        ok = "PASS" if str(item) not in unexpected_strs else "BLOCKED"
        rows.append(f"| 新增器件 | `{item['designator']}` | — | `{item.get('catalog_key') or item.get('raw_value')}` ({item.get('lcsc_part_id') or '-'}) | {ok} |")

    for item in diff_report.get("removed_components") or []:
        ok = "PASS" if str(item) not in unexpected_strs else "BLOCKED"
        rows.append(f"| 删除器件 | `{item['designator']}` | `{item.get('catalog_key') or item.get('raw_value')}` | — | {ok} |")

    for item in diff_report.get("value_or_part_changed") or []:
        ok = "PASS" if str(item) not in unexpected_strs else "BLOCKED"
        b_desc = ", ".join(f"{fk}={fv['before']}" for fk, fv in item["changes"].items())
        a_desc = ", ".join(f"{fk}={fv['after']}" for fk, fv in item["changes"].items())
        rows.append(f"| 器件/阻容值变更 | `{item['designator']}` | `{b_desc}` | `{a_desc}` | {ok} |")

    for item in diff_report.get("net_connectivity_changes") or []:
        ok = "PASS" if str(item) not in unexpected_strs else "BLOCKED"
        rows.append(
            f"| 网络连线 ({item['change_kind']}) | `{item['designator']}.{item['pin_number']}` | `{item['before_net']}` | `{item['after_net']}` | {ok} |"
        )

    if len(rows) == 2:
        rows.append("| 无差异 | — | — | — | PASS |")
    return "\n".join(rows)
