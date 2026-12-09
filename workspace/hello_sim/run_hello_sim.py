"""Week-1 hello_sim: verify Python -> ngspice -b -> .ac sweep -> -3dB cutoff closed loop."""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.interpolate import interp1d

R_OHM = 1_000.0
C_FARAD = 100e-9
THEORETICAL_FC_HZ = 1.0 / (2.0 * math.pi * R_OHM * C_FARAD)
MAX_REL_ERR_PCT = 0.5

ERROR_PATTERNS = (
    re.compile(r"\berror\s*:", re.IGNORECASE),
    re.compile(r"\bfatal\b", re.IGNORECASE),
    re.compile(r"singular matrix", re.IGNORECASE),
    re.compile(r"timestep too small", re.IGNORECASE),
    re.compile(r"meas.*failed", re.IGNORECASE),
)


def resolve_ngspice() -> str:
    exe = shutil.which("ngspice")
    if exe:
        return exe
    fallback = Path.home() / "tools" / "Spice64" / "bin" / "ngspice.exe"
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError("`ngspice` not found on PATH. Ensure Spice64/bin is added to PATH.")


def parse_meas_f3db(output_text: str) -> float | None:
    match = re.search(r"f_3db\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", output_text)
    return float(match.group(1)) if match else None


def parse_ac_dat(dat_path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if not dat_path.exists() or dat_path.stat().st_size == 0:
        raise RuntimeError(f"Expected AC sweep data file missing or empty: {dat_path}")
    data = np.loadtxt(dat_path, skiprows=1)
    if data.ndim != 2 or data.shape[1] < 3:
        raise RuntimeError(f"Unexpected wrdata shape {data.shape} in {dat_path}")
    freq_hz = data[:, 0]
    mag_v = data[:, 1]
    phase_rad = data[:, 2]
    mag_db = 20.0 * np.log10(np.maximum(mag_v, 1e-30))
    phase_deg = np.degrees(phase_rad)
    return freq_hz, mag_db, phase_deg


def find_cutoff_hz(freq_hz: np.ndarray, mag_db: np.ndarray) -> float:
    passband_db = float(mag_db[0])
    target_db = passband_db - 3.0
    below = np.where(mag_db <= target_db)[0]
    if len(below) == 0 or below[0] == 0:
        raise RuntimeError("Could not locate -3dB crossing in AC sweep data.")
    idx = int(below[0])
    # Interpolate in log10(freq) vs dB for high precision
    log_f = np.log10(freq_hz[idx - 1 : idx + 1])
    db_seg = mag_db[idx - 1 : idx + 1]
    interp = interp1d(db_seg, log_f, kind="linear")
    return float(10.0 ** float(interp(target_db)))


def save_bode_plot(freq_hz: np.ndarray, mag_db: np.ndarray, phase_deg: np.ndarray, fc_hz: float, out_png: Path) -> None:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True, figsize=(7, 5))
    ax1.semilogx(freq_hz, mag_db, label="|H(f)| (dB)")
    ax1.axhline(-3.0, color="gray", linestyle="--", linewidth=0.9)
    ax1.axvline(fc_hz, color="crimson", linestyle="--", linewidth=0.9, label=f"f_-3dB = {fc_hz:.2f} Hz")
    ax1.set_ylabel("Magnitude (dB)")
    ax1.set_title("First-Order RC LPF (R=1k, C=100nF) AC Sweep")
    ax1.grid(True, which="both", alpha=0.35)
    ax1.legend()

    ax2.semilogx(freq_hz, phase_deg, color="darkorange")
    ax2.axvline(fc_hz, color="crimson", linestyle="--", linewidth=0.9)
    ax2.set_xlabel("Frequency (Hz)")
    ax2.set_ylabel("Phase (deg)")
    ax2.grid(True, which="both", alpha=0.35)

    fig.tight_layout()
    fig.savefig(out_png, dpi=150)
    plt.close(fig)


def main() -> int:
    sim_dir = Path(__file__).resolve().parent
    project_root = sim_dir.parent.parent
    cir_path = sim_dir / "rc_lpf.cir"
    dat_path = sim_dir / "rc_lpf_ac.dat"
    out_png = project_root / "outputs" / "hello_sim_rc_lpf_bode.png"

    if dat_path.exists():
        dat_path.unlink()

    ngspice_exe = resolve_ngspice()
    proc = subprocess.run(
        [ngspice_exe, "-b", cir_path.name],
        cwd=sim_dir,
        capture_output=True,
        text=True,
        timeout=30,
    )

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        print(combined, file=sys.stderr)
        raise RuntimeError(f"ngspice exited with non-zero code {proc.returncode}")

    for pat in ERROR_PATTERNS:
        m = pat.search(combined)
        if m:
            print(combined, file=sys.stderr)
            raise RuntimeError(f"ngspice reported error pattern `{m.group(0)}`")

    meas_fc = parse_meas_f3db(combined)
    freq_hz, mag_db, phase_deg = parse_ac_dat(dat_path)
    interp_fc = find_cutoff_hz(freq_hz, mag_db)

    if not math.isfinite(interp_fc):
        raise RuntimeError(f"Non-finite interpolated cutoff frequency: {interp_fc}")

    rel_err_interp = abs(interp_fc - THEORETICAL_FC_HZ) / THEORETICAL_FC_HZ * 100.0
    if rel_err_interp > MAX_REL_ERR_PCT:
        raise RuntimeError(
            f"Interpolated fc={interp_fc:.2f} Hz deviates {rel_err_interp:.3f}% from theory {THEORETICAL_FC_HZ:.2f} Hz"
        )

    save_bode_plot(freq_hz, mag_db, phase_deg, interp_fc, out_png)

    print("=== RC LPF ngspice -b AC Sweep Summary ===")
    print(f"ngspice executable : {ngspice_exe}")
    print(f"Netlist            : {cir_path}")
    print(f"Sweep points       : {len(freq_hz)} ({freq_hz[0]:.1f} Hz -> {freq_hz[-1]:.1f} Hz)")
    print(f"Passband gain      : {mag_db[0]:.4f} dB")
    print(f"Theoretical f_-3dB : {THEORETICAL_FC_HZ:.4f} Hz")
    print(f"ngspice .meas f_3db: {f'{meas_fc:.4f} Hz' if meas_fc is not None else 'N/A'}")
    print(f"SciPy interp f_-3dB: {interp_fc:.4f} Hz (rel err: {rel_err_interp:.4f}%)")
    print(f"Bode plot saved    : {out_png}")
    print("STATUS: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
