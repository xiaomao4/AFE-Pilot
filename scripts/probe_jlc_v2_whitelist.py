"""Verify & inspect real JLCEDA Pro library devices for AFE-Pilot v2.0 tiered whitelist via CLI.

Resumes from `workspace/jlc_probe/v2_whitelist_probe_raw.json` (skipping parts already
verified without error), splits device lookup (`searchByProperties`) and symbol/pin
geometry fetch (`lib_Symbol.get` + `getGeometry`) into separate generous-timeout invokes
to avoid 45s cumulative timeouts, and saves incrementally after every single part.

ZERO UUIDs, LCSC part IDs, footprints, or pin numbers are ever hand-typed or guessed.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.jlc_cli import JlcSession, close_session, doctor, mode_query, resolve_cli_executable, run_cli

SYS_LIB_UUID = "0819f05c4eef4c71ace90d822a990e87"

STEP1_DEVICE_JS = r"""
const { lcscId, sysLib } = __CLI__.args;
const arr = await eda.lib_Device.searchByProperties({ supplierId: lcscId });
if (!Array.isArray(arr) || arr.length === 0) {
  return { found: false, error: 'NOT_FOUND' };
}
const item = arr[0];
const devLib = item.libraryUuid || sysLib;
const sym = item.symbol || {};
const op = item.otherProperty || {};
const symUuid = sym.uuid || item.symbolUuid || op.Symbol || '';
const symLib = sym.libraryUuid || devLib;
return {
  found: true,
  libraryUuid: devLib,
  symUuid,
  symLib,
  searchItem: item,
};
"""

STEP2_SYMBOL_JS = r"""
const { symUuid, symLib, itemName, isDualOpamp } = __CLI__.args;
if (!symUuid || !symLib) {
  return { symbolMeta: null, symbolGeometryDefault: null, subPartGeometries: {} };
}
const symFull = await eda.lib_Symbol.get(symUuid, symLib).catch((e) => ({ _error: String(e) }));
const symGeomDefault = await eda.lib_Symbol.getGeometry(symUuid, symLib).catch((e) => ({ _error: String(e) }));
const subPartGeoms = {};

const candidateSubParts = [];
const addSp = (sp) => {
  const name = typeof sp === 'string' ? sp : (sp && sp.name ? sp.name : null);
  if (name && !candidateSubParts.includes(name)) candidateSubParts.push(name);
};
if (symFull && Array.isArray(symFull.subPartNames)) symFull.subPartNames.forEach(addSp);
if (symFull && Array.isArray(symFull.subParts)) symFull.subParts.forEach(addSp);
if (symGeomDefault && Array.isArray(symGeomDefault.subParts)) symGeomDefault.subParts.forEach(addSp);

const defaultPinCount = (symGeomDefault && Array.isArray(symGeomDefault.pins)) ? symGeomDefault.pins.length : 0;
const symName = (symFull && symFull.name) || itemName || '';

// Only fetch sub-part geometries if genuinely multi-part (>1 subPart) or dual op-amp with <8 pins on default view
if (candidateSubParts.length > 1) {
  for (const spName of candidateSubParts) {
    const g = await eda.lib_Symbol.getGeometry(symUuid, symLib, spName).catch(() => undefined);
    if (g && Array.isArray(g.pins) && g.pins.length > 0) subPartGeoms[spName] = g;
  }
} else if (isDualOpamp && defaultPinCount > 0 && defaultPinCount < 8 && symName) {
  for (const suffix of ['.1', '.2', '.3']) {
    const spName = symName + suffix;
    const g = await eda.lib_Symbol.getGeometry(symUuid, symLib, spName).catch(() => undefined);
    if (g && Array.isArray(g.pins) && g.pins.length > 0) subPartGeoms[spName] = g;
  }
}

