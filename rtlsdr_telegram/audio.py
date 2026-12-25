"""Recording of radio transmissions (spec sections 2 and 3).

The receiver (sdr/receiver.py) opens a channel on RF signal-to-noise ratio; this
module demodulates each transmission, decides whether it is worth reporting
(speech / siren / any modulation), cleans up the audio and encodes it to
ogg/opus (or mp3/wav). The Dispatcher sends the file and the Transcriber turns it
into text.
"""
from __future__ import annotations

import subprocess
import threading
import time
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .sdr import voicedsp as dsp
from .sdr.receiver import Channel, ChannelBank, RawSegment, is_clock_spur, run_bank


@dataclass
class Segment:
    path: str
    start_utc: datetime
    duration_s: float
    snr_db: float            # median RF signal-to-noise ratio in the channel
    snr_peak_db: float
    freq_hz: int
    final_path: str = ""
    channel: str | None = None
    kind: str = ""
    speech_score: float = 0.0
    offset_hz: float = 0.0
    truncated: bool = False

    @property
    def quality(self) -> str:
        """good / fair / poor: how readable the recording should be."""
        if self.snr_db >= 20:
            return "good"
        return "fair" if self.snr_db >= 13 else "poor"


class AudioRecorder:
    """Record activity segments on a frequency for a time window."""

    def __init__(self, cfg, sdr, logger):
        self.cfg = cfg
        self.sdr = sdr
        self.log = logger
        a = cfg.section("audio")
        self.out_format = a.get("format", "ogg")
        self.ffmpeg = a.get("ffmpeg", "ffmpeg")
        self.opus_bitrate = a.get("opus_bitrate", "24k")
        self.keep_wav = bool(a.get("keep_wav", False))
        self.rec_dir = cfg.recordings_dir
        self.tmp_dir = cfg.data_dir / "tmp"
        self.min_free_pct = float(cfg.get("paths.min_free_disk_pct", 10) or 0)
        self._disk_warned = 0.0
        self.rejected: dict[str, int] = {}
        self.not_speech = 0             # transmissions the last record_channels() call judged and dropped
        self.last_stats: dict = {}
        try:
            from zoneinfo import ZoneInfo
            self.tz = ZoneInfo(cfg.get("timezone", "Europe/Istanbul"))
        except Exception:
            self.tz = timezone.utc

    def disk_ok(self) -> bool:
        """False when free space is below paths.min_free_disk_pct (recording is skipped)."""
        if self.min_free_pct <= 0:
            return True
        try:
            import shutil
            u = shutil.disk_usage(str(self.rec_dir))
            free_pct = 100.0 * u.free / max(1, u.total)
        except OSError:
            return True
        if free_pct < self.min_free_pct:
            if time.time() - self._disk_warned > 3600:
                self._disk_warned = time.time()
                self.log.warning("disk nearly full (%.1f%% free) — recording skipped", free_pct)
            return False
        return True

    # ------------------------------------------------------------------ capture
    def record_window(self, freq_hz: int, duration_s: float, stop_event: threading.Event, *,
                      mode: str = "fm", gain=None, channel: str | None = None, prefix: str = "rec",
                      accept: str = "speech", **kw) -> list[Segment]:
        """Record transmissions on one frequency."""
        return self.record_channels(freq_hz + 150_000, [Channel(float(freq_hz), channel)], duration_s,
                                    stop_event, mode=mode, gain=gain, prefix=prefix, accept=accept,
                                    fs=960_000, **kw)

    def record_channels(self, center_hz: float, channels: list[Channel], duration_s: float,
                        stop_event: threading.Event, *, mode: str = "fm", gain=None,
                        bw_hz: float | None = None, open_snr_db: float = 10.0, close_snr_db: float = 6.0,
                        hangover_s: float = 1.2, min_segment_s: float = 0.8, max_segment_s: float = 120.0,
                        min_speech_score: float = 0.5, prefix: str = "rec", accept: str = "speech",
                        fs: int = 2_400_000, overtime_s: float = 20.0) -> list[Segment]:
        """Watch all `channels` around `center_hz` at once and return the accepted transmissions.

        accept: "speech"    - only voice (tones, data, bare carriers and static are dropped)
                "modulated" - anything except a bare carrier (SSTV, ad-hoc scans)
                "elt"       - only the 121.5 MHz distress siren
        """
        self.not_speech = 0
        if not self.disk_ok():
            stop_event.wait(min(duration_s, 5))
            return []
        am = mode.lower() == "am"
        bw = float(bw_hz or (7000 if am else 11000))
        t_start = time.time()
        gain = self.gain_for(center_hz, gain, stop_event)
        left = duration_s - (time.time() - t_start)
        if left < 1 or stop_event.is_set():
            return []
        bank = ChannelBank(center_hz, fs, channels, bw_hz=bw, open_db=open_snr_db, close_db=close_snr_db,
                           hangover_s=hangover_s, max_segment_s=max_segment_s)
        raw: list[RawSegment] = []
        t0 = time.time()
        try:
            self.last_stats = run_bank(self.sdr, bank, left, stop_event, gain=gain,
                                       on_segment=raw.append, logger=self.log, overtime_s=overtime_s)
        except Exception as e:
            self.log.warning("capture failed at %.3f MHz: %s", center_hz / 1e6, e)
            return []
        out = []
        for r in raw:
            seg = self._process(r, t0, am, accept, min_segment_s, min_speech_score, prefix)
            if seg:
                out.append(seg)
        return out

    def gain_for(self, freq_hz: float, gain, stop_event=None):
        """Resolve "auto" to a measured, overload-free gain (hardware AGC reacts to the whole
        band, FM broadcast included, and pumps the noise floor)."""
        cal = getattr(self.sdr, "calibrator", None)
        if cal is None or not self.sdr.is_auto_gain(gain):
            return gain
        return cal.measure(freq_hz, stop_event) or 28.0

    def _process(self, r: RawSegment, t0: float, am: bool, accept: str, min_s: float,
                 min_score: float, prefix: str) -> Segment | None:
        f_mhz = r.channel.freq_hz / 1e6

        def reject(why, measures=""):
            self.rejected[why] = self.rejected.get(why, 0) + 1
            self.log.info("%s %.4f MHz: %.1f s, SNR %.0f dB dropped (%s)%s", prefix, f_mhz, r.open_s, r.snr_db, why,
                          f": {measures}" if measures else "")

        if r.open_s < min_s:
            return reject("short")
        gate, span = dsp.carrier_gate(r.iq, r.rate, r.snr_db)
        audio, offset, mod = (dsp.demod_am if am else dsp.demod_fm)(r.iq[span], r.rate)
        g = gate[span]
        audio = audio * g[len(g) - len(audio):]
        rf = f"offset {offset:+.0f} Hz, " + (f"depth {mod:.2f}" if am else f"deviation {mod:.0f} Hz")
        if is_clock_spur(r.channel.freq_hz + offset, 600) and mod < (0.1 if am else 700):
            return reject("receiver spur", rf)
        voice = dsp.to_voice_band(audio, r.rate, deemphasis=not am)
        c = dsp.classify(voice, fm=not am)
        measures = f"{c.measures()}, {rf}"
        if accept == "elt":
            if dsp.elt_sweep_score(voice) < 0.5:
                return reject("no ELT sweep", measures)
        elif accept == "speech":
            if c.kind != dsp.SPEECH or c.speech_score < min_score:
                self.not_speech += 1
                return reject(f"not speech: {c.kind}, score {c.speech_score:.2f}", f"rule {c.rule or 'score'}, {measures}")
            if r.snr_db < 12 and r.open_s < 2.5:
                self.not_speech += 1
                return reject("too weak and short to judge", measures)
        elif mod < (0.04 if am else 250):
            return reject("bare carrier", measures)
        if accept == "speech":
            voice = dsp.denoise(voice)
        voice = dsp.normalize(voice)
        pcm = (voice * 32767).astype("<i2").tobytes()
        start = t0 + r.start_s + span.start / r.rate
        seg = self._write_segment(pcm, dsp.AUDIO_RATE, int(r.channel.freq_hz), start,
                                  len(voice) / dsp.AUDIO_RATE, r.snr_peak_db, r.snr_db, r.channel.name, prefix)
        if seg:
            seg.kind, seg.speech_score, seg.offset_hz, seg.truncated = c.kind, c.speech_score, offset, r.truncated
        return seg

    def _write_segment(self, pcm: bytes, rate: int, freq_hz: int, start_ts: float, dur: float,
                       snr_peak: float, snr: float, channel, prefix) -> Segment | None:
        start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
        stamp = start_dt.astimezone(self.tz).strftime("%Y%m%d-%H%M%S")
        base = f"{prefix}_{stamp}_{freq_hz // 1000}k"
        wav_path = self.tmp_dir / f"{base}.wav"
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with wave.open(str(wav_path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm)
        except (wave.Error, OSError) as e:
            self.log.warning("WAV write failed: %s", e)
            return None
        seg = Segment(str(wav_path), start_dt, dur, snr, snr_peak, freq_hz, channel=channel)
        final = self._encode(wav_path, base)
        seg.final_path = final or str(wav_path)
        if final and final != str(wav_path) and not self.keep_wav:
            try:
                wav_path.unlink()
            except OSError:
                pass
        return seg

    def _encode(self, wav_path: Path, base: str) -> str | None:
        """Encode the WAV to the target format; without ffmpeg return the WAV."""
        if self.out_format == "wav":
            dst = self.rec_dir / f"{base}.wav"
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if str(wav_path) != str(dst):
                    import shutil
                    shutil.copy2(wav_path, dst)
                return str(dst)
            except OSError:
                return str(wav_path)
        ext = "ogg" if self.out_format == "ogg" else "mp3"
        dst = self.rec_dir / f"{base}.{ext}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        if self.out_format == "ogg":
            cmd = [self.ffmpeg, "-y", "-loglevel", "error", "-i", str(wav_path),
                   "-c:a", "libopus", "-b:a", self.opus_bitrate, "-application", "voip", str(dst)]
        else:
            cmd = [self.ffmpeg, "-y", "-loglevel", "error", "-i", str(wav_path),
                   "-c:a", "libmp3lame", "-b:a", "48k", str(dst)]
        try:
            subprocess.run(cmd, check=True, timeout=120, capture_output=True)
            return str(dst)
        except (subprocess.SubprocessError, FileNotFoundError, OSError) as e:
            self.log.warning("audio encoding failed (%s), using WAV: %s", self.out_format, e)
            # move the WAV to the recordings folder
            try:
                fallback = self.rec_dir / f"{base}.wav"
                import shutil
                shutil.copy2(wav_path, fallback)
                return str(fallback)
            except OSError:
                return str(wav_path)
