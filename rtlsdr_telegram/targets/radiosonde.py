"""Target 4 — Weather balloons (radiosondes, 400–406 MHz).

Two modes:
  (a) Detection (built in): continuous signals with the bandwidth of a sonde,
      seen in two scans and not permanent, are reported as candidates.
  (b) Telemetry (radiosonde_auto_rx integration): when auto_rx is installed
      separately, its `*_sonde.log` CSV files are watched; launch (first frame),
      altitude, burst (fast descent after the peak) and an estimated landing
      point are reported. auto_rx owns the dongle in this mode (opportunistic).

Full decoding requires radiosonde_auto_rx (built from source); the built-in
mode only gives a "possible balloon" hint. Select with config.auto_rx.*.
"""
from __future__ import annotations

import csv
import glob
import math
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from ..events import Category, PRIO_IMPORTANT, esc
from ..geo import haversine_km, bearing_deg, compass
from ..i18n import t
from ..sdr.receiver import is_clock_spur, u8_to_iq
from .base import TargetBase


def find_carriers(raw: bytes, center_hz: float, fs: int, min_snr_db: float) -> list[tuple[float, float, float]]:
    """Continuous signals 2.5–18 kHz wide (all common sonde types) -> [(Hz, SNR dB, width Hz)].

    Bare carriers, receiver spurs and intermittent telemetry are excluded."""
    N = 4096
    x = u8_to_iq(raw[: len(raw) // (2 * N) * 2 * N]).reshape(-1, N)
    parts = max(6, len(x) // 80)                       # ~0.14 s each
    if len(x) < parts * 4:
        return []
    w = np.hanning(N).astype(np.float32)
    P = np.stack([np.mean(np.abs(np.fft.fftshift(np.fft.fft(c * w, axis=1), axes=1)) ** 2, axis=0)
                  for c in np.array_split(x, parts)])
    res = fs / N
    k = np.ones(5) / 5
    P = np.stack([np.convolve(p, k, mode="same") for p in P])
    psd = P.mean(0)
    g = N // 32
    noise = np.interp(np.arange(N), (np.arange(32) + 0.5) * g, np.median(psd.reshape(32, g), axis=1))
    r = psd / noise
    out, used = [], np.zeros(N, bool)
    used[: N // 20] = used[-N // 20:] = True           # filter edges
    for i in np.argsort(-r):
        if r[i] < 10 ** (min_snr_db / 10):
            break
        if used[i]:
            continue
        thr = max(2.0, r[i] / 10)
        lo = hi = i
        while lo > 0 and r[lo - 1] > thr:
            lo -= 1
        while hi < N - 1 and r[hi + 1] > thr:
            hi += 1
        used[max(0, lo - 8): hi + 9] = True
        width = (hi - lo + 1) * res
        f = center_hz + ((lo + hi) / 2 - N / 2) * res
        steady = np.mean(P[:, lo:hi + 1].mean(1) > 0.5 * psd[lo:hi + 1].mean())
        if 4000 <= width <= 20000 and steady > 0.95 and not is_clock_spur(f):
            out.append((float(f), float(10 * np.log10(r[i])), float(width)))
    return out


class RadiosondeTarget(TargetBase):
    NAME_KEY = "sonde.name"
    BAND_KEY = "sonde.band"
    CATEGORY = Category.METEOROLOJI
    CLASS = "waiting"
    DEFAULTS = {
        "enabled": True, "priority": 4, "dwell_s": 45, "period_s": 600,
        "scan_start_mhz": 400.0, "scan_end_mhz": 406.0,
        "detect_threshold_db": 10.0, "gain": "auto",
        "auto_rx": {"enabled": False, "log_dir": "", "manage": False, "descent_rate_landing": True},
    }

    def tools_available(self):
        if self.conf.get("auto_rx", {}).get("enabled"):
            return True, ""
        ok = self.sdr.bin_rtl_sdr is not None
        return ok, ("" if ok else "rtl_sdr not found")

    def needs_device(self) -> bool:
        # in auto_rx telemetry mode auto_rx owns the dongle; we only read logs
        return not self.conf.get("auto_rx", {}).get("enabled", False)

    def run_slot(self, stop_event: threading.Event, duration_s: float) -> None:
        ar = self.conf.get("auto_rx", {})
        if ar.get("enabled") and ar.get("log_dir"):
            self._ingest_auto_rx(stop_event, duration_s)
        else:
            self._detect_scan(stop_event, duration_s)

    # ------------------------------------------------------- (a) detection mode
    def _detect_scan(self, stop_event, secs):
        a, b = float(self.conf.get("scan_start_mhz", 400.0)) * 1e6, float(self.conf.get("scan_end_mhz", 406.0)) * 1e6
        fs, n = 2_400_000, max(1, math.ceil((b - a) / 2.1e6))
        step = (b - a) / n
        gain = self.sdr.tool_gain(self.conf.get("gain", "auto"), (a + b) / 2, stop_event)
        for i in range(n):
            if stop_event.is_set():
                return
            center = a + (i + 0.5) * step
            self.sdr.wait_ready()
            try:
                raw = subprocess.run(self.sdr.iq_cmd(int(center), fs, gain=gain, num_samples=fs * 3),
                                     capture_output=True, timeout=12).stdout[fs:]
            except (subprocess.SubprocessError, OSError) as e:
                self.sdr.mark_released()
                self.sdr.note_capture(bool(getattr(e, "stdout", None)))
                self.log_error(f"radiosonde capture failed: {e}")
                return
            self.sdr.mark_released()
            self.sdr.note_capture(len(raw) > 0)
            for f_hz, snr, width in find_carriers(raw, center, fs, float(self.conf.get("detect_threshold_db", 10.0))):
                if a <= f_hz <= b:
                    self._candidate(f_hz, snr, width)

    def _candidate(self, f_hz, snr, width):
        """A balloon moves, so its level changes, and it is gone after ~3 h. A fixed
        transmitter keeps the same level for hours: that one is never reported."""
        f_mhz = f_hz / 1e6
        key = f"{round(f_mhz / 0.02) * 0.02:.2f}"
        prev = self.st.registry_get("sonde_sig", key)
        now = time.time()
        d = dict(prev["data"]) if prev and prev.get("data") else {}
        if not prev or now - float(prev["last_seen"]) > 3 * 3600:
            d = {"since": now}
        d["snr"] = (d.get("snr") or [])[-19:] + [round(snr, 1)]
        self.registry_touch("sonde_sig", key, d)
        self.st.registry_set_data("sonde_sig", key, d)
        age = now - float(d.get("since", now))
        self.log.info("400-406 MHz: %.3f MHz, SNR %.0f dB, width %.1f kHz, seen for %.0f min", f_mhz, snr, width / 1e3, age / 60)
        moving = len(d["snr"]) >= 3 and max(d["snr"]) - min(d["snr"]) >= 4.0
        if not 60 < age < 5 * 3600 or d.get("reported") or not moving:
            return
        d["reported"] = now
        self.st.registry_set_data("sonde_sig", key, d)
        self.emit(self.make_event(
            t("evt.sonde_carrier"), summary=t("sonde.carrier_summary", f=f"{f_mhz:.3f}", db=f"{snr:.0f}"),
            body=t("sonde.carrier_body"), freq_mhz=round(f_mhz, 3), signal=t("common.snr", v=f"{snr:.0f}"),
            signal_value=snr, dedup_key=f"sonde-sig-{key}"))

    # --------------------------------------------- (b) auto_rx telemetry mode
    def _ingest_auto_rx(self, stop_event, secs):
        log_dir = self.cfg.resolve(self.conf["auto_rx"]["log_dir"])
        deadline = time.time() + secs
        while time.time() < deadline and not stop_event.is_set():
            for path in sorted(glob.glob(str(log_dir / "*_sonde.log"))):
                self._process_sonde_log(Path(path))
            stop_event.wait(5)

    def _process_sonde_log(self, path: Path):
        try:
            rows = list(csv.DictReader(path.read_text().splitlines()))
        except (OSError, csv.Error):
            return
        if not rows:
            return
        last = rows[-1]
        serial = last.get("serial") or path.stem
        try:
            lat = float(last.get("lat", "nan")); lon = float(last.get("lon", "nan"))
            alt = float(last.get("alt", "nan")); vv = float(last.get("vel_v", "0") or 0)
        except ValueError:
            return
        if math.isnan(lat) or math.isnan(lon):
            return
        state = self.st.registry_get("sonde", serial)
        peak_alt = (state or {}).get("data", {}).get("peak_alt", 0) if state else 0
        peak_alt = max(peak_alt, alt if not math.isnan(alt) else 0)
        phase = "ascent" if vv > 1 else ("descent" if vv < -2 else "stable")
        burst = (alt < peak_alt - 500) and peak_alt > 12000
        self.registry_touch("sonde", serial, {"peak_alt": peak_alt, "last_alt": alt, "phase": phase})

        slat = self.cfg.get("station.lat"); slon = self.cfg.get("station.lon")
        dist = haversine_km(slat, slon, lat, lon) if slat is not None else None
        loc = f"{lat:.4f}, {lon:.4f}"
        if dist is not None:
            loc += f" ({dist:.1f} km {compass(bearing_deg(slat, slon, lat, lon))})"

        # event type by phase (one notification per phase change)
        last_phase = (state or {}).get("data", {}).get("reported_phase") if state else None
        etype = None
        if last_phase is None:
            etype = t("evt.sonde_launch")
        elif burst and last_phase != "burst":
            etype = t("evt.sonde_burst")
            phase = "burst"
        elif phase == "descent" and last_phase not in ("descent", "burst"):
            etype = t("evt.sonde_descent")
        if etype is None:
            return
        data = (self.st.registry_get("sonde", serial) or {}).get("data", {})
        data["reported_phase"] = phase
        self.st.registry_set_data("sonde", serial, data)

        phase_label = t(f"sonde.phase.{phase}")
        body = [f"{t('sonde.serial')}: {esc(serial)}", f"{t('sonde.altitude')}: {alt:.0f} m ({t('sonde.peak')} {peak_alt:.0f} m)",
                f"{t('sonde.vspeed')}: {vv:+.1f} m/s", f"{t('sonde.phase')}: {phase_label}"]
        pred = ""
        if burst or phase in ("descent", "burst"):
            pred = self._predict_landing(lat, lon, alt, last)
            if pred:
                body.append(f"{t('sonde.landing')}: {pred}")
        ev = self.make_event(
            etype, summary=f"{serial} — {phase_label}, {alt:.0f} m" + (f", {dist:.0f} km" if dist else ""),
            body="\n".join(body), freq_mhz=float(last.get("freq_mhz", 0) or 0) or None,
            lat=lat, lon=lon, location_text=loc, priority=PRIO_IMPORTANT,
            dedup_key=f"sonde-{serial}-{phase}")
        self.emit(ev)

    @staticmethod
    def _predict_landing(lat, lon, alt, row) -> str:
        """Simple drift estimate from current horizontal speed and descent rate."""
        try:
            vv = float(row.get("vel_v", "0") or 0)
            vh = float(row.get("vel_h", "0") or 0)
            heading = float(row.get("heading", "0") or 0)
        except ValueError:
            return ""
        if vv >= -1 or alt <= 0:
            return ""
        secs = alt / abs(vv)  # rough time to landing (s)
        drift = vh * secs      # horizontal drift (m)
        # simple flat-earth projection
        d_deg = drift / 111000.0
        rad = math.radians(heading)
        nlat = lat + d_deg * math.cos(rad)
        nlon = lon + d_deg * math.sin(rad) / max(0.1, math.cos(math.radians(lat)))
        return t("sonde.landing_fmt", lat=f"{nlat:.4f}", lon=f"{nlon:.4f}", min=f"{secs / 60:.0f}")
