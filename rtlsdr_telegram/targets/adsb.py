"""Target 1 — Aircraft tracking (ADS-B, 1090 MHz).

Tool: readsb (dump1090-compatible). readsb runs in JSON-writer mode and we poll
aircraft.json periodically. Callsign, position, altitude, speed, low-altitude
and emergency squawk (7500/7600/7700) detection.

Flood control: near an airport dozens of aircraft are visible. The default
mode "summary" sends ONE summary per slot (with a nearest/lowest list); only
emergency squawks, low-altitude and aircraft within `report_nearby_km` get an
individual message. Mode "each" reports every new aircraft separately.

Distances are those of the closest approach: a nearby aircraft is reported once,
when it flies away again or the slot ends. Emergency squawks never wait.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..events import Category, PRIO_EMERGENCY, PRIO_IMPORTANT, esc
from ..geo import haversine_km, bearing_deg, compass
from ..i18n import t
from .base import TargetBase, SlotCollector
from .tally import tally

SQUAWK_EMERGENCY = {"7500": "sq.7500", "7600": "sq.7600", "7700": "sq.7700"}


class ADSBTarget(TargetBase):
    NAME_KEY = "adsb.name"
    BAND_KEY = "adsb.band"
    CATEGORY = Category.HAVACILIK
    CLASS = "waiting"
    DEFAULTS = {
        "enabled": True, "priority": 3, "dwell_s": 90, "period_s": 300,
        "freq_mhz": 1090.0, "gain": "auto",
        "low_alt_ft": 3000, "min_messages": 3, "tool": "readsb",
        "report_mode": "summary",        # summary | each
        "report_nearby_km": 8.0,         # new/low aircraft within this distance get their own message
        "summary_list_max": 12,
        "emergency_realert_min": 60,
    }

    def tools_available(self):
        b = self._binary()
        return (b is not None), ("" if b else "readsb/dump1090 not found")

    def _binary(self):
        return self.cfg.which(self.conf.get("tool", "readsb"), "readsb", "dump1090", "dump1090-fa")

    def run_slot(self, stop_event: threading.Event, duration_s: float) -> None:
        if not self.check_tools():
            return
        binary = self._binary()
        jdir = Path(tempfile.mkdtemp(prefix="adsb_", dir=str(self.cfg.data_dir / "tmp")))
        gain = self.conf.get("gain", "auto")
        name = Path(binary).name
        if "readsb" in name:
            # readsb has no --ppm option and exits when it is given one. It does not need it:
            # 65 ppm is 71 kHz at 1090 MHz, nothing next to the 2.4 MHz it receives.
            cmd = [binary, "--device-type", "rtlsdr", "--device", str(self.sdr.device_index),
                   "--write-json", str(jdir), "--write-json-every", "1", "--quiet"]
            if not self.sdr.is_auto_gain(gain):
                cmd += ["--gain", str(gain)]
        else:  # dump1090 variants
            cmd = [binary, "--write-json", str(jdir), "--write-json-every", "1", "--quiet"]
            if not self.sdr.is_auto_gain(gain):
                cmd += ["--gain", str(gain)]

        from ..proc import ManagedProcess, looks_like_device_error
        proc = ManagedProcess(cmd, name="adsb", log_path=self.cfg.log_dir / "adsb.log")
        self.sdr.wait_ready()
        try:
            proc.start()
        except Exception as e:
            self.log_error(f"readsb failed to start: {e}")
            shutil.rmtree(jdir, ignore_errors=True)
            return
        jfile = jdir / "aircraft.json"
        deadline = time.time() + duration_s
        slot: dict[str, dict] = {}   # hex -> latest info seen in this slot
        collector = SlotCollector(self, t("evt.adsb_summary"), individual_max=0,
                                  list_max=int(self.conf.get("summary_list_max", 12)))
        started = time.time()
        died = ""
        try:
            while time.time() < deadline and not stop_event.is_set():
                if not proc.running:
                    time.sleep(0.3)         # the last stderr lines may still be on their way
                    died = f"{name} exited early (rc={proc.returncode}): " + " | ".join(list(proc.stderr_tail)[-3:])[:300]
                    if time.time() - started < 5 and looks_like_device_error(proc.stderr_tail):
                        self.log.debug("adsb: dongle busy, retrying after a short wait")
                        proc.stop(); time.sleep(1.5)
                        proc = ManagedProcess(cmd, name="adsb", log_path=self.cfg.log_dir / "adsb.log")
                        proc.start(); started = time.time()
                        continue
                    break
                died = ""
                self._poll(jfile, slot)
                stop_event.wait(1.0)
        finally:
            proc.stop()
            try:
                self.sdr.mark_released()
            except Exception:
                pass
            shutil.rmtree(jdir, ignore_errors=True)     # readsb leaves a subfolder in it
        if died and not stop_event.is_set():
            self.log_error(died)
        self._finish_slot(slot, collector, time.time() - started)

    # ------------------------------------------------------------- yoklama
    def _poll(self, jfile: Path, slot: dict) -> None:
        try:
            data = json.loads(jfile.read_text())
        except (OSError, ValueError):
            return
        slat = self.cfg.get("station.lat"); slon = self.cfg.get("station.lon")
        for ac in data.get("aircraft", []):
            hexid = (ac.get("hex") or "").strip().lower()
            if not hexid or ac.get("seen", 99) > 15:
                continue
            if ac.get("messages", 0) < int(self.conf.get("min_messages", 3)):
                continue
            rec = slot.get(hexid)
            first_in_slot = rec is None
            if first_in_slot:
                rec = {"first": time.time(), "nearby": False, "nearby_sent": False, "new": False}
                slot[hexid] = rec
            flight = (ac.get("flight") or "").strip() or rec.get("flight") or ""
            squawk = str(ac.get("squawk") or "").strip()
            lat, lon = ac.get("lat"), ac.get("lon")
            alt = ac.get("alt_baro") if ac.get("alt_baro") not in (None, "ground") else ac.get("alt_geom")
            rec.update({"flight": flight, "squawk": squawk, "lat": lat, "lon": lon, "alt": alt,
                        "gs": ac.get("gs"), "track": ac.get("track"), "rssi": ac.get("rssi"),
                        "ground": ac.get("alt_baro") == "ground"})
            if lat is not None and lon is not None and slat is not None:
                rec["dist"] = haversine_km(slat, slon, lat, lon)
                rec["brg"] = bearing_deg(slat, slon, lat, lon)
                best = rec.get("closest")
                if not rec["ground"] and (best is None or rec["dist"] < best["dist"]):
                    rec["closest"] = {k: rec[k] for k in ("dist", "brg", "lat", "lon", "alt", "gs", "track", "rssi")}
                    rec["closest"]["ts"] = time.time() - float(ac.get("seen_pos") or 0)
            # emergency squawk: always and immediately, before a database write can fail
            if squawk in SQUAWK_EMERGENCY:
                self._maybe_emergency(hexid, rec, squawk)
            if first_in_slot:
                is_new, _, _ = self.registry_touch("aircraft", hexid, {"flight": flight or None})
                rec["new"] = is_new
            # nearby/low aircraft: one individual message per slot, when it is moving away again
            if rec["nearby"]:
                if rec["dist"] > self._at_closest(rec)["dist"] + 0.5:
                    self._emit_nearby(hexid, rec)
            elif self._is_notable(rec):
                rec["nearby"] = True
            elif self.conf.get("report_mode", "summary") == "each" and first_in_slot and rec["new"]:
                self._emit_aircraft(hexid, rec, notable=False)

    def _is_notable(self, rec: dict) -> bool:
        if rec.get("ground"):
            return False
        low = isinstance(rec.get("alt"), (int, float)) and rec["alt"] <= float(self.conf.get("low_alt_ft", 3000))
        near = rec.get("dist") is not None and rec["dist"] <= float(self.conf.get("report_nearby_km", 8.0))
        return bool(low and near) or (near and rec.get("new"))

    @staticmethod
    def _at_closest(rec: dict) -> dict:
        """The record with position, altitude and speed as they were at the closest approach."""
        return {**rec, **rec.get("closest", {})}

    def _emit_nearby(self, hexid, rec):
        if rec["nearby"] and not rec["nearby_sent"]:
            rec["nearby_sent"] = True
            self._emit_aircraft(hexid, self._at_closest(rec), notable=True)

    # ------------------------------------------------------------- olaylar
    def _loc(self, rec):
        if rec.get("lat") is None or rec.get("dist") is None:
            return None
        return f"{rec['lat']:.4f}, {rec['lon']:.4f} ({rec['dist']:.1f} km {compass(rec['brg'])})"

    def _maybe_emergency(self, hexid, rec, squawk):
        key = f"{hexid}-{squawk}"
        prev = self.st.registry_get("adsb_emerg", key)
        cooldown = float(self.conf.get("emergency_realert_min", 60)) * 60
        if prev and time.time() - prev["last_seen"] < cooldown:
            self.registry_touch("adsb_emerg", key)
            return
        label = t(SQUAWK_EMERGENCY[squawk])
        body = [f"<b>Squawk {squawk}</b> — {label}", f"ICAO: <code>{esc(hexid.upper())}</code>",
                f"{t('adsb.callsign')}: {esc(rec.get('flight') or '—')}"]
        if rec.get("alt") is not None:
            body.append(f"{t('adsb.altitude')}: {rec['alt']} ft")
        if rec.get("gs") is not None:
            body.append(f"{t('adsb.gs')}: {rec['gs']:.0f} kt")
        ev = self.make_event(
            t("evt.adsb_emerg", sq=squawk), summary=f"{label}: {rec.get('flight') or hexid.upper()}",
            body="\n".join(body), freq_mhz=1090.0, lat=rec.get("lat"), lon=rec.get("lon"),
            location_text=self._loc(rec), signal=self._sig(rec), signal_value=rec.get("rssi"),
            priority=PRIO_EMERGENCY, dedup_key=f"adsb-emerg-{key}")
        ev.category = Category.ACIL
        self.emit(ev)
        self.registry_touch("adsb_emerg", key, {"flight": rec.get("flight")})   # after the alarm: it may fail

    @staticmethod
    def _sig(rec):
        r = rec.get("rssi")
        return f"{r:.1f} dBFS" if isinstance(r, (int, float)) else None

    def _emit_aircraft(self, hexid, rec, notable: bool):
        low = isinstance(rec.get("alt"), (int, float)) and rec["alt"] <= float(self.conf.get("low_alt_ft", 3000))
        body = [f"{t('adsb.icao')}: <code>{esc(hexid.upper())}</code>",
                f"{t('adsb.callsign')}: {esc(rec.get('flight') or '—')}"]
        if rec.get("alt") is not None:
            body.append(f"{t('adsb.altitude')}: {rec['alt']} ft" + (f"  ⚠️ {t('adsb.low_alt')}" if low else ""))
        if rec.get("gs") is not None:
            body.append(f"{t('adsb.gs')}: {rec['gs']:.0f} kt")
        if rec.get("track") is not None:
            body.append(f"{t('adsb.track')}: {rec['track']:.0f}° ({compass(rec['track'])})")
        if rec.get("squawk"):
            body.append(f"{t('adsb.squawk')}: {esc(rec['squawk'])}")
        what = t("adsb.nearby") if notable else t("adsb.new")
        summary = f"{what} {rec.get('flight') or hexid.upper()}"
        if rec.get("dist") is not None:
            summary += f" — {rec['dist']:.1f} km"
        ev = self.make_event(
            self.display_name(), summary=summary, body="\n".join(body), freq_mhz=1090.0,
            lat=rec.get("lat"), lon=rec.get("lon"), location_text=self._loc(rec),
            signal=self._sig(rec), signal_value=rec.get("rssi"),
            priority=(PRIO_IMPORTANT if (notable and low) else self.priority),
            dedup_key=f"adsb-{hexid}",
            time_utc=datetime.fromtimestamp(rec["ts"], tz=timezone.utc) if rec.get("ts") else None)
        self.emit(ev)

    def _tally_closest(self, slot: dict):
        """Closest approach of the hour, for the daily summary (independent of report_mode)."""
        flying = [(h, self._at_closest(r)) for h, r in slot.items() if r.get("closest")]
        if not flying:
            return
        hexid, r = min(flying, key=lambda x: x[1]["dist"])
        try:
            tz = ZoneInfo(self.cfg.get("timezone", "Europe/Istanbul"))
        except Exception:
            tz = None       # the system's own time zone
        alt = f"{r['alt']} ft" if r.get("alt") is not None else "—"
        tally(self.st, "adsb_closest_km", round(r["dist"], 2),
              f"{r.get('flight') or hexid.upper()} · {alt} · {datetime.fromtimestamp(r['ts'], tz=tz):%H:%M}", keep="min")

    def _finish_slot(self, slot: dict, collector: SlotCollector, elapsed: float):
        for h, r in slot.items():
            self._emit_nearby(h, r)
        self._tally_closest(slot)
        if not slot or self.conf.get("report_mode", "summary") != "summary":
            return
        new_n = sum(1 for r in slot.values() if r.get("new"))
        with_pos = [(h, self._at_closest(r)) for h, r in slot.items() if r.get("dist") is not None]
        with_pos.sort(key=lambda x: x[1]["dist"])
        rssi_vals = [r["rssi"] for r in slot.values() if isinstance(r.get("rssi"), (int, float))]
        best = max(rssi_vals) if rssi_vals else None
        lines = []
        for h, r in with_pos[: int(self.conf.get("summary_list_max", 12))]:
            alt = f"{r['alt']} ft" if r.get("alt") is not None else "—"
            who = esc(f"{r.get('flight') or h.upper():<8}")
            lines.append(f"• {who} {alt:>9}  {r['dist']:5.1f} km {compass(r['brg'])}"
                         + ("  🆕" if r.get("new") else ""))
        more = len(slot) - len(lines)
        body = [t("adsb.total", n=len(slot), new=new_n, pos=len(with_pos)),
                f"{t('common.listen_time')}: {elapsed:.0f} {t('unit.s')}", ""] + lines
        if more > 0:
            body.append(t("adsb.more", n=more))
        near_txt = t("adsb.nearest", d=f"{with_pos[0][1]['dist']:.1f}") if with_pos else ""
        ev = self.make_event(
            t("evt.adsb_summary"), summary=t("adsb.summary_line", n=len(slot), new=new_n) + near_txt,
            body="\n".join(body), freq_mhz=1090.0, duration_s=elapsed,
            signal=(f"{best:.1f} dBFS" if best is not None else None), signal_value=best,
            extra={"aircraft": len(slot), "new": new_n})
        self.emit(ev)
