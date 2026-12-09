"""Probe real JLCEDA Pro library devices, footprints, symbols, and exact pin maps via CLI.

Never fabricates UUIDs, LCSC part IDs, footprints, or pin numbers.
Saves raw probe evidence to `workspace/jlc_probe/whitelist_probe_raw.json`.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.jlc_cli import JlcSession, doctor, mode_query, resolve_cli_executable

PROBE_JS = r"""
const targets = __CLI__.args.targets;

const sleep = (ms) => new Promise((resolve) => {
  eda.sys_Timer.setTimeoutTimer('probe-wait-' + Math.random().toString(36).slice(2), ms, resolve);
});

async function safeSearch(keyword, itemsOfPage = 25) {
  let lastErr = null;
  for (let attempt = 0; attempt < 8; attempt++) {
    try {
      const res = await eda.lib_Device.search(keyword, undefined, undefined, undefined, itemsOfPage, 1);
      if (Array.isArray(res)) return res;
      return [];
    } catch (e) {
      lastErr = String(e && e.message ? e.message : e);
      await sleep(1000);
    }
  }
  throw new Error(`lib_Device.search('${keyword}') failed after retries: ${lastErr}`);
}

async function inspectDevice(item) {
  const full = await eda.lib_Device.get(item.uuid, item.libraryUuid).catch((e) => ({ _error: String(e) }));
  const sym = full && full.symbol ? full.symbol : (item.symbol || null);
  const fp = full && full.footprint ? full.footprint : (item.footprint || null);

  let symFull = null;
  let symGeomDefault = null;
  const subPartGeoms = {};

  if (sym && sym.uuid && sym.libraryUuid) {
    symFull = await eda.lib_Symbol.get(sym.uuid, sym.libraryUuid).catch((e) => ({ _error: String(e) }));
    symGeomDefault = await eda.lib_Symbol.getGeometry(sym.uuid, sym.libraryUuid).catch((e) => ({ _error: String(e) }));

    // Check if symbol has multiple sub-parts (e.g. dual op-amp A/B/PWR)
    const candidateSubParts = [];
    if (symFull && Array.isArray(symFull.subParts)) {
      for (const sp of symFull.subParts) {
        if (typeof sp === 'string') candidateSubParts.push(sp);
        else if (sp && sp.name) candidateSubParts.push(sp.name);
      }
    }
    if (symGeomDefault && Array.isArray(symGeomDefault.subParts)) {
      for (const sp of symGeomDefault.subParts) {
        if (typeof sp === 'string' && !candidateSubParts.includes(sp)) candidateSubParts.push(sp);
      }
    }
    // Also probe standard ".1", ".2", ".3" if symbol name exists and multi-part suspected
    const symName = (symFull && symFull.name) || (sym && sym.name) || '';
    if (symName && full && (full.name || '').match(/LM358|MCP6002/i)) {
      for (const suffix of ['.1', '.2', '.3', '.4']) {
        const probeName = symName + suffix;
        if (!candidateSubParts.includes(probeName)) {
          const g = await eda.lib_Symbol.getGeometry(sym.uuid, sym.libraryUuid, probeName).catch(() => undefined);
          if (g && Array.isArray(g.pins) && g.pins.length > 0) {
            subPartGeoms[probeName] = g;
          }
        }
      }
    }
    for (const spName of candidateSubParts) {
      if (!subPartGeoms[spName]) {
        const g = await eda.lib_Symbol.getGeometry(sym.uuid, sym.libraryUuid, spName).catch(() => undefined);
        if (g) subPartGeoms[spName] = g;
      }
    }
  }

  return {
    searchItem: item,
    deviceDetail: full,
    symbolMeta: symFull,
    symbolGeometryDefault: symGeomDefault,
    subPartGeometries: subPartGeoms,
  };
}

const env = {
  editorVersion: eda.sys_Environment.getEditorCurrentVersion(),
  isClient: eda.sys_Environment.isClient(),
  isHalfOfflineMode: eda.sys_Environment.isHalfOfflineMode(),
  projectsPaths: await eda.sys_FileSystem.getProjectsPaths(),
};

const out = { env, results: {} };

for (const t of targets) {
  const allCandidates = [];
  const seen = new Set();
  for (const kw of t.keywords) {
    const hits = await safeSearch(kw, t.limit || 25);
    for (const h of hits) {
      const sid = String(h.supplierId || '');
      if (!sid || /^C99/i.test(sid)) continue; // Exclude community pseudo-IDs
      const key = `${h.libraryUuid}:${h.uuid}`;
      if (seen.has(key)) continue;
      seen.add(key);
      allCandidates.push({ keyword: kw, ...h });
    }
  }

  // Filter by regex if provided
  const fpRe = t.footprintRegex ? new RegExp(t.footprintRegex, 'i') : null;
  const nameRe = t.nameRegex ? new RegExp(t.nameRegex, 'i') : null;
  const filtered = allCandidates.filter((c) => {
    const fpName = String((c.footprint && c.footprint.name) || c.footprintName || '');
    const nameStr = String(c.name || '') + ' ' + String(c.description || '') + ' ' + String(c.manufacturerId || '');
    if (fpRe && !fpRe.test(fpName) && !fpRe.test(nameStr)) return false;
    if (nameRe && !nameRe.test(nameStr)) return false;
    return true;
  });

  const pool = filtered.length > 0 ? filtered : allCandidates;
  const inspectCount = Math.min(pool.length, t.inspectMax || 5);
  const inspected = [];
  for (let i = 0; i < inspectCount; i++) {
    inspected.push(await inspectDevice(pool[i]));
  }

  out.results[t.key] = {
    totalNonC99Candidates: allCandidates.length,
    filteredCandidates: filtered.length,
    inspected,
  };
}

