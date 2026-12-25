"""Targets 9–12 — Voice bands.

The configured `scan_ranges` plus the fixed `channels` are divided into 2 MHz
windows. Each window is received as IQ and ALL its channels are watched
simultaneously (sdr/receiver.py); a transmission is recorded from its first
syllable, demodulated on its own channel and reported only when it is speech.

  9. AmateurVoiceTarget — 144–146 and 430–440 MHz (repeaters/simplex), FM.
 10. AirbandTarget      — 118–137 MHz, AM, 8.33 kHz raster (tower/approach/ATIS).
 11. MarineVoiceTarget  — 156–162 MHz, FM.
 12. CBPMRTarget        — 26–28 MHz and 446 MHz, FM.
"""
from __future__ import annotations

import threading
import time

from ..events import Category, PRIO_IMPORTANT, esc
from ..channel_maps import channel_name, describe
from ..i18n import t
from ..sdr.receiver import Channel
from .base import TargetBase, audio_attachment
from .tally import tally


class VoiceTargetBase(TargetBase):
    MODE = "fm"
    MAP_HINT: str | None = None  # channel_maps ipucu

    def tools_available(self):
        if not self.sdr.bin_rtl_sdr:
            return False, "rtl_sdr not found"
        if not self.cfg.which(self.cfg.get("audio.ffmpeg", "ffmpeg")):
            return True, "(ffmpeg missing — WAV will be sent as a document)"
        return True, ""

    def channels(self) -> list[dict]:
        """Return [{freq_mhz, name?}] from config.channels."""
        chans = self.conf.get("channels", [])
        out = []
        for c in chans:
            if isinstance(c, (int, float)):
                out.append({"freq_mhz": float(c)})
            elif isinstance(c, dict) and "freq_mhz" in c:
                out.append(c)
        return out

    # ------------------------------------------------------------ band plan
    def _windows(self) -> list[tuple[float, list[Channel]]]:
        """Split ranges and fixed channels into windows the dongle can watch at once."""
        half = float(self.conf.get("window_mhz", 2.0)) * 1e6 / 2
        chans: dict[int, Channel] = {}
        for r in self.conf.get("scan_ranges") or []:
            try:
                a, b = float(r["start_mhz"]) * 1e6, float(r["end_mhz"]) * 1e6
                step = float(r.get("step_khz", 12.5)) * 1e3
                first = a + float(r.get("offset_khz", 0)) * 1e3
            except (KeyError, TypeError, ValueError):
                continue
            for i in range(int((b - first) / step + 1e-6) + 1):
                chans[round(first + i * step)] = Channel(first + i * step)
        for c in self.channels():
            f = float(c["freq_mhz"]) * 1e6
            chans[round(f)] = Channel(f, c.get("name"))
        todo = sorted((c for c in chans.values() if not self.cfg.is_blacklisted(c.freq_hz / 1e6)),
                      key=lambda c: c.freq_hz)
        out = []
        while todo:
            lo = todo[0].freq_hz
            grp = [c for c in todo if c.freq_hz <= lo + 2 * half]
            todo = todo[len(grp):]
            out.append(((lo + grp[-1].freq_hz) / 2, grp))
        return out

    def _next_window(self, wins):
        """Round robin over the band; every second turn goes to where voice was heard recently."""
        self._turn = getattr(self, "_turn", -1) + 1
        hits = {k: v for k, v in getattr(self, "_hits", {}).items() if time.time() - v[1] < 6 * 3600}
        self._hits = hits
        if hits and self._turn % 2 and len(wins) > 1:
            i = max(hits, key=lambda k: hits[k][0] * 0.5 ** ((time.time() - hits[k][1]) / 3600))
            if i < len(wins):
                return i, wins[i]
        self._rr = (getattr(self, "_rr", -1) + 1) % len(wins)
        return self._rr, wins[self._rr]

    def run_slot(self, stop_event: threading.Event, duration_s: float) -> None:
        if not self.check_tools():
            return
        wins = self._windows()
        if not wins:
            return
        end = time.time() + duration_s
        per = max(float(self.conf.get("min_window_s", 14)), duration_s / len(wins))
        while end - time.time() > 4 and not stop_event.is_set():
            i, (center, chans) = self._next_window(wins)
            segs = self.audio.record_channels(
                center, chans, min(per, end - time.time()), stop_event, mode=self.MODE,
                gain=self.conf.get("gain", "auto"), bw_hz=self.conf.get("bandwidth_hz"),
                open_snr_db=float(self.conf.get("open_snr_db", 10)),
                close_snr_db=float(self.conf.get("close_snr_db", 6)),
                hangover_s=float(self.conf.get("hangover_s", 1.5)),
                min_segment_s=float(self.conf.get("min_segment_s", 0.8)),
                max_segment_s=float(self.conf.get("max_segment_s", 120)),
                min_speech_score=float(self.conf.get("min_speech_score", 0.5)), prefix=self.KEY)
            if self.audio.not_speech:
                tally(self.st, "voice_rejected", self.audio.not_speech, keep="sum")
            for seg in segs:
                n, _ = self._hits.get(i, (0, 0))
                self._hits[i] = (n + 1, time.time())
                f = seg.freq_hz / 1e6
                self._emit_segment(seg, f, seg.channel or channel_name(f, self._hint(f)))

    def _hint(self, freq_mhz: float) -> str | None:
        return self.MAP_HINT

    def _emit_segment(self, seg, freq_mhz, cname):
        band = describe(freq_mhz, self._hint(freq_mhz))
        snr = t("common.snr", v=f"{seg.snr_db:.0f}")
        rec_id = self.st.add_recording(seg.start_utc.timestamp(), self.KEY, freq_mhz, cname,
                                       seg.duration_s, seg.final_path, snr, None)
        is_priority = self._is_priority(freq_mhz, cname)
        body = [f"{t('voice.channel')}: {esc(cname or '—')}",
                f"{t('voice.quality')}: {t('voice.q_' + seg.quality)} ({snr}, {self.MODE.upper()}, "
                f"{seg.offset_hz / 1e3:+.1f} kHz)"]
        if seg.truncated:
            body.append(t("voice.truncated"))
        ev = self.make_event(
            self.display_name(), summary=t("voice.summary", band=band, s=f"{seg.duration_s:.0f}"),
            body="\n".join(body), freq_mhz=freq_mhz, band=band, signal=snr, signal_value=seg.snr_db,
            duration_s=seg.duration_s, attachments=[audio_attachment(seg.final_path, caption=band)],
            priority=PRIO_IMPORTANT if is_priority else self.priority, time_utc=seg.start_utc)
        ev.transcript_status = "pending"
        ev.transcription_language = self.conf.get("transcribe_language")
        ev.extra["recording_id"] = rec_id
        self.emit(ev)

    def _is_priority(self, freq_mhz, cname) -> bool:
        return False


