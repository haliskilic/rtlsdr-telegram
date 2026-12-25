"""Wideband IQ receiver: every channel of a 2 MHz window is watched at once.

    rtl_sdr -> FFT filter bank (overlap-save) -> SNR per channel -> squelch
            -> complex baseband of the open channels only -> demodulation (voicedsp)

Advantages over tuning rtl_fm to one frequency at a time:
  * the squelch works on carrier-to-noise ratio, independent of gain and modulation;
  * a transmission anywhere in the window is caught, with pre-roll (no clipped start);
  * the channel is tuned exactly and filtered to its own bandwidth.

The front end of an RTL-SDR has only 8 bits: near strong FM/TV transmitters a high
gain clips the converter and fills every channel with intermodulation products.
`GainCalibrator` therefore measures the band and picks the highest gain that stays linear.
"""
from __future__ import annotations

import queue
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np
from scipy import fft as sfft
from scipy import signal as sps

R820T_GAINS = (49.6, 44.5, 40.2, 36.4, 32.8, 28.0, 22.9, 19.7, 15.7, 12.5, 7.7, 3.7)
XTAL_HZ = 28.8e6
_xtal_scale = 1.0       # 1 + sdr.ppm / 1e6


def set_crystal_ppm(ppm: float) -> None:
    """SdrManager passes sdr.ppm here once, so that every caller of is_clock_spur() agrees."""
    global _xtal_scale
    _xtal_scale = 1 + ppm / 1e6


def is_clock_spur(freq_hz: float, tol_hz: float = 2500.0) -> bool:
    """True for the dongle's own birdies.

    The 28.8 MHz reference (and its half, 14.4 MHz) and the 48 MHz USB clock (24 MHz)
    leak into the tuner; their harmonics look like strong, perfectly steady carriers.
    With a ppm correction the scale shows true frequencies and the harmonics move off
    the round numbers by that amount (65 ppm: 144.0 -> 144.0094 MHz)."""
    for base in (XTAL_HZ / 2 * _xtal_scale, 24e6 * _xtal_scale):
        k = round(freq_hz / base)
        if k > 0 and abs(freq_hz - k * base) <= tol_hz:
            return True
    return False


def u8_to_iq(raw: bytes) -> np.ndarray:
    a = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
    a = (a - 127.4) * (1 / 127.5)
    return a.view(np.complex64)


def clip_fraction(raw: bytes) -> float:
    a = np.frombuffer(raw, dtype=np.uint8)
    return float(np.count_nonzero((a == 0) | (a == 255)) / max(1, a.size))


class IQStream:
    """rtl_sdr subprocess with a reader thread and a bounded queue."""

    def __init__(self, cmd: list[str], block_bytes: int, log_path=None, max_blocks: int = 200):
        self.cmd, self.block_bytes, self.log_path = cmd, block_bytes, log_path
        self.q: "queue.Queue[bytes | None]" = queue.Queue(maxsize=max_blocks)
        self.dropped = 0
        self.proc: subprocess.Popen | None = None
        self.stderr = b""
        self._stop = False

    def __enter__(self):
        self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._threads = [threading.Thread(target=self._read, daemon=True),
                         threading.Thread(target=self._read_err, daemon=True)]
        for th in self._threads:
            th.start()
        return self

    def _read(self):
        try:
            while not self._stop:
                b = self.proc.stdout.read(self.block_bytes)
                if len(b) < self.block_bytes:
                    break
                try:
                    self.q.put_nowait(b)
                except queue.Full:
                    self.dropped += 1
        except (OSError, ValueError):
            pass
        while True:  # the end marker must always arrive
            try:
                self.q.put_nowait(None)
                return
            except queue.Full:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass

    def _read_err(self):
        try:
            for line in self.proc.stderr:
                self.stderr = (self.stderr + line)[-4000:]
        except (OSError, ValueError):
            pass

    def read(self, timeout: float = 3.0) -> bytes | None:
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def __exit__(self, *exc):
        self._stop = True
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(3)
            for th in self._threads:
                th.join(2)
            for p in (self.proc.stdout, self.proc.stderr):
                try:
                    p.close()
                except OSError:
                    pass


