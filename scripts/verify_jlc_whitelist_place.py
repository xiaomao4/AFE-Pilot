"""Minimal end-to-end JLCEDA Pro CLI smoke verification for configs/jlc_basic_parts.json whitelist.

Creates a brand-new isolated `.eprj3` test project under JLCEDA's allowed project root,
places EVERY whitelisted component (both dual op-amps with all sub-parts, 0805 resistor
with Value override, 0805 100nF decoupling cap, 0805 C0G cap, and 2.54mm 1x1P..1x4P
headers) strictly from `configs/jlc_basic_parts.json`, reads back attributes & pin
geometry via Source APIs, sets No-Connect on unused test pins, runs SCH DRC & Netlist,
verifies disk persistence, and closes the CLI session with `--destroy`.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.jlc_cli import JlcSession, doctor, mode_query, resolve_cli_executable, session_list

PARTS_JSON = PROJECT_ROOT / "configs" / "jlc_basic_parts.json"
REPORT_OUT = PROJECT_ROOT / "outputs" / "jlc_whitelist_verify_report.json"

CREATE_BLANK_PROJECT_JS = r"""
const { projectName } = __CLI__.args;
const sleep = (ms) => new Promise((resolve) => {
  eda.sys_Timer.setTimeoutTimer('create-' + Math.random().toString(36).slice(2), ms, resolve);
});
const projectsPaths = await eda.sys_FileSystem.getProjectsPaths();
const projectUuid = await eda.dmt_Project.createProject(
  projectName,
  projectName,
  undefined,
  undefined,
  'AFE Stage-2 JLC whitelist automated placement smoke test',
  undefined,
  'eprj3'
);
if (!projectUuid) {
  throw new Error('DMT_Project.createProject returned undefined');
}
await sleep(1500);
return { projectUuid, projectsPaths };
"""

VERIFY_JS = r"""
const { placements, projectPath } = __CLI__.args;

const sleep = (ms) => new Promise((resolve) => {
  eda.sys_Timer.setTimeoutTimer('ver-' + Math.random().toString(36).slice(2), ms, resolve);
});

// 1. Wait for the opened .eprj3 project to mount and become active
const projectsPaths = await eda.sys_FileSystem.getProjectsPaths();
await eda.dmt_Project.waitForReady(projectPath, 30000).catch(() => false);

let curProj = null;
for (let i = 0; i < 30; i++) {
  curProj = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
  if (curProj && curProj.uuid) break;
  await sleep(500);
}
if (!curProj || !curProj.uuid) {
  // Fallback: locate by project name/path from getAllProjectsUuid and openProject
  const allUuids = await eda.dmt_Project.getAllProjectsUuid().catch(() => []);
  const targetName = String(projectPath || '').split('/').pop().replace(/\.eprj3$/i, '');
  let foundUuid = null;
  for (const u of (allUuids || [])) {
    const info = await eda.dmt_Project.getProjectInfo(u).catch(() => null);
    if (info && (info.name === targetName || info.friendlyName === targetName)) {
      foundUuid = u;
      break;
    }
  }
  if (!foundUuid) {
    throw new Error(`No active project in session and could not match ${targetName} among ${allUuids?.length || 0} projects`);
  }
  const opened = await eda.dmt_Project.openProject(foundUuid);
  if (!opened) {
    throw new Error(`openProject(${foundUuid}) returned false`);
  }
  for (let i = 0; i < 30; i++) {
    curProj = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
    if (curProj && curProj.uuid === foundUuid) break;
    await sleep(500);
  }
}
if (!curProj || !curProj.uuid) {
  throw new Error(`Project still not active after openProject: ${JSON.stringify(curProj)}`);
}
const projectUuid = curProj.uuid;
const projReady = await eda.dmt_Project.waitForReady(projectUuid, 30000);
if (!projReady) {
  throw new Error(`DMT_Project.waitForReady(${projectUuid}) returned false`);
}

