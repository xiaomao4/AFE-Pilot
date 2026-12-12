"""Cross-Vendor JSON Schema Linter & Token Estimator for AFE-Pilot MCP Tools (Phase 10A).

Statically audits all 14 frozen MCP tool schemas against strict Function Calling rules of:
  - Google Gemini (Vertex / google-genai FunctionDeclaration)
  - Anthropic Claude (Messages API tool_use)
  - OpenAI & OpenAI-compatible domestic APIs (DeepSeek, Qwen, Kimi, GLM, Doubao)

Zero network requests; zero external dependencies.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_SCHEMA_REPORT_JSON = PROJECT_ROOT / "outputs" / "mcp_schema_audit_report.json"

FROZEN_TOOL_COUNT = 14
VALID_SCHEMA_TYPES = {"object", "string", "number", "integer", "boolean", "array"}
UNSUPPORTED_COMBINATORS = ("anyOf", "oneOf", "allOf", "$ref", "patternProperties")
TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

VENDOR_SCHEMA_TARGETS: dict[str, dict[str, Any]] = {
    "google_gemini": {
        "display_name": "Google Gemini",
        "wire_format": "gemini_function_declarations",
        "strip_additional_properties": True,
        "require_non_empty_object_properties": True,
    },
    "anthropic_claude": {
        "display_name": "Anthropic Claude",
        "wire_format": "anthropic_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": False,
    },
    "openai": {
        "display_name": "OpenAI (GPT / o3)",
        "wire_format": "openai_function_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": True,
    },
    "deepseek": {
        "display_name": "DeepSeek (V3 / R1)",
        "wire_format": "openai_function_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": True,
    },
    "qwen": {
        "display_name": "Alibaba Qwen (Qwen3-Coder / Max)",
        "wire_format": "openai_function_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": True,
    },
    "kimi": {
        "display_name": "Moonshot Kimi",
        "wire_format": "openai_function_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": True,
    },
    "glm_doubao": {
        "display_name": "Zhipu GLM / ByteDance Doubao",
        "wire_format": "openai_function_tools",
        "strip_additional_properties": False,
        "require_non_empty_object_properties": True,
    },
}


def estimate_text_tokens(text: str) -> dict[str, int]:
    """Estimate LLM token count without external tokenizer downloads."""
    chars = len(text)
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = chars - non_ascii
    # Heuristic: ~4 chars/token for English/JSON, ~1.5 chars/token for CJK characters
    est_balanced = int(math.ceil(ascii_chars / 4.0 + non_ascii / 1.5))
    est_conservative = int(math.ceil(chars / 3.5))
    return {
        "chars": chars,
        "utf8_bytes": len(text.encode("utf-8")),
        "est_tokens_balanced": est_balanced,
        "est_tokens_conservative": est_conservative,
    }


def _strip_key_recursive(node: Any, key_to_strip: str) -> Any:
    if isinstance(node, dict):
        return {
            k: _strip_key_recursive(v, key_to_strip)
            for k, v in node.items()
            if k != key_to_strip
        }
    if isinstance(node, list):
        return [_strip_key_recursive(x, key_to_strip) for x in node]
    return node


def export_vendor_tool_schemas(
    tools: list[dict[str, Any]],
    vendor: str,
) -> list[dict[str, Any]]:
    """Export MCP tool descriptors in target vendor's native Function Calling payload shape."""
    vkey = vendor.strip().lower()
    alias_map = {
        "google": "google_gemini",
        "gemini": "google_gemini",
        "anthropic": "anthropic_claude",
        "claude": "anthropic_claude",
        "alibaba": "qwen",
        "moonshot": "kimi",
        "zhipu": "glm_doubao",
        "glm": "glm_doubao",
        "doubao": "glm_doubao",
        "bytedance": "glm_doubao",
    }
    resolved = alias_map.get(vkey, vkey)
    if resolved not in VENDOR_SCHEMA_TARGETS:
        raise ValueError(f"Unsupported vendor target {vendor!r}; expected one of {sorted(VENDOR_SCHEMA_TARGETS)}")

    cfg = VENDOR_SCHEMA_TARGETS[resolved]
    wire = cfg["wire_format"]
    exported: list[dict[str, Any]] = []
    for t in tools:
        schema = copy.deepcopy(t["inputSchema"])
        if cfg["strip_additional_properties"]:
            schema = _strip_key_recursive(schema, "additionalProperties")
        if wire == "gemini_function_declarations":
            exported.append(
                {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": schema,
                }
            )
        elif wire == "anthropic_tools":
            exported.append(
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": schema,
                }
            )
        else:
            exported.append(
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": schema,
                    },
                }
            )
    return exported