class AmateurVoiceTarget(VoiceTargetBase):
    NAME_KEY = "voice.amateur.name"
    BAND_KEY = "voice.amateur.band"
    CATEGORY = Category.AMATOR
    MODE = "fm"
    MAP_HINT = "amateur"
    DEFAULTS = {
        "enabled": True, "priority": 5, "dwell_s": 90, "period_s": 300,
        "channels": [
            {"freq_mhz": 145.500},
            {"freq_mhz": 433.500},
        ],
        "scan_ranges": [
            {"start_mhz": 144.0, "end_mhz": 146.0, "step_khz": 12.5},
            {"start_mhz": 430.0, "end_mhz": 440.0, "step_khz": 12.5},
        ],
        "hangover_s": 1.5, "gain": "auto",
        "transcribe_language": None,
    }


class AirbandTarget(VoiceTargetBase):
    NAME_KEY = "voice.airband.name"
    BAND_KEY = "voice.airband.band"
    CATEGORY = Category.HAVACILIK
    MODE = "am"
    MAP_HINT = "air"
    DEFAULTS = {
        "enabled": True, "priority": 4, "dwell_s": 90, "period_s": 300,
        "channels": [
            {"freq_mhz": 121.500},
        ],
        "scan_ranges": [{"start_mhz": 118.0, "end_mhz": 137.0, "step_khz": 25 / 3}],
        "hangover_s": 1.2, "gain": "auto",
        "transcribe_language": "en",
    }

    def _is_priority(self, freq_mhz, cname) -> bool:
        return abs(freq_mhz - 121.5) < 0.01


class MarineVoiceTarget(VoiceTargetBase):
    NAME_KEY = "voice.marine.name"
    BAND_KEY = "voice.marine.band"
    CATEGORY = Category.DENIZCILIK
    MODE = "fm"
    MAP_HINT = "marine"
    DEFAULTS = {
        "enabled": True, "priority": 4, "dwell_s": 90, "period_s": 300,
        "channels": [
            {"freq_mhz": 156.800},
            {"freq_mhz": 156.650},
            {"freq_mhz": 156.600},
        ],
        "scan_ranges": [{"start_mhz": 156.0, "end_mhz": 162.05, "step_khz": 25}],
        "bandwidth_hz": 15000,
        "hangover_s": 1.5, "gain": "auto",
        "transcribe_language": None,
    }

    def _is_priority(self, freq_mhz, cname) -> bool:
        return abs(freq_mhz - 156.8) < 0.01


class CBPMRTarget(VoiceTargetBase):
    NAME_KEY = "voice.cbpmr.name"
    BAND_KEY = "voice.cbpmr.band"
    CATEGORY = Category.AMATOR
    MODE = "fm"
    MAP_HINT = None
    DEFAULTS = {
        "enabled": True, "priority": 6, "dwell_s": 60, "period_s": 360,
        "channels": [
            {"freq_mhz": 27.185},
            {"freq_mhz": 27.065},
            {"freq_mhz": 446.00625},
            {"freq_mhz": 446.09375},
        ],
        "scan_ranges": [
            {"start_mhz": 26.96, "end_mhz": 27.41, "step_khz": 10, "offset_khz": 5},
            {"start_mhz": 446.0, "end_mhz": 446.2, "step_khz": 12.5, "offset_khz": 6.25},
        ],
        "hangover_s": 1.5, "gain": "auto",
        "transcribe_language": None,
    }

    def _hint(self, freq_mhz):
        return "cb" if freq_mhz < 30 else "pmr"