// 2. Create a fresh schematic (automatically includes page p1) and open it
const schematicUuid = await eda.dmt_Schematic.createSchematic();
if (!schematicUuid) {
  throw new Error('DMT_Schematic.createSchematic returned undefined');
}
let schInfo = null;
for (let i = 0; i < 20; i++) {
  await eda.dmt_Project.waitForReady(projectUuid, 10000).catch(() => false);
  schInfo = await eda.dmt_Schematic.getSchematicInfo(schematicUuid).catch(() => null);
  if (schInfo && Array.isArray(schInfo.page) && schInfo.page.length > 0) break;
  await sleep(500);
}
if (!schInfo || !Array.isArray(schInfo.page) || schInfo.page.length === 0) {
  throw new Error(`Unexpected schematic info: ${JSON.stringify(schInfo)}`);
}
const pageInfo = schInfo.page[0];
const tabId = await eda.dmt_EditorControl.openDocument(pageInfo.uuid);
if (!tabId) {
  throw new Error(`openDocument(${pageInfo.uuid}) returned undefined`);
}
const docReady = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
if (!docReady) {
  throw new Error(`waitForDocumentReady(${tabId}) returned false`);
}

const identity = {
  projectId: projectUuid,
  schematicName: schInfo.name,
  pageName: pageInfo.name,
};

// 3. Place every whitelisted item via SCH_SourcePrimitiveComponent.add
const placedRecords = [];
for (const item of placements) {
  const opts = {
    ...identity,
    libraryUuid: item.libraryUuid,
    name: item.deviceName,
    x: item.x,
    y: item.y,
    designator: item.designator,
    rotation: item.rotation || 0,
    mirror: false,
  };
  if (item.subPartName) {
    opts.subPartName = item.subPartName;
  }
  if (item.properties && Object.keys(item.properties).length > 0) {
    opts.properties = item.properties;
  }

  const addRes = await eda.sch_SourcePrimitiveComponent.add(opts);
  if (!addRes || !addRes.ok) {
    throw new Error(
      `SCH_SourcePrimitiveComponent.add failed for ${item.key} (${item.deviceName}, subPart=${item.subPartName}): `
      + JSON.stringify(addRes)
    );
  }
  placedRecords.push({
    key: item.key,
    expectedLcscId: item.expectedLcscId,
    expectedPinNumbers: item.expectedPinNumbers,
    expectedPinNames: item.expectedPinNames,
    expectedAllDevicePinNames: item.expectedAllDevicePinNames,
    expectedSubPartName: item.subPartName || null,
    addValue: addRes.value,
  });
}

// 4. Wait for persist barrier, then read back attributes and pin geometry via Source APIs
const persist1 = await eda.sch_SourceDocument.waitForPersistReady({ projectId: projectUuid, timeoutMs: 60000 });
if (!persist1 || !persist1.ok) {
  throw new Error(`waitForPersistReady (after add) failed: ${JSON.stringify(persist1)}`);
}

const readbacks = [];
for (const rec of placedRecords) {
  const primId = rec.addValue.primitiveId;
  const getRes = await eda.sch_SourcePrimitiveComponent.get({ ...identity, primitiveId: primId });
  if (!getRes || !getRes.ok) {
    throw new Error(`SCH_SourcePrimitiveComponent.get failed for ${rec.key}: ${JSON.stringify(getRes)}`);
  }
  const pinRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: primId });
  if (!pinRes || !pinRes.ok) {
    throw new Error(`SCH_SourcePin.getGeometry failed for ${rec.key}: ${JSON.stringify(pinRes)}`);
  }

  // Mark all pins No-Connect so DRC checks pure placement validity without floating-pin noise
  const ncResults = [];
  for (const p of (pinRes.value || [])) {
    const nc = await eda.sch_SourcePin.setNoConnect({
      ...identity,
      primitiveId: primId,
      pinId: p.pinId,
      noConnect: true,
    });
    if (!nc || !nc.ok) {
      throw new Error(`setNoConnect failed for ${rec.key} pin ${p.pinId}: ${JSON.stringify(nc)}`);
    }
    ncResults.push(p.pinNumber);
  }

  readbacks.push({
    key: rec.key,
    primitiveId: primId,
    designator: getRes.value.designator,
    expectedLcscId: rec.expectedLcscId,
    expectedPinNumbers: rec.expectedPinNumbers,
    expectedPinNames: rec.expectedPinNames,
    expectedAllDevicePinNames: rec.expectedAllDevicePinNames,
    expectedSubPartName: rec.expectedSubPartName,
    componentGet: getRes.value,
    pinGeometry: pinRes.value,
    noConnectSetPins: ncResults,
  });
}