@dataclass
class Channel:
    freq_hz: float
    name: str | None = None


@dataclass
class RawSegment:
    channel: Channel
    start_s: float                 # stream time of the first sample
    rate: int
    iq: np.ndarray
    snr_db: float                  # median while open
    snr_peak_db: float
    open_s: float                  # time above the squelch
    truncated: bool = False


@dataclass
class _Open:
    blocks: list = field(default_factory=list)
    snrs: list = field(default_factory=list)
    start: int = 0
    last: int = 0


class ChannelBank:
    """Overlap-save filter bank with a per-channel SNR squelch (feed blocks, get segments)."""

    def __init__(self, center_hz: float, fs: int, channels: list[Channel], *, bw_hz: float,
                 out_rate: int = 24000, open_db: float = 10.0, close_db: float = 6.0,
                 hangover_s: float = 1.0, preroll_s: float = 0.25, max_segment_s: float = 120.0,
                 neighbour_hz: float = 13000.0, max_open: int = 6, attack: int = 4):
        if fs % out_rate:
            raise ValueError("sample rate must be a multiple of the channel rate")
        self.fs, self.center, self.rate = fs, center_hz, out_rate
        self.M = out_rate // 50                         # 20 ms blocks -> 50 Hz bins
        self.N = self.M * (fs // out_rate)
        self.ov_out = self.M // 4
        self.hop_out = self.M - self.ov_out
        self.hop_in = self.hop_out * (fs // out_rate)
        self.hop_s = self.hop_out / out_rate
        self.block_bytes = self.hop_in * 2
        self.bw = bw_hz
        self.channels = [c for c in channels if abs(c.freq_hz - center_hz) < fs / 2 - bw_hz]
        self.k = np.array([round((c.freq_hz - center_hz) * self.N / fs) for c in self.channels], int)
        order = np.argsort(self.k)
        self.channels = [self.channels[i] for i in order]
        self.k = self.k[order]
        h = sps.firwin(self.ov_out - 1 if self.ov_out % 2 == 0 else self.ov_out, min(bw_hz / 2 + 400, out_rate * 0.45), fs=out_rate)
        self.H = np.fft.fft(h, self.M).astype(np.complex64)
        self.half = max(1, int(bw_hz / 2 * self.N / fs))
        self.open_lin, self.close_lin = 10 ** (open_db / 10), 10 ** (close_db / 10)
        self.hang = max(1, int(hangover_s / self.hop_s))
        self.pre = max(1, int(preroll_s / self.hop_s))
        self.maxlen = max(4, int(max_segment_s / self.hop_s))
        self.attack, self.max_open = attack, max_open
        nb = max(1, int(neighbour_hz * self.N / fs))
        self.lo = np.searchsorted(self.k, self.k - nb, "left")
        self.hi = np.searchsorted(self.k, self.k + nb, "right")
        self.tail = np.zeros(self.N - self.hop_in, np.complex64)
        self.ring: deque = deque(maxlen=self.pre + attack + 1)
        self.recent: deque = deque(maxlen=attack)
        self.n = 0
        self.open: dict[int, _Open] = {}
        self.segments: list[RawSegment] = []
        self.snr_max = np.zeros(len(self.k))
        self.busy = np.zeros(len(self.k))
        self._groups = max(4, int(fs // 100_000))

    # ---------------------------------------------------------------- one hop
    def feed(self, x: np.ndarray) -> None:
        buf = np.concatenate([self.tail, x])
        self.tail = buf[self.hop_in:]
        X = sfft.fft(buf)
        self.ring.append((self.n, X))
        self.recent.append(self._snr(X))
        snr = np.mean(self.recent, axis=0)
        self.snr_max = np.maximum(self.snr_max, snr)
        self.busy += snr >= self.close_lin
        self._squelch(snr, X)
        self.n += 1

    def _snr(self, X) -> np.ndarray:
        P = np.fft.fftshift(X.real ** 2 + X.imag ** 2)
        # local noise density: the median over ~100 kHz groups ignores the signals themselves;
        # the median of exponentially distributed power is ln2 times its mean
        g = self.N // self._groups
        med = np.median(P[: g * self._groups].reshape(self._groups, g)[:, ::4], axis=1) / 0.6931
        centres = (np.arange(self._groups) + 0.5) * g
        idx = self.k + self.N // 2
        noise = np.interp(idx, centres, med)
        cs = np.concatenate([[0.0], np.cumsum(P, dtype=np.float64)])
        a, b = np.clip(idx - self.half, 0, self.N), np.clip(idx + self.half + 1, 0, self.N)
        return np.maximum((cs[b] - cs[a]) / np.maximum((b - a) * noise, 1e-20) - 1.0, 1e-3)

    def _baseband(self, i: int, n: int, X) -> np.ndarray:
        k0 = int(self.k[i])
        bins = (np.fft.fftfreq(self.M, 1 / self.M).astype(int) + k0) % self.N
        y = sfft.ifft(X[bins] * self.H) * (self.M / self.N)
        # each block starts hop_in samples later: restore a continuous oscillator phase
        ph = np.exp(-2j * np.pi * ((k0 * self.hop_in * n) % self.N) / self.N)
        return (y[self.ov_out:] * ph).astype(np.complex64)

    def _squelch(self, snr, X) -> None:
        if len(self.recent) >= self.attack:
            for i in np.flatnonzero(snr >= self.open_lin):
                if i in self.open or len(self.open) >= self.max_open:
                    continue
                if snr[i] < snr[self.lo[i]:self.hi[i]].max():
                    continue        # splatter of a stronger neighbour
                if any(self.lo[i] <= j < self.hi[i] for j in self.open):
                    continue        # already recording this transmission
                o = _Open(start=self.ring[0][0], last=self.n)
                o.blocks = [self._baseband(i, n, Xn) for n, Xn in list(self.ring)[:-1]]
                self.open[i] = o
        for i in list(self.open):
            o = self.open[i]
            o.blocks.append(self._baseband(i, self.n, X))
            if snr[i] >= self.close_lin:
                o.last = self.n
                o.snrs.append(float(snr[i]))
            if self.n - o.last >= self.hang:
                self._close(i)
            elif len(o.blocks) >= self.maxlen:
                self._close(i, truncated=True)

    def _close(self, i: int, truncated: bool = False) -> None:
        o = self.open.pop(i)
        keep = min(len(o.blocks), o.last - o.start + 1 + int(0.15 / self.hop_s))
        s = np.array(o.snrs or [1e-3])
        self.segments.append(RawSegment(
            self.channels[i], o.start * self.hop_s, self.rate, np.concatenate(o.blocks[:keep]),
            float(10 * np.log10(np.median(s))), float(10 * np.log10(s.max())), len(s) * self.hop_s, truncated))

    def flush(self) -> None:
        for i in list(self.open):
            self._close(i)

    def take(self) -> list[RawSegment]:
        out, self.segments = self.segments, []
        return out


class GainCalibrator:
    """Pick the highest tuner gain that keeps the ADC linear in a band (cached)."""

    TTL_S = 12 * 3600

    def __init__(self, sdr, logger, storage=None):
        self.sdr, self.log, self.st = sdr, logger, storage
        self.cache: dict[str, tuple[float, float]] = {}

    @staticmethod
    def key(freq_hz: float) -> str:
        return f"gain_{int(freq_hz // 4e6) * 4}"

    def cached(self, freq_hz: float) -> float | None:
        k = self.key(freq_hz)
        v = self.cache.get(k)
        if v is None and self.st is not None:
            v = self.st.kv_get(k, None)
        if v and time.time() - float(v[0]) < self.TTL_S:
            self.cache[k] = (float(v[0]), float(v[1]))
            return float(v[1])
        return None

    @staticmethod
    def acceptable(raw: bytes) -> bool:
        """No clipping and ~12 dB of headroom for signals that appear later."""
        x = u8_to_iq(raw)
        x = x - x.mean()
        return clip_fraction(raw) < 1e-5 and float(np.mean(np.abs(x) ** 2)) < 10 ** (-15 / 10)

    def measure(self, freq_hz: float, stop_event=None) -> float | None:
        """Needs the dongle. Binary search over the tuner's gain table."""
        c = self.cached(freq_hz)
        if c is not None:
            return c
        lo, hi, best, got = 0, len(R820T_GAINS) - 1, None, False
        while lo <= hi and not (stop_event and stop_event.is_set()):
            mid = (lo + hi) // 2
            raw = self._capture(freq_hz, R820T_GAINS[mid])
            if raw is None:
                break
            got = True
            if self.acceptable(raw):
                best, hi = R820T_GAINS[mid], mid - 1
            else:
                lo = mid + 1
        else:
            if got and best is None:
                best = R820T_GAINS[-1]
            if best is not None and lo > hi:
                v = (time.time(), best)
                self.cache[self.key(freq_hz)] = v
                if self.st is not None:
                    self.st.kv_set(self.key(freq_hz), list(v))
                self.log.info("gain calibrated: %.1f MHz -> %.1f dB", freq_hz / 1e6, best)
                return best
        return None

    def _capture(self, freq_hz: float, gain: float, fs: int = 2_400_000) -> bytes | None:
        n = fs // 2
        self.sdr.wait_ready()
        try:
            r = subprocess.run(self.sdr.iq_cmd(int(freq_hz), fs, gain=gain, num_samples=n),
                               capture_output=True, timeout=8)
        except (subprocess.SubprocessError, OSError) as e:
            self.sdr.mark_released()
            self.sdr.note_capture(bool(getattr(e, "stdout", None)))
            return None
        self.sdr.mark_released()
        self.sdr.note_capture(len(r.stdout) > 0)
        raw = r.stdout[-(n // 2) * 2 * 2:]      # skip the tuner settling time
        return raw if len(raw) > n // 2 else None


def run_bank(sdr, bank: ChannelBank, seconds: float, stop_event, *, gain, on_segment,
             logger, overtime_s: float = 20.0) -> dict:
    """Stream from the dongle into the bank. A transmission that began inside the window may
    finish after the deadline; one that was there from the start is most likely a carrier
    that never stops, and waiting for it only takes time from the other windows."""
    sdr.wait_ready()
    cmd = sdr.iq_cmd(int(bank.center), bank.fs, gain=gain)
    clip = 0.0
    blocks = 0
    with IQStream(cmd, bank.block_bytes) as st:
        t0 = time.time()
        settle = int(0.1 / bank.hop_s)
        while not stop_event.is_set():
            now = time.time() - t0
            if now >= seconds and (now >= seconds + overtime_s
                                   or not any(o.start * bank.hop_s > 2 for o in bank.open.values())):
                break
            raw = st.read(3.0 if blocks else 6.0)      # opening is slow on a busy machine
            if raw is None:
                break
            blocks += 1
            if blocks <= settle:
                continue
            if blocks % 16 == 0:
                clip = max(clip, clip_fraction(raw))
            bank.feed(u8_to_iq(raw))
            for s in bank.take():
                on_segment(s)
        bank.flush()
        for s in bank.take():
            on_segment(s)
    sdr.mark_released()
    if blocks or not stop_event.is_set():
        sdr.note_capture(blocks > 0)
    if not blocks and stop_event.is_set():
        return {"blocks": 0, "dropped": 0, "clip": 0.0}
    if not blocks:
        tail = st.stderr.decode("utf-8", "replace").strip().splitlines()[-2:]
        raise RuntimeError("no IQ data from rtl_sdr: " + " | ".join(tail))
    if st.dropped:
        logger.warning("CPU too slow: %d of %d IQ blocks dropped", st.dropped, blocks + st.dropped)
    return {"blocks": blocks, "dropped": st.dropped, "clip": clip}
