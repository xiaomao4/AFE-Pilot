"""Targeted probe for exact 1x1P/1x2P/1x3P/1x4P 2.54mm straight pin headers
and classic JLCPCB Basic Parts (LM358DR, 0805 10k, 0805 100nF) via lceda-pro CLI.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.jlc_cli import JlcSession, resolve_cli_executable

TARGETED_PROBE_JS = r"""
const { basicLcscIds, headerSpecs } = __CLI__.args;

const sleep = (ms) => new Promise((resolve) => {
  eda.sys_Timer.setTimeoutTimer('probe2-' + Math.random().toString(36).slice(2), ms, resolve);
});

async function safeSearch(keyword, itemsOfPage = 30) {
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      const res = await eda.lib_Device.search(keyword, undefined, undefined, undefined, itemsOfPage, 1);
      return Array.isArray(res) ? res : [];
    } catch (e) {
      await sleep(1000);
    }
  }
  return [];
}

async function inspectItem(item) {
  const full = await eda.lib_Device.get(item.uuid, item.libraryUuid).catch((e) => ({ _error: String(e) }));
  const sym = (full && full.association && full.association.symbol) || item.symbol || null;
  let symMeta = null;
  let defaultGeom = null;
  const subPartGeoms = {};
  if (sym && sym.uuid && sym.libraryUuid) {
    symMeta = await eda.lib_Symbol.get(sym.uuid, sym.libraryUuid).catch((e) => ({ _error: String(e) }));
    defaultGeom = await eda.lib_Symbol.getGeometry(sym.uuid, sym.libraryUuid).catch((e) => ({ _error: String(e) }));
    const spNames = (full && Array.isArray(full.subPartNames) && full.subPartNames)
      || (symMeta && Array.isArray(symMeta.subPartNames) && symMeta.subPartNames)
      || [];
    for (const sp of spNames) {
      if (!sp) continue;
      const g = await eda.lib_Symbol.getGeometry(sym.uuid, sym.libraryUuid, sp).catch(() => undefined);
      if (g) subPartGeoms[sp] = g;
    }
  }
  return {
    searchItem: item,
    deviceDetail: full,
    symbolMeta: symMeta,
    symbolGeometryDefault: defaultGeom,
    subPartGeometries: subPartGeoms,
  };
}

const out = { basicParts: {}, headers: {} };

// 1. Probe classic JLCPCB Basic Parts by exact LCSC ID
for (const cid of basicLcscIds) {
  try {
    const res = await eda.lib_Device.getByLcscIds(cid);
    const arr = Array.isArray(res) ? res : (res ? [res] : []);
    const inspected = [];
    for (const it of arr.slice(0, 2)) {
      if (it && it.uuid && it.libraryUuid) {
        inspected.push(await inspectItem(it));
      }
    }
    out.basicParts[cid] = { rawCount: arr.length, inspected };
  } catch (e) {
    out.basicParts[cid] = { error: String(e && e.message ? e.message : e) };
  }
}

// 2. Probe exact single-row 2.54mm straight pin headers by pin count
for (const spec of headerSpecs) {
  const n = spec.pinCount;
  const matches = [];
  const seen = new Set();
  for (const kw of spec.keywords) {
    const hits = await safeSearch(kw, 30);
    for (const h of hits) {
      const sid = String(h.supplierId || '');
      if (!sid || /^C99/i.test(sid)) continue;
      const key = `${h.libraryUuid}:${h.uuid}`;
      if (seen.has(key)) continue;
      seen.add(key);

      const fp = String(h.footprintName || (h.footprint && h.footprint.name) || '');
      const nm = String(h.name || '') + ' ' + String(h.description || '');
      // Must be 2.54mm pitch, through-hole vertical/straight header, NOT dual-row (R2)
      if (!/2\.54/i.test(fp + ' ' + nm)) continue;
      if (/R2|2\*|2x|双排/i.test(fp + ' ' + nm)) continue;
      // Footprint or name should strongly hint exact pin count N
      const fpPinMatch = fp.match(/(\d+)P/i);
      if (fpPinMatch && Number(fpPinMatch[1]) !== n) continue;

      matches.push({ keyword: kw, ...h });
    }
  }

  // Prefer HDR-TH_<N>P-P2.54-V (vertical straight through-hole) first
  matches.sort((a, b) => {
    const score = (x) => {
      const fp = String(x.footprintName || '');
      let s = 0;
      if (new RegExp(`HDR-TH_${n}P-P2\\.54-V`, 'i').test(fp)) s += 100;
      else if (new RegExp(`HDR-TH_${n}P-P2\\.54`, 'i').test(fp)) s += 60;
      else if (/HDR-TH/i.test(fp)) s += 30;
      if (/排针|PinHeader|Header/i.test(String(x.name || '') + String(x.description || ''))) s += 10;
      if (/SMD|母座|Female/i.test(fp + String(x.name || '') + String(x.description || ''))) s -= 50;
      return -s;
    };
    return score(a) - score(b);
  });

  const verified = [];
  for (const cand of matches.slice(0, 10)) {
    const ins = await inspectItem(cand);
    const g = ins.symbolGeometryDefault;
    const pinCount = g && Array.isArray(g.pins) ? g.pins.length : -1;
    if (pinCount === n) {
      verified.push(ins);
      if (verified.length >= 3) break;
    }
  }
  out.headers[spec.key] = {
    candidateCount: matches.length,
    verifiedCount: verified.length,
    verified,
  };
}

