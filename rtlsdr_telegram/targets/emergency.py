"""Target 7 — Distress beacons: 406 MHz (EPIRB/ELT/PLB) and 121.5 MHz.

An alarm jumps the queue with an audible notification, so it must be PROVEN, not
guessed from signal strength:
  - 406 MHz: the burst is demodulated and its BCH error check has to pass; the
    message carries the beacon ID and country code (sdr/beacon406.py).
  - 121.5 MHz: a sustained carrier AND the standard downward-swept ELT siren.

Beacons transmit every ~50 s and share the dongle with the other targets, so a
short transmission can be missed: this is not a safety-of-life receiver.
"""
from __future__ import annotations

import threading
import time

from ..events import Category, PRIO_EMERGENCY, PRIO_NORMAL
from ..i18n import t
from ..sdr.beacon406 import decode_burst
from ..sdr.receiver import Channel, ChannelBank, run_bank
from .base import TargetBase, audio_attachment


class EmergencyTarget(TargetBase):
    NAME_KEY = "emerg.name"
    BAND_KEY = "emerg.band"
    CATEGORY = Category.ACIL
    CLASS = "opportunistic"
    DEFAULTS = {
        "enabled": True, "priority": 0, "dwell_s": 35, "period_s": 240,
        "dwell_406_s": 25, "dwell_121_s": 10,
        "gain": "auto", "open_snr_db": 9.0,
        "watch_406": True, "band_406": [405.97, 406.13],     # 406.0-406.1 plus receiver and beacon error
        "watch_121_5": True, "freq_121_5_mhz": 121.5,
        "sustain_s": 3.0, "record_121_5": True, "suppress_repeat_s": 300,
    }

    def tools_available(self):
        ok = self.sdr.bin_rtl_sdr is not None
        return ok, ("" if ok else "rtl_sdr not found")

    def run_slot(self, stop_event: threading.Event, duration_s: float) -> None:
        tasks = []
        if self.conf.get("watch_406", True):
            tasks.append("406")
        if self.conf.get("watch_121_5", True):
            tasks.append("121")
        if not tasks:
            return
        # 406 MHz beacons transmit 0.5 s every ~50 s; a continuous (not one-shot) sweep
        # raises the catch probability. Duration: dwell_406_s + dwell_121_s.
        d406 = float(self.conf.get("dwell_406_s", 25))
        d121 = float(self.conf.get("dwell_121_s", 10))
        total = d406 + d121 if ("406" in tasks and "121" in tasks) else duration_s
        scale = min(1.0, duration_s / total) if total > 0 else 1.0
        for task in tasks:
            if stop_event.is_set():
                break
            if task == "406":
                self._scan_406(stop_event, d406 * scale if "121" in tasks else duration_s)
            else:
                self._watch_121_5(stop_event, d121 * scale if "406" in tasks else duration_s)

    # ------------------------------------------------------------- 406 MHz
    def _scan_406(self, stop_event, secs):
        """Catch 0.44/0.52 s bursts anywhere in the band and decode them."""
        lo, hi = self.conf.get("band_406", [405.97, 406.13])
        chans = [Channel(f * 1000.0) for f in range(round(lo * 1000) + 5, round(hi * 1000) - 4, 2)]
        center = (lo + hi) / 2 * 1e6 + 150_000
        gain = self.audio.gain_for(center, self.conf.get("gain", "auto"), stop_event)
        bank = ChannelBank(center, 960_000, chans, bw_hz=3000, open_db=float(self.conf.get("open_snr_db", 9)),
                           close_db=5, hangover_s=0.08, preroll_s=0.1, max_segment_s=1.5, neighbour_hz=6000)
        bursts = []
        try:
            run_bank(self.sdr, bank, secs, stop_event, gain=gain, on_segment=bursts.append,
                     logger=self.log, overtime_s=1)
        except Exception as e:
            self.log_error(f"406 MHz capture failed: {e}")
            return
        for b in bursts:
            if b.truncated or not 0.3 <= b.open_s <= 0.75:
                continue            # not a beacon burst
            r = decode_burst(b.iq, b.rate)
            f = b.channel.freq_hz / 1e6
            if r is None:
                self.log.info("406 MHz: %.2f s burst at %.3f MHz, SNR %.0f dB, not a valid beacon message",
                              b.open_s, f, b.snr_db)
                continue
            self._beacon(r, f, b.snr_db)

    def _beacon(self, r, freq_mhz, snr_db):
        lines = [t("emerg.bch_ok"), f"{t('emerg.beacon_id')}: <code>{r.hex_id}</code>",
                 f"{t('emerg.country')}: {r.country}"]
        snr = t("common.snr", v=f"{snr_db:.0f}")
        if r.self_test:
            self.emit(self.make_event(t("evt.emerg_406_test"), summary=f"{r.hex_id} — {freq_mhz:.3f} MHz",
                                      body="\n".join([t("emerg.test_note")] + lines), freq_mhz=freq_mhz,
                                      signal=snr, signal_value=snr_db, priority=PRIO_NORMAL,
                                      dedup_key=f"emerg-test-{r.hex_id}"))
            return
        self._alarm("406", freq_mhz, snr, snr_db, key=f"406-{r.hex_id}", extra="\n".join(lines))

    # ----------------------------------------------------------- 121.5 MHz
    def _watch_121_5(self, stop_event, secs):
        freq = int(float(self.conf.get("freq_121_5_mhz", 121.5)) * 1e6)
        # 16 kHz: an old transmitter may be 50 ppm (6 kHz) off and must still be heard
        segs = self.audio.record_window(
            freq, secs, stop_event, mode="am", gain=self.conf.get("gain", "auto"), bw_hz=16000,
            open_snr_db=float(self.conf.get("open_snr_db", 9)), hangover_s=1.0,
            min_segment_s=float(self.conf.get("sustain_s", 3.0)), max_segment_s=30,
            prefix="emerg121", accept="elt", overtime_s=10)
        if not segs:
            return
        s = max(segs, key=lambda x: x.duration_s)
        atts = [audio_attachment(s.final_path, caption=t("emerg.caption_121"))] if self.conf.get("record_121_5", True) else []
        self._alarm("121", round(freq / 1e6, 4), t("common.snr", v=f"{s.snr_db:.0f}"), s.snr_db,
                    attachments=atts, duration=s.duration_s)

    # ------------------------------------------------------------- alarm
    def _alarm(self, kind: str, freq_mhz: float, signal_txt: str, sig_val, attachments=None, duration=None,
               key: str | None = None, extra: str = ""):
        key = key or kind
        supp = float(self.conf.get("suppress_repeat_s", 300))
        state = self.st.registry_get("emerg_beacon", key)
        now = time.time()
        if state and now - state["last_seen"] < supp:
            self.registry_touch("emerg_beacon", key)
            return
        self.registry_touch("emerg_beacon", key, {"freq": freq_mhz})
        if kind == "406":
            etype, label, desc = t("evt.emerg_406"), t("emerg.label_406"), t("emerg.desc_406")
        else:
            etype, label, desc = t("evt.emerg_121"), t("emerg.label_121"), t("emerg.desc_121")
        ev = self.make_event(
            etype, summary=f"⚠️ {label} — {freq_mhz:.3f} MHz",
            body=f"<b>{label}</b>\n{desc}" + (f"\n{extra}" if extra else ""), freq_mhz=freq_mhz,
            signal=signal_txt, signal_value=sig_val, priority=PRIO_EMERGENCY,
            attachments=attachments or [], duration_s=duration,
            dedup_key=f"emerg-{key}-{int(now // supp)}")
        self.emit(ev)