return {
  symbolMeta: symFull,
  symbolGeometryDefault: symGeomDefault,
  subPartGeometries: subPartGeoms,
};
"""


CANDIDATES = [
    {"key": "opamp_opa2333", "lcscId": "C38732", "isDualOpamp": True},
    {"key": "opamp_opa2376", "lcscId": "C46316", "isDualOpamp": True},
    {"key": "opamp_ne5532", "lcscId": "C7426", "isDualOpamp": True},
    {"key": "ina_ina333", "lcscId": "C19450", "isDualOpamp": False},
    {"key": "resistor_0805_5pct", "lcscId": "C25612", "isDualOpamp": False},
    {"key": "vref_ref3025", "lcscId": "C11334", "isDualOpamp": False},
    {"key": "vref_tl431", "lcscId": "C181103", "isDualOpamp": False},
    {"key": "diode_bat54s", "lcscId": "C83935", "isDualOpamp": False},
    {"key": "ldo_lp5907", "lcscId": "C80670", "isDualOpamp": False},
    {"key": "ldo_me6211", "lcscId": "C82942", "isDualOpamp": False},
    {"key": "ldo_xc6206", "lcscId": "C5446", "isDualOpamp": False},
    {"key": "adc_ads1115", "lcscId": "C37593", "isDualOpamp": False},
    {"key": "testpoint_smd", "lcscId": "C2906768", "isDualOpamp": False},
]


def _has_valid_pins(entry: dict) -> bool:
    if not isinstance(entry, dict) or entry.get("error"):
        return False
    sub = entry.get("subPartGeometries") or {}
    if len(sub) > 1:
        return sum(len(g.get("pins") or []) for g in sub.values() if isinstance(g, dict)) > 0
    g = entry.get("symbolGeometryDefault") or {}
    return isinstance(g, dict) and len(g.get("pins") or []) > 0


def _save_snapshot(out_path: Path, exe: str, doc: dict, mode: dict, env: dict, results: dict) -> None:
    payload = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "cli_executable": exe,
        "doctor_before": doc,
        "mode_query": mode,
        "probe": {"env": env, "results": results},
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    exe = resolve_cli_executable()
    out_dir = PROJECT_ROOT / "workspace" / "jlc_probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "v2_whitelist_probe_raw.json"

    results: dict[str, dict] = {}
    if out_path.exists():
        prev = json.loads(out_path.read_text(encoding="utf-8"))
        prev_res = (prev.get("probe") or {}).get("results") or {}
        for k, v in prev_res.items():
            if _has_valid_pins(v):
                results[k] = v
        print(f"[RESUME] Loaded {len(results)} already-verified parts: {sorted(results.keys())}", flush=True)

    todo = [c for c in CANDIDATES if c["key"] not in results]
    if not todo:
        print("[OK] All target parts are already verified in cache!", flush=True)
        return 0
    print(f"[TODO] Remaining {len(todo)} parts to verify: {[c['key'] for c in todo]}", flush=True)

    try:
        doc = doctor(executable=exe)
    except Exception as exc:
        doc = {"connected": False, "error": str(exc)}
    try:
        mode = mode_query(executable=exe)
    except Exception as exc:
        mode = {"mode": "UNKNOWN", "error": str(exc)}

    try:
        sl = run_cli(["session", "list"], executable=exe).get("value") or []
        for item in sl:
            if item.get("status") == "alive" and item.get("origin") == "cli":
                print(f"[CLI] closing stale cli session {item['sessionId']}", flush=True)
                close_session(item["sessionId"], destroy=True, executable=exe)
                time.sleep(1.5)
    except Exception:
        pass

    with JlcSession(headless=False, executable=exe) as sess:
        if not doc.get("connected"):
            doc = doctor(executable=exe)
            mode = mode_query(executable=exe)
        print(f"[CLI] opened visible sessionId={sess.session_id}", flush=True)
        env = sess.invoke(
            "return { editorVersion: eda.sys_Environment.getEditorCurrentVersion(), "
            "isClient: eda.sys_Environment.isClient(), "
            "isHalfOfflineMode: eda.sys_Environment.isHalfOfflineMode(), "
            f"systemLibraryUuid: '{SYS_LIB_UUID}' }};",
            timeout_ms=15000,
        )
        print(f"[CLI] env={json.dumps(env, ensure_ascii=False)}", flush=True)

        for idx, spec in enumerate(todo, 1):
            t0 = time.perf_counter()
            try:
                dev = sess.invoke(
                    STEP1_DEVICE_JS,
                    args_obj={"lcscId": spec["lcscId"], "sysLib": SYS_LIB_UUID},
                    timeout_ms=60000,
                )
                if not dev.get("found"):
                    it = {"key": spec["key"], "lcscId": spec["lcscId"], "error": dev.get("error", "NOT_FOUND")}
                else:
                    s_item = dev["searchItem"]
                    sym_res = sess.invoke(
                        STEP2_SYMBOL_JS,
                        args_obj={
                            "symUuid": dev["symUuid"],
                            "symLib": dev["symLib"],
                            "itemName": s_item.get("name", ""),
                            "isDualOpamp": bool(spec.get("isDualOpamp")),
                        },
                        timeout_ms=90000,
                    )
                    it = {
                        "key": spec["key"],
                        "lcscId": spec["lcscId"],
                        "libraryUuid": dev["libraryUuid"],
                        "searchItem": s_item,
                        "symbolMeta": sym_res["symbolMeta"],
                        "symbolGeometryDefault": sym_res["symbolGeometryDefault"],
                        "subPartGeometries": sym_res["subPartGeometries"],
                    }
            except Exception as exc:
                it = {"key": spec["key"], "lcscId": spec["lcscId"], "error": str(exc)}

            elapsed = time.perf_counter() - t0
            results[spec["key"]] = it
            _save_snapshot(out_path, exe, doc, mode, env, results)

            if it.get("error"):
                print(f"  [{idx:02d}/{len(todo)}] [MISS] {spec['key']} ({spec['lcscId']}, {elapsed:.1f}s): {it['error']}", flush=True)
                continue

            s = it["searchItem"]
            op = s.get("otherProperty") or {}
            fp_name = (s.get("footprint") or {}).get("name") or s.get("footprintName") or op.get("Supplier Footprint") or ""
            sub_geoms = it.get("subPartGeometries") or {}
            g = it.get("symbolGeometryDefault") or {}
            pins = []
            if len(sub_geoms) > 1:
                for spn, sg in sub_geoms.items():
                    for p in sg.get("pins") or []:
                        pins.append((f"{spn.split('.')[-1]}:{p.get('pinNumber')}", p.get("pinName")))
            else:
                src = next(iter(sub_geoms.values())) if sub_geoms else g
                for p in (src.get("pins") or []) if isinstance(src, dict) else []:
                    pins.append((str(p.get("pinNumber")), p.get("pinName")))
            print(
                f"  [{idx:02d}/{len(todo)}] [OK] {spec['key']} | {spec['lcscId']} ({elapsed:.1f}s) "
                f"| {op.get('JLCPCB Part Class', '-')} | name={s.get('name')} | fp={fp_name} "
                f"| subParts={list(sub_geoms.keys())} | pins({len(pins)})={pins}",
                flush=True,
            )

    print("[CLI] session closed with --destroy", flush=True)
    ok_cnt = sum(1 for v in results.values() if _has_valid_pins(v))
    print(f"[OK] Probe complete: {ok_cnt}/{len(CANDIDATES)} parts verified in {out_path.as_posix()}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