def lint_mcp_tool_schemas(
    tools: list[dict[str, Any]] | None = None,
    *,
    enforce_frozen_count: int = FROZEN_TOOL_COUNT,
    out_report_path: Path | None = None,
) -> dict[str, Any]:
    """Run strict cross-vendor JSON Schema linting across all MCP tools."""
    if tools is None:
        from engine.mcp_server import list_tool_descriptors

        tools = list_tool_descriptors()

    findings: list[dict[str, Any]] = []
    per_tool_metrics: list[dict[str, Any]] = []

    def _add(severity: str, rule_id: str, tool_name: str, path: str, message: str) -> None:
        findings.append(
            {
                "severity": severity,  # ERROR | WARNING | INFO
                "rule_id": rule_id,
                "tool": tool_name,
                "path": path,
                "message": message,
            }
        )

    # Rule 1: Frozen tool count & unique compliant names
    if enforce_frozen_count > 0 and len(tools) != enforce_frozen_count:
        _add(
            "ERROR",
            "TOOL_COUNT_FROZEN_14",
            "<registry>",
            "root",
            f"MCP tool count must remain frozen at {enforce_frozen_count}, found {len(tools)}.",
        )

    seen_names: set[str] = set()

    def _walk_schema(tool_name: str, path: str, node: Any, *, is_root: bool = False) -> None:
        if not isinstance(node, dict):
            _add("ERROR", "NON_OBJECT_SCHEMA_NODE", tool_name, path, f"Schema node must be an object, got {type(node).__name__}.")
            return

        # Rule 5: Unsupported combinators
        for comb in UNSUPPORTED_COMBINATORS:
            if comb in node:
                _add(
                    "ERROR",
                    "UNSUPPORTED_COMBINATOR",
                    tool_name,
                    path,
                    f"Schema uses '{comb}', which triggers 400 Bad Request on strict Gemini/Doubao/GLM function-calling parsers.",
                )

        # Rule 3: Explicit valid type
        node_type = node.get("type")
        if node_type not in VALID_SCHEMA_TYPES:
            _add(
                "ERROR",
                "MISSING_OR_INVALID_TYPE",
                tool_name,
                path,
                f"Schema node missing valid 'type' (got {node_type!r}; allowed: {sorted(VALID_SCHEMA_TYPES)}).",
            )
            return

        if is_root and node_type != "object":
            _add("ERROR", "ROOT_NOT_OBJECT", tool_name, path, f"Root inputSchema type must be 'object', got {node_type!r}.")

        if is_root and "additionalProperties" in node:
            _add(
                "INFO",
                "ROOT_ADDITIONAL_PROPERTIES_ADVISORY",
                tool_name,
                path,
                "Root 'additionalProperties' is MCP/OpenAI-compliant; Gemini raw FunctionDeclaration adapter strips it automatically via export_vendor_tool_schemas('google_gemini').",
            )

        # Rule 4: Array must define items with valid type
        if node_type == "array":
            items = node.get("items")
            if not isinstance(items, dict):
                _add("ERROR", "ARRAY_MISSING_ITEMS", tool_name, path, "Array parameter must declare an 'items' schema object.")
            else:
                _walk_schema(tool_name, f"{path}[]", items, is_root=False)

        # Rule 6 & 7: Object properties & required integrity
        if node_type == "object":
            props = node.get("properties")
            if not isinstance(props, dict) or len(props) == 0:
                _add(
                    "ERROR",
                    "BARE_OBJECT_NO_PROPERTIES",
                    tool_name,
                    path,
                    "Object schema has empty/missing 'properties'; Gemini & strict OpenAI-compatible gateways reject bare object types.",
                )
            else:
                req = node.get("required") or []
                if not isinstance(req, list):
                    _add("ERROR", "REQUIRED_NOT_LIST", tool_name, path, "'required' must be an array of property names.")
                else:
                    if len(req) != len(set(req)):
                        _add("ERROR", "REQUIRED_DUPLICATE", tool_name, path, f"Duplicate entries in 'required': {req}.")
                    for r in req:
                        if r not in props:
                            _add(
                                "ERROR",
                                "REQUIRED_NOT_IN_PROPERTIES",
                                tool_name,
                                path,
                                f"Required parameter '{r}' is not declared in 'properties'.",
                            )
                for prop_name, prop_schema in props.items():
                    if not isinstance(prop_schema, dict) or not str(prop_schema.get("description") or "").strip():
                        _add(
                            "ERROR",
                            "EMPTY_DESCRIPTION",
                            tool_name,
                            f"{path}.{prop_name}",
                            f"Property '{prop_name}' is missing a non-empty 'description'.",
                        )
                    _walk_schema(tool_name, f"{path}.{prop_name}", prop_schema, is_root=False)

    total_desc_chars = 0
    total_schema_chars = 0

    for t in tools:
        name = str(t.get("name") or "")
        desc = str(t.get("description") or "")
        schema = t.get("inputSchema")

        if not TOOL_NAME_RE.match(name):
            _add("ERROR", "INVALID_TOOL_NAME", name or "<unnamed>", "name", f"Tool name {name!r} violates ^[a-zA-Z0-9_-]{{1,64}}$.")
        if name in seen_names:
            _add("ERROR", "DUPLICATE_TOOL_NAME", name, "name", f"Duplicate tool name {name!r}.")
        seen_names.add(name)

        if not desc.strip():
            _add("ERROR", "EMPTY_DESCRIPTION", name, "description", "Tool description must be non-empty.")
        elif len(desc) > 1024:
            _add("WARNING", "LONG_TOOL_DESCRIPTION", name, "description", f"Tool description length {len(desc)} > 1024 chars.")

        _walk_schema(name, "root", schema, is_root=True)

        schema_json = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        full_tool_json = json.dumps(t, ensure_ascii=False, separators=(",", ":"))
        tok = estimate_text_tokens(full_tool_json)
        total_desc_chars += len(desc)
        total_schema_chars += len(schema_json)
        props_cnt = len((schema or {}).get("properties") or {}) if isinstance(schema, dict) else 0
        per_tool_metrics.append(
            {
                "name": name,
                "param_count": props_cnt,
                "description_chars": len(desc),
                "schema_chars": len(schema_json),
                "total_chars": tok["chars"],
                "est_tokens_balanced": tok["est_tokens_balanced"],
                "est_tokens_conservative": tok["est_tokens_conservative"],
            }
        )

    raw_mcp_payload = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    mcp_tok = estimate_text_tokens(raw_mcp_payload)

    # Validate vendor-adapted exports across all 7 vendor ecosystems
    vendor_matrix: dict[str, dict[str, Any]] = {}
    for vkey, vcfg in VENDOR_SCHEMA_TARGETS.items():
        adapted = export_vendor_tool_schemas(tools, vkey)
        adapted_json = json.dumps(adapted, ensure_ascii=False, separators=(",", ":"))
        v_tok = estimate_text_tokens(adapted_json)
        # Double-check Gemini strip succeeded cleanly
        has_extra_ap = '"additionalProperties"' in adapted_json if vcfg["strip_additional_properties"] else False
        v_err = [f for f in findings if f["severity"] == "ERROR"]
        vendor_matrix[vkey] = {
            "display_name": vcfg["display_name"],
            "wire_format": vcfg["wire_format"],
            "tool_count": len(adapted),
            "compatible": (len(v_err) == 0 and not has_extra_ap),
            "error_count": len(v_err) + (1 if has_extra_ap else 0),
            "payload_chars": v_tok["chars"],
            "est_tokens_balanced": v_tok["est_tokens_balanced"],
            "est_tokens_conservative": v_tok["est_tokens_conservative"],
        }

    errors = [f for f in findings if f["severity"] == "ERROR"]
    warnings = [f for f in findings if f["severity"] == "WARNING"]
    advisories = [f for f in findings if f["severity"] == "INFO"]

    report = {
        "schema_version": "1.0.0",
        "phase": "10A",
        "audited_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "PASS" if len(errors) == 0 else "FAIL",
        "frozen_tool_count_expected": enforce_frozen_count,
        "tool_count": len(tools),
        "frozen_tool_count_ok": (len(tools) == enforce_frozen_count) if enforce_frozen_count > 0 else True,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "advisory_count": len(advisories),
        "token_budget": {
            "total_description_chars": total_desc_chars,
            "total_schema_chars": total_schema_chars,
            "mcp_tools_list_chars": mcp_tok["chars"],
            "mcp_tools_list_bytes": mcp_tok["utf8_bytes"],
            "est_tokens_balanced": mcp_tok["est_tokens_balanced"],
            "est_tokens_conservative": mcp_tok["est_tokens_conservative"],
            "context_32k_usage_pct": round(100.0 * mcp_tok["est_tokens_conservative"] / 32768.0, 2),
            "context_128k_usage_pct": round(100.0 * mcp_tok["est_tokens_conservative"] / 131072.0, 2),
        },
        "vendor_compatibility_matrix": vendor_matrix,
        "per_tool_metrics": per_tool_metrics,
        "findings": findings,
    }

    if out_report_path is not None:
        out_report_path.parent.mkdir(parents=True, exist_ok=True)
        out_report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Cross-vendor JSON Schema linter for AFE-Pilot's 14 frozen MCP tools.")
    parser.add_argument("--out", type=Path, default=DEFAULT_SCHEMA_REPORT_JSON, help="Output JSON audit report path.")
    args = parser.parse_args()

    rep = lint_mcp_tool_schemas(out_report_path=args.out)
    tb = rep["token_budget"]
    print(
        f"[MCP-SCHEMA-LINT] Status={rep['status']} | Tools={rep['tool_count']}/{rep['frozen_tool_count_expected']} | "
        f"Errors={rep['error_count']} | Warnings={rep['warning_count']} | Advisories={rep['advisory_count']}"
    )
    print(
        f"  Payload={tb['mcp_tools_list_chars']} chars (~{tb['est_tokens_balanced']} balanced / "
        f"~{tb['est_tokens_conservative']} conservative tokens; {tb['context_32k_usage_pct']}% of 32K ctx)"
    )
    for vkey, vinfo in rep["vendor_compatibility_matrix"].items():
        print(
            f"  - {vinfo['display_name']:32s} [{vinfo['wire_format']:28s}]: "
            f"{'PASS' if vinfo['compatible'] else 'FAIL'} (~{vinfo['est_tokens_conservative']} tok)"
        )
    return 0 if rep["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
