"""Demodulation, audio conditioning and signal classification for narrow channels.

Everything here is a pure function of a complex baseband segment (one channel,
already filtered, `rate` samples/s), so it can be tested without a dongle.

Why the decision is not made on the audio level: an FM discriminator is LOUDEST
when there is no carrier (static) and becomes quiet when a carrier appears, and an
AM detector under automatic gain follows the noise floor. Whether a channel is
active is therefore decided on RF signal-to-noise ratio (receiver.py); this module
then decides WHAT was received: speech, a tone, a bare carrier, data or noise.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import signal as sps

AUDIO_RATE = 16000

SPEECH, TONE, CARRIER, DATA = "speech", "tone", "carrier", "data"


@dataclass
class Classification:
    kind: str
    speech_score: float     # 0..1
    voiced: float           # fraction of frames with a clear pitch
    level_std_db: float     # syllabic level variation
    flatness: float         # median spectral flatness in the voice band (noise ~0.55)
    wander: float = 0.0     # relative spread of the pitch period
    rhythm: float = 0.0     # rhythm_regularity()
    tone: float = 0.0       # fraction of frames that are a bare tone
    rule: str = ""          # the limits that ruled out speech ("" = the score alone decided)

    def measures(self) -> str:
        """The numbers for the log, so that a wrongly dropped transmission can be judged later."""
        return (f"pitch {self.voiced:.2f}, wander {self.wander:.3f}, level {self.level_std_db:.1f} dB, "
                f"flatness {self.flatness:.2f}, rhythm {self.rhythm:.2f}, tone {self.tone:.2f}")


def carrier_gate(z: np.ndarray, rate: int, snr_db: float) -> tuple[np.ndarray, slice]:
    """Smooth 0..1 mask of the samples where a carrier is present, plus the active span.

    Without it the pre-roll, the squelch tail and deep fades are full-scale static."""
    n = max(3, int(rate * 0.012))
    p = np.convolve(np.abs(z) ** 2, np.ones(n) / n, mode="same")
    snr = 10 ** (snr_db / 10)
    top = float(np.percentile(p, 75))
    noise = top / (1 + snr)
    on = p > noise + (top - noise) * min(0.35, 2.5 / max(1.0, snr) + 0.02)
    idx = np.flatnonzero(on)
    if not len(idx):
        return np.ones(len(z), np.float32), slice(0, len(z))
    # keep short gaps closed (AM troughs, single fades of one syllable stay muted, not chopped)
    m = max(3, int(rate * 0.02))
    g = np.convolve(on.astype(np.float32), np.ones(m) / m, mode="same")
    pad = int(rate * 0.03)
    return g.astype(np.float32), slice(max(0, idx[0] - pad), min(len(z), idx[-1] + pad))


def demod_fm(z: np.ndarray, rate: int, max_dev_hz: float = 5000.0) -> tuple[np.ndarray, float, float]:
    """Discriminator. Returns (audio, carrier offset in Hz, RMS deviation in Hz)."""
    if len(z) < 2:
        return np.zeros(0, np.float32), 0.0, 0.0
    f = np.angle(z[1:] * np.conj(z[:-1])) * rate / (2 * np.pi)
    # power-weighted: samples in a fade carry random phase and must not bias the offset
    w = np.abs(z[1:]) ** 2
    offset = float(np.sum(f * w) / max(1e-20, float(np.sum(w))))
    f = f - offset
    rms = float(np.sqrt(np.sum(f * f * w) / max(1e-20, float(np.sum(w)))))
    return np.clip(f / max_dev_hz, -1.5, 1.5).astype(np.float32), offset, rms


def demod_am(z: np.ndarray, rate: int) -> tuple[np.ndarray, float, float]:
    """Envelope detector normalised by the carrier. Returns (audio, offset Hz, RMS modulation depth)."""
    if len(z) < 2:
        return np.zeros(0, np.float32), 0.0, 0.0
    env = np.abs(z).astype(np.float32)
    n = max(3, int(rate * 0.15))
    carrier = sps.fftconvolve(env, np.ones(n, np.float32) / n, mode="same")
    ones = sps.fftconvolve(np.ones_like(env), np.ones(n, np.float32) / n, mode="same")
    carrier = np.maximum(carrier / np.maximum(ones, 1e-3), 0.05 * float(np.mean(env)) + 1e-9)
    audio = np.clip(env / carrier - 1.0, -1.5, 1.5)
    offset = float(np.angle(np.sum(z[1:] * np.conj(z[:-1]))) * rate / (2 * np.pi))
    return audio.astype(np.float32), offset, float(np.sqrt(np.mean(audio ** 2)))


def to_voice_band(audio: np.ndarray, rate: int, *, deemphasis: bool) -> np.ndarray:
    """De-emphasis (FM), 300–3400 Hz band-pass (also removes CTCSS/hum) and 16 kHz resampling."""
    if len(audio) < 64:
        return np.zeros(0, np.float32)
    if deemphasis:
        # communications FM uses 6 dB/octave pre-emphasis over the whole voice band
        a = float(np.exp(-2 * np.pi * 300.0 / rate))
        audio = sps.lfilter([1 - a], [1, -a], audio)
    sos = sps.butter(4, [300, 3400], btype="bandpass", fs=rate, output="sos")
    audio = sps.sosfilt(sos, audio)
    g = np.gcd(int(rate), AUDIO_RATE)
    if rate != AUDIO_RATE:
        audio = sps.resample_poly(audio, AUDIO_RATE // g, rate // g)
    return audio.astype(np.float32)


def rhythm_regularity(level_db: np.ndarray, hop_s: float = 0.02) -> float:
    """0..1: how exactly the loudness pattern repeats (period 0.2-4 s, at least 4 repeats).

    Telemetry, pagers and beepers repeat to the millisecond; speech never does."""
    w = int(10 / hop_s)
    if len(level_db) >= 2 * w:                      # long recordings: timing drifts, judge 10 s pieces
        return float(np.median([rhythm_regularity(level_db[i:i + w], hop_s) for i in range(0, len(level_db) - w + 1, w)]))
    x = np.maximum(level_db, np.percentile(level_db, 95) - 20)
    x = x - x.mean()
    n = len(x)
    lo, hi = int(0.2 / hop_s), min(int(4.0 / hop_s), n // 4)
    if hi <= lo + 2 or float(np.mean(x ** 2)) < 1.0:
        return 0.0
    r = np.array([np.dot(x[:-k], x[k:]) / np.sqrt(np.dot(x[:-k], x[:-k]) * np.dot(x[k:], x[k:]) + 1e-9)
                  for k in range(lo, hi)])
    # only a peak counts: slow level changes correlate at short lags without repeating
    peaks = sps.find_peaks(r, prominence=0.4)[0]
    return float(np.clip(r[peaks].max(), 0, 1)) if len(peaks) else 0.0


def classify(voice: np.ndarray, rate: int = AUDIO_RATE, *, fm: bool = False) -> Classification:
    """Tell speech from tones, data and noise using pitch, syllabic rhythm and spectral shape."""
    n, hop = int(rate * 0.04), int(rate * 0.02)
    if len(voice) < n * 5:
        return Classification(DATA, 0.0, 0.0, 0.0, 1.0, rule="too short")
    frames = np.lib.stride_tricks.sliding_window_view(voice, n)[::hop]
    win = np.hanning(n).astype(np.float32)
    nfft = 2 * n
    spec = np.abs(np.fft.rfft(frames * win, nfft, axis=1)) ** 2
    freqs = np.fft.rfftfreq(nfft, 1 / rate)
    band = spec[:, (freqs >= 350) & (freqs <= 3200)] + 1e-14
    power = band.sum(1)
    level = 10 * np.log10(power)
    loud = level > np.percentile(level, 95) - 15        # ignore pauses
    flat = np.exp(np.mean(np.log(band), 1)) / np.mean(band, 1)
    # autocorrelation pitch (70–350 Hz), corrected for the window
    ac = np.fft.irfft(spec, axis=1)[:, :n]
    wac = np.fft.irfft(np.abs(np.fft.rfft(win, nfft)) ** 2)[:n]
    lo, hi = int(rate / 350), int(rate / 70)
    nac = (ac[:, lo:hi] / wac[lo:hi]) / np.maximum(ac[:, :1] / wac[0], 1e-14)
    lag = nac.argmax(1)
    pitched = (nac.max(1) > 0.55) & loud
    # a steady tone is periodic too: it occupies one or two spectral lines
    top = np.sort(band, axis=1)[:, -5:].sum(1) / power
    tonal = (top > 0.8) & loud
    nl = max(1, int(loud.sum()))
    voiced = float((pitched & ~tonal).sum() / nl)
    tone_frac = float(tonal.sum() / nl)
    flatness = float(np.median(flat[loud])) if loud.any() else 1.0
    # syllabic variation: 5-frame smoothing removes the estimation noise of single frames
    sm = np.convolve(level, np.ones(5) / 5, mode="valid")
    std = float(np.std(sm))
    # pitch wanders in speech; machine-made periodic signals keep it fixed
    lags = lag[pitched & ~tonal] + lo
    wander = float(np.std(lags) / np.mean(lags)) if len(lags) > 3 else 0.0
    score = (min(1.0, voiced / 0.35) * 0.45 + min(1.0, std / 4.0) * 0.30
             + float(np.clip((0.50 - flatness) / 0.25, 0, 1)) * 0.25)
    rhythm = rhythm_regularity(level)
    # Beeps with data in between (159.1 MHz, live) reach 0.09 in 38 s of FM, speech stays far
    # above that. Short pieces and AM keep the low limit: weakly modulated AM talk drops to 0.15.
    min_voiced = 0.15 if fm and len(voice) > 8 * rate else 0.08
    rules = [name for name, hit in (("pitch", voiced < min_voiced), ("level", std < 1.2),
                                    ("fixed pitch", wander < 0.01 and len(lags) > 20),
                                    ("rhythm", rhythm > 0.7), ("tone", tone_frac > 0.5)) if hit]
    if rules:
        score = min(score, 0.3)
    kind = TONE if tone_frac > 0.5 else SPEECH if score >= 0.5 else DATA
    return Classification(kind, float(score), voiced, std, flatness, wander, rhythm, tone_frac, "+".join(rules))


def denoise(voice: np.ndarray, rate: int = AUDIO_RATE, max_atten_db: float = 12.0) -> np.ndarray:
    """Gentle spectral gate: attenuates stationary hiss without 'musical noise'."""
    if len(voice) < 2048:
        return voice
    _, _, Z = sps.stft(voice, rate, nperseg=512, noverlap=384)
    P = np.abs(Z) ** 2
    # time/frequency smoothing first, so the gain is not driven by single noisy bins
    Ps = sps.convolve2d(P, np.ones((3, 5)) / 15, mode="same", boundary="symm")
    noise = np.percentile(Ps, 15, axis=1, keepdims=True) * 1.3
    gain = np.sqrt(np.clip(1.0 - noise / np.maximum(Ps, 1e-14), 10 ** (-max_atten_db / 10), 1.0))
    _, out = sps.istft(Z * gain, rate, nperseg=512, noverlap=384)
    return out[: len(voice)].astype(np.float32)


def normalize(voice: np.ndarray, target_dbfs: float = -18.0) -> np.ndarray:
    """Level the loudness on the active parts and limit peaks softly."""
    if not len(voice):
        return voice
    n = AUDIO_RATE // 50
    m = len(voice) // n
    if m < 1:
        return voice
    p = np.mean(voice[: m * n].reshape(m, n) ** 2, 1)
    act = float(np.mean(p[p >= np.percentile(p, 60)]))
    g = 10 ** (target_dbfs / 20) / max(1e-6, act ** 0.5)
    return (np.tanh(voice * g / 0.9) * 0.9).astype(np.float32)


def elt_sweep_score(voice: np.ndarray, rate: int = AUDIO_RATE) -> float:
    """0..1 likelihood of the 121.5 MHz ELT siren.

    ICAO Annex 10: audio swept DOWNWARD over at least 700 Hz inside 300–1600 Hz,
    2–4 times per second, on a continuous carrier."""
    n, hop = 512, 128
    if len(voice) < rate:
        return 0.0
    fr = np.lib.stride_tricks.sliding_window_view(voice, n)[::hop] * np.hanning(n)
    spec = np.abs(np.fft.rfft(fr, 2048, axis=1)) ** 2
    f = np.fft.rfftfreq(2048, 1 / rate)
    sel = (f >= 280) & (f <= 1700)
    b = spec[:, sel]
    pk = b.argmax(1)
    track = f[sel][pk]
    # energy concentrated around the peak -> a tone in this frame
    cs = np.cumsum(np.pad(b, ((0, 0), (1, 0))), axis=1)
    w = 10
    conc = (cs[np.arange(len(pk)), np.minimum(pk + w, b.shape[1])]
            - cs[np.arange(len(pk)), np.maximum(pk - w, 0)]) / np.maximum(b.sum(1), 1e-14)
    tonal = float(np.mean(conc > 0.4))
    span = float(np.percentile(track, 92) - np.percentile(track, 8))
    d = np.diff(track)
    down = float(np.mean(d < 0)) - float(np.mean(d > 0))
    x = track - track.mean()
    ac = np.correlate(x, x, "full")[len(x) - 1:]
    fps = rate / hop
    seg = ac[int(fps / 4.6): int(fps / 1.7)] / max(1e-9, ac[0])
    per = float(seg.max()) if len(seg) else 0.0
    if tonal < 0.4 or span < 500 or down < 0.15 or per < 0.35:
        return 0.0
    return float(min(1.0, 0.4 * tonal + 0.3 * min(1, span / 700) + 0.3 * min(1, per / 0.6)))