// 5. Wait for both disk persistence & canvas read-model consistency before DRC & Netlist
const persist2 = await eda.sch_SourceDocument.waitForPersistReady({ projectId: projectUuid, timeoutMs: 60000 });
if (!persist2 || !persist2.ok) {
  throw new Error(`waitForPersistReady (after noConnect) failed: ${JSON.stringify(persist2)}`);
}
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });

// Run schematic DRC (verbose mode) and read JLCEDA netlist
const drcViolations = await eda.sch_Drc.check(true, false, true);
const drcBoolPassed = await eda.sch_Drc.check(true, false, false);
const netlistRaw = await eda.sch_Netlist.getNetlist('JLCEDA');

return {
  env: {
    editorVersion: eda.sys_Environment.getEditorCurrentVersion(),
    isClient: eda.sys_Environment.isClient(),
    isHalfOfflineMode: eda.sys_Environment.isHalfOfflineMode(),
    projectsPaths,
  },
  project: curProj,
  identity,
  persistAfterAdd: persist1,
  persistAfterNoConnect: persist2,
  consistent,
  readbacks,
  drc: {
    boolPassed: drcBoolPassed,
    violations: drcViolations,
  },
  netlistRaw,
};
"""


def _build_placements(parts: dict[str, Any]) -> list[dict[str, Any]]:
    wl = parts["jlc_whitelist"]
    placements: list[dict[str, Any]] = []

    # 1. LM358 SOP-8 (both sub-parts: Ch A + PWR, Ch B)
    lm = wl["opamps"]["LM358"]
    lm_a_sp = lm["pin_map"]["channel_a"]["sub_part_name"]
    lm_b_sp = lm["pin_map"]["channel_b"]["sub_part_name"]
    lm_a_pins = [p for p in lm["pins"] if p["sub_part_name"] == lm_a_sp]
    lm_b_pins = [p for p in lm["pins"] if p["sub_part_name"] == lm_b_sp]
    placements.append(
        {
            "key": "opamp_LM358_chA_pwr",
            "libraryUuid": lm["library_uuid"],
            "deviceName": lm["device_name"],
            "subPartName": lm_a_sp,
            "designator": "U1.1",
            "x": 200,
            "y": 500,
            "expectedLcscId": lm["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in lm_a_pins],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in lm_a_pins},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in lm["pins"]},
        }
    )
    placements.append(
        {
            "key": "opamp_LM358_chB",
            "libraryUuid": lm["library_uuid"],
            "deviceName": lm["device_name"],
            "subPartName": lm_b_sp,
            "designator": "U1.2",
            "x": 380,
            "y": 500,
            "expectedLcscId": lm["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in lm_b_pins],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in lm_b_pins},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in lm["pins"]},
        }
    )

    # 2. MCP6002 SOIC-8 (both sub-parts: NOTE .2 is Ch A + PWR, .1 is Ch B!)
    mc = wl["opamps"]["MCP6002"]
    mc_a_sp = mc["pin_map"]["channel_a"]["sub_part_name"]
    mc_b_sp = mc["pin_map"]["channel_b"]["sub_part_name"]
    mc_a_pins = [p for p in mc["pins"] if p["sub_part_name"] == mc_a_sp]
    mc_b_pins = [p for p in mc["pins"] if p["sub_part_name"] == mc_b_sp]
    placements.append(
        {
            "key": "opamp_MCP6002_chA_pwr",
            "libraryUuid": mc["library_uuid"],
            "deviceName": mc["device_name"],
            "subPartName": mc_a_sp,
            "designator": "U2.1",
            "x": 580,
            "y": 500,
            "expectedLcscId": mc["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in mc_a_pins],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in mc_a_pins},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in mc["pins"]},
        }
    )
    placements.append(
        {
            "key": "opamp_MCP6002_chB",
            "libraryUuid": mc["library_uuid"],
            "deviceName": mc["device_name"],
            "subPartName": mc_b_sp,
            "designator": "U2.2",
            "x": 760,
            "y": 500,
            "expectedLcscId": mc["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in mc_b_pins],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in mc_b_pins},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in mc["pins"]},
        }
    )

    # 3. 0805 SMD passives (placed cleanly inside A4 sheet frame)
    res = wl["passives"]["resistor_0805_template"]
    placements.append(
        {
            "key": "resistor_0805_template",
            "libraryUuid": res["library_uuid"],
            "deviceName": res["device_name"],
            "designator": "R1",
            "x": 200,
            "y": 360,
            "expectedLcscId": res["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in res["pins"]],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in res["pins"]},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in res["pins"]},
        }
    )

    cap_dec = wl["passives"]["capacitor_0805_100nf_decoupling"]
    placements.append(
        {
            "key": "capacitor_0805_100nf_decoupling",
            "libraryUuid": cap_dec["library_uuid"],
            "deviceName": cap_dec["device_name"],
            "designator": "C1",
            "x": 360,
            "y": 360,
            "expectedLcscId": cap_dec["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in cap_dec["pins"]],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in cap_dec["pins"]},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in cap_dec["pins"]},
        }
    )

    cap_c0g = wl["passives"]["capacitor_0805_c0g_template"]
    placements.append(
        {
            "key": "capacitor_0805_c0g_template",
            "libraryUuid": cap_c0g["library_uuid"],
            "deviceName": cap_c0g["device_name"],
            "designator": "C2",
            "x": 520,
            "y": 360,
            "expectedLcscId": cap_c0g["lcsc_part_id"],
            "expectedPinNumbers": [p["pin_number"] for p in cap_c0g["pins"]],
            "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in cap_c0g["pins"]},
            "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in cap_c0g["pins"]},
        }
    )

    # 4. 2.54mm Pin Headers (1x1P, 1x2P, 1x3P, 1x4P) well inside A4 sheet frame
    hdr_coords = [("1x1P", "H1", 200, 220), ("1x2P", "H2", 360, 220), ("1x3P", "H3", 520, 220), ("1x4P", "H4", 680, 220)]
    for size_key, des, hx, hy in hdr_coords:
        hdr = wl["headers_2p54mm"][size_key]
        placements.append(
            {
                "key": f"header_2p54_{size_key}",
                "libraryUuid": hdr["library_uuid"],
                "deviceName": hdr["device_name"],
                "designator": des,
                "x": hx,
                "y": hy,
                "expectedLcscId": hdr["lcsc_part_id"],
                "expectedPinNumbers": [p["pin_number"] for p in hdr["pins"]],
                "expectedPinNames": {p["pin_number"]: p["pin_name"] for p in hdr["pins"]},
                "expectedAllDevicePinNames": {p["pin_number"]: p["pin_name"] for p in hdr["pins"]},
            }
        )

    return placements


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify JLCEDA whitelist placement in a blank .eprj3 project.")
    parser.add_argument(
        "--project-path",
        type=Path,
        default=None,
        help="Optional existing blank .eprj3 file path; if omitted, creates a brand-new .eprj3 project.",
    )
    cli_args = parser.parse_args()

    exe = resolve_cli_executable()
    doc_before = doctor(executable=exe)
    mode = mode_query(executable=exe)
    parts = json.loads(PARTS_JSON.read_text(encoding="utf-8"))
    placements = _build_placements(parts)

    print(f"[CLI] executable={exe}", flush=True)
    print(f"[CLI] doctor={json.dumps(doc_before, ensure_ascii=False)}", flush=True)
    print(f"[CLI] mode={json.dumps(mode, ensure_ascii=False)}", flush=True)

    if cli_args.project_path is not None:
        eprj3_path = cli_args.project_path.resolve()
        if not eprj3_path.exists():
            raise FileNotFoundError(f"Specified --project-path does not exist: {eprj3_path}")
        project_name = eprj3_path.stem
        print(f"[VERIFY] reusing blank test project={eprj3_path.as_posix()}", flush=True)
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        project_name = f"afe-whitelist-smoke-{stamp}"
        print(f"[VERIFY] creating blank test project={project_name}", flush=True)
        with JlcSession(headless=True, executable=exe) as creator_sess:
            created = creator_sess.invoke(
                CREATE_BLANK_PROJECT_JS,
                args_obj={"projectName": project_name},
                timeout_ms=60000,
            )
        eprj3_path = None
        for root_str in created.get("projectsPaths") or []:
            cand = Path(root_str) / project_name / f"{project_name}.eprj3"
            if cand.exists():
                eprj3_path = cand.resolve()
                break
        if eprj3_path is None:
            raise FileNotFoundError(f"Could not find created .eprj3 for {project_name} under {created.get('projectsPaths')}")
        print(f"[VERIFY] created blank .eprj3 at {eprj3_path.as_posix()}", flush=True)

    print(f"[VERIFY] opening .eprj3 session (headless=False for cloud library decryption) for {len(placements)} placements...", flush=True)
    with JlcSession(project_path=eprj3_path, headless=False, executable=exe) as sess:
        print(f"[CLI] opened project sessionId={sess.session_id}", flush=True)
        result = sess.invoke(
            VERIFY_JS,
            args_obj={"placements": placements, "projectPath": eprj3_path.as_posix()},
            timeout_ms=180000,
        )
    sessions_after = session_list(executable=exe)
    active_sessions_after = [s for s in sessions_after if s.get("status") != "closed"]
    print(
        f"[CLI] session closed with --destroy; active sessions remaining={len(active_sessions_after)}",
        flush=True,
    )

    # Validate every placed item against whitelist expectations
    checks: list[dict[str, Any]] = []
    all_ok = True
    for rb in result["readbacks"]:
        comp = rb["componentGet"] or {}
        props = comp.get("properties") or {}
        actual_subpart = comp.get("subPartName")
        actual_pins = {str(p["pinNumber"]): str(p["pinName"]) for p in (rb["pinGeometry"] or [])}
        expected_subpart_pins = rb["expectedPinNames"]
        expected_all_pins = rb.get("expectedAllDevicePinNames") or expected_subpart_pins
        actual_lcsc = props.get("Supplier Part") or ""
        actual_fp = props.get("FootprintName") or props.get("Supplier Footprint") or props.get("Footprint") or ""
        actual_val = props.get("Value") or props.get("Manufacturer Part") or props.get("Name") or ""

        lcsc_ok = actual_lcsc == rb["expectedLcscId"]
        subpart_ok = (rb["expectedSubPartName"] is None) or (actual_subpart == rb["expectedSubPartName"])
        # Note: SCH_SourcePin.getGeometry returns all pins of a multi-part symbol in v4.1.126;
        # verify exact match against expected_subpart_pins OR expected_all_pins (and sub-part pins are a subset).
        pins_ok = (
            actual_pins == expected_subpart_pins
            or (actual_pins == expected_all_pins and all(actual_pins.get(k) == v for k, v in expected_subpart_pins.items()))
        )
        item_ok = lcsc_ok and subpart_ok and pins_ok
        if not item_ok:
            all_ok = False

        checks.append(
            {
                "key": rb["key"],
                "designator": rb["designator"],
                "primitive_id": rb["primitiveId"],
                "sub_part_name": actual_subpart,
                "expected_sub_part_name": rb["expectedSubPartName"],
                "expected_lcsc": rb["expectedLcscId"],
                "actual_lcsc": actual_lcsc,
                "actual_footprint": actual_fp,
                "actual_value": actual_val,
                "pin_count": len(actual_pins),
                "actual_pins": actual_pins,
                "lcsc_match": lcsc_ok,
                "subpart_match": subpart_ok,
                "pins_match": pins_ok,
                "pass": item_ok,
            }
        )

    # Check DRC violations (separate errors vs warnings)
    raw_violations = result["drc"]["violations"] or []
    drc_errors = [
        v for v in raw_violations if isinstance(v, dict) and v.get("type") in ("fatalError", "error")
    ]
    drc_warns = [
        v for v in raw_violations if isinstance(v, dict) and v.get("type") not in ("fatalError", "error")
    ]

    # Check disk persistence of created .eprj3 project
    disk_files: list[str] = []
    proj_roots = result["env"].get("projectsPaths") or []
    proj_dir_found = None
    for root_str in proj_roots:
        root_p = Path(root_str)
        if not root_p.exists():
            continue
        for cand in root_p.glob(f"*{project_name}*"):
            proj_dir_found = cand
            if cand.is_dir():
                disk_files = [p.relative_to(cand).as_posix() for p in cand.rglob("*") if p.is_file()]
            else:
                disk_files = [cand.name]
            break

    netlist_parsed = None
    try:
        netlist_parsed = json.loads(result["netlistRaw"]) if result["netlistRaw"] else None
    except json.JSONDecodeError:
        netlist_parsed = {"raw_len": len(result["netlistRaw"] or "")}

    overall_pass = all_ok and len(drc_errors) == 0 and len(disk_files) > 0

    report = {
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "cli_executable": exe,
        "editor_version": result["env"]["editorVersion"],
        "mode": mode["mode"],
        "test_project_name": project_name,
        "test_project_uuid": result["project"]["uuid"],
        "test_project_disk_path": proj_dir_found.as_posix() if proj_dir_found else None,
        "disk_file_count": len(disk_files),
        "identity": result["identity"],
        "persist_after_add": result["persistAfterAdd"],
        "persist_after_noconnect": result["persistAfterNoConnect"],
        "consistent": result["consistent"],
        "placement_checks": checks,
        "drc_summary": {
            "bool_passed": result["drc"]["boolPassed"],
            "error_count": len(drc_errors),
            "warn_count": len(drc_warns),
            "errors": drc_errors,
            "warnings": drc_warns,
        },
        "netlist_component_count": (
            len(netlist_parsed.get("components", {}))
            if isinstance(netlist_parsed, dict) and isinstance(netlist_parsed.get("components"), (dict, list))
            else None
        ),
        "active_sessions_after_close": active_sessions_after,
        "status": "PASS" if overall_pass else "FAIL",
    }

    REPORT_OUT.parent.mkdir(parents=True, exist_ok=True)
    REPORT_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print("\n=== PLACEMENT READBACK SUMMARY ===")
    for c in checks:
        mark = "PASS" if c["pass"] else "FAIL"
        print(
            f"  [{mark}] {c['key']:32s} | des={c['designator']:5s} | LCSC={c['actual_lcsc']:9s} "
            f"| fp={c['actual_footprint']} | val={c['actual_value']} | pins={c['pin_count']}"
        )
    print(f"\n=== DRC & DISK SUMMARY ===")
    print(f"  DRC errors={len(drc_errors)}, warnings={len(drc_warns)}, boolPassed={result['drc']['boolPassed']}")
    if drc_warns:
        for w in drc_warns[:10]:
            print("   warn:", json.dumps(w, ensure_ascii=False))
    if drc_errors:
        for e in drc_errors[:10]:
            print("   ERR :", json.dumps(e, ensure_ascii=False))
    print(f"  Project disk path={report['test_project_disk_path']} (files={len(disk_files)})")
    print(f"  Report saved to={REPORT_OUT.as_posix()}")
    print(f"  OVERALL STATUS: {report['status']}")

    return 0 if overall_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