return out;
"""


TARGETS = [
    {
        "key": "opamp_lm358_sop8",
        "keywords": ["LM358 SOP-8", "LM358DR", "LM358"],
        "nameRegex": r"LM358",
        "footprintRegex": r"SOP-8",
        "limit": 25,
        "inspectMax": 5,
    },
    {
        "key": "opamp_mcp6002_soic8",
        "keywords": ["MCP6002-I/SN", "MCP6002 SOIC-8", "MCP6002"],
        "nameRegex": r"MCP6002",
        "footprintRegex": r"SOIC-8|SOP-8",
        "limit": 25,
        "inspectMax": 5,
    },
    {
        "key": "resistor_0805_10k",
        "keywords": ["10k 0805 1%", "0805W8F1002T5E"],
        "nameRegex": r"10k|10K|1002",
        "footprintRegex": r"0805",
        "limit": 25,
        "inspectMax": 4,
    },
    {
        "key": "capacitor_0805_100nf",
        "keywords": ["100nF 0805 X7R 50V", "CL21B104KBCNNNC"],
        "nameRegex": r"100nF|0\.1uF|104",
        "footprintRegex": r"0805",
        "limit": 25,
        "inspectMax": 4,
    },
    {
        "key": "capacitor_0805_10nf_c0g",
        "keywords": ["10nF 0805 C0G 50V", "1nF 0805 C0G 50V"],
        "nameRegex": r"10nF|1nF|103|102",
        "footprintRegex": r"0805",
        "limit": 25,
        "inspectMax": 4,
    },
    {
        "key": "header_2p54_1x1p",
        "keywords": ["2.54mm 1x1P 排针", "HDR-TH_1P-P2.54", "PinHeader 1x1 2.54"],
        "footprintRegex": r"2\.54|1P|1x1",
        "limit": 25,
        "inspectMax": 5,
    },
    {
        "key": "header_2p54_1x2p",
        "keywords": ["2.54mm 1x2P 排针", "HDR-TH_2P-P2.54", "PinHeader 1x2 2.54"],
        "footprintRegex": r"2\.54|2P|1x2",
        "limit": 25,
        "inspectMax": 5,
    },
    {
        "key": "header_2p54_1x3p",
        "keywords": ["2.54mm 1x3P 排针", "HDR-TH_3P-P2.54", "PinHeader 1x3 2.54"],
        "footprintRegex": r"2\.54|3P|1x3",
        "limit": 25,
        "inspectMax": 5,
    },
    {
        "key": "header_2p54_1x4p",
        "keywords": ["2.54mm 1x4P 排针", "HDR-TH_4P-P2.54", "PinHeader 1x4 2.54"],
        "footprintRegex": r"2\.54|4P|1x4",
        "limit": 25,
        "inspectMax": 5,
    },
]


def main() -> int:
    exe = resolve_cli_executable()
    doc = doctor(executable=exe)
    mode = mode_query(executable=exe)
    print(f"[CLI] executable={exe}")
    print(f"[CLI] doctor={json.dumps(doc, ensure_ascii=False)}")
    print(f"[CLI] mode={json.dumps(mode, ensure_ascii=False)}")

    out_dir = PROJECT_ROOT / "workspace" / "jlc_probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "whitelist_probe_raw.json"

    with JlcSession(headless=True, executable=exe) as sess:
        print(f"[CLI] opened headless sessionId={sess.session_id}")
        raw = sess.invoke(PROBE_JS, args_obj={"targets": TARGETS}, timeout_ms=180000)
    print("[CLI] session closed with --destroy")

    payload = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "cli_executable": exe,
        "doctor_before": doc,
        "mode_query": mode,
        "probe": raw,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OK] Saved raw probe output to {out_path.as_posix()}")

    # Print concise summary table
    for key, entry in raw["results"].items():
        print(f"\n=== {key} (candidates={entry['totalNonC99Candidates']}, filtered={entry['filteredCandidates']}) ===")
        for idx, item in enumerate(entry["inspected"]):
            s = item["searchItem"]
            d = item["deviceDetail"] or {}
            g = item["symbolGeometryDefault"] or {}
            sub_geoms = item["subPartGeometries"] or {}
            pins_default = g.get("pins") if isinstance(g, dict) else None
            pin_count = len(pins_default) if isinstance(pins_default, list) else -1
            fp_name = (
                (d.get("footprint") or {}).get("name")
                or (s.get("footprint") or {}).get("name")
                or s.get("footprintName")
                or ""
            )
            print(
                f"  [{idx}] {s.get('supplierId')} | name={s.get('name')} | fp={fp_name} "
                f"| sym={(d.get('symbol') or {}).get('name')} | defaultPins={pin_count} "
                f"| subParts={list(sub_geoms.keys())}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