return out;
"""

ARGS = {
    "basicLcscIds": [
        "C7950",    # TI LM358DR SOP-8 (classic JLCPCB Basic)
        "C17414",   # UNI-ROYAL 0805W8F1002T5E 10k 1% 0805 (classic JLCPCB Basic)
        "C49678",   # SAMSUNG CL21B104KBCNNNC 100nF 50V X7R 0805 (classic JLCPCB Basic)
        "C1710",    # 10nF 0805
        "C124375",  # 2.54mm 1x2P header candidate
        "C492401",  # 2.54mm 1x2P header candidate
        "C2883698", # 2.54mm 1x4P header candidate
    ],
    "headerSpecs": [
        {
            "key": "header_2p54_1x1p",
            "pinCount": 1,
            "keywords": [
                "HDR-TH_1P-P2.54",
                "1*1P 2.54 排针",
                "1x1P 2.54 排针",
                "单排针 1P 2.54",
                "PinHeader 1x1 2.54",
            ],
        },
        {
            "key": "header_2p54_1x2p",
            "pinCount": 2,
            "keywords": [
                "HDR-TH_2P-P2.54-V",
                "排针 1*2P 2.54",
                "1x2P 2.54mm 排针",
                "2.54 2P 直排针",
            ],
        },
        {
            "key": "header_2p54_1x3p",
            "pinCount": 3,
            "keywords": [
                "HDR-TH_3P-P2.54-V",
                "排针 1*3P 2.54",
                "1x3P 2.54mm 排针",
                "2.54 3P 直排针",
            ],
        },
        {
            "key": "header_2p54_1x4p",
            "pinCount": 4,
            "keywords": [
                "HDR-TH_4P-P2.54-V",
                "排针 1*4P 2.54",
                "1x4P 2.54mm 排针",
                "2.54 4P 直排针",
            ],
        },
    ],
}


def main() -> int:
    exe = resolve_cli_executable()
    out_path = PROJECT_ROOT / "workspace" / "jlc_probe" / "whitelist_probe_round2.json"
    with JlcSession(headless=True, executable=exe) as sess:
        print(f"[CLI] opened headless sessionId={sess.session_id}", flush=True)
        res = sess.invoke(TARGETED_PROBE_JS, args_obj=ARGS, timeout_ms=180000)
    print("[CLI] session closed with --destroy", flush=True)

    payload = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "probe": res,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n=== BASIC PARTS BY LCSC ID ===")
    for cid, entry in res["basicParts"].items():
        if "error" in entry:
            print(f"  {cid}: ERROR {entry['error']}")
            continue
        for it in entry["inspected"]:
            s = it["searchItem"]
            d = it["deviceDetail"] or {}
            cls = (s.get("otherProperty") or {}).get("JLCPCB Part Class")
            print(f"  {cid}: name={s.get('name')} | mfr={s.get('manufacturer')} | fp={s.get('footprintName')} | class={cls} | subParts={d.get('subPartNames')}")
            for spn, spg in (it["subPartGeometries"] or {}).items():
                pins = [(p.get("pinNumber"), p.get("pinName"), p.get("side")) for p in (spg.get("pins") or [])]
                print(f"     {spn}: {pins}")

    print("\n=== HEADERS (EXACT PIN COUNT VERIFIED) ===")
    for k, entry in res["headers"].items():
        print(f"  {k}: candidates={entry['candidateCount']}, verified={entry['verifiedCount']}")
        for idx, it in enumerate(entry["verified"]):
            s = it["searchItem"]
            g = it["symbolGeometryDefault"] or {}
            pins = [(p.get("pinNumber"), p.get("pinName"), p.get("side"), p.get("x"), p.get("y")) for p in (g.get("pins") or [])]
            print(f"    [{idx}] {s.get('supplierId')} | name={s.get('name')} | fp={s.get('footprintName')} | pins={pins}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
