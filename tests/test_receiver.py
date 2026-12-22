"""Receiver tests on synthetic IQ: what must be reported and, above all, what must not."""
import numpy as np
import pytest
from scipy import signal as sps

from rtlsdr_telegram.sdr import voicedsp as v
from rtlsdr_telegram.sdr.receiver import (Channel, ChannelBank, GainCalibrator, is_clock_spur, u8_to_iq)

FS = 960_000
RNG = np.random.default_rng(7)


def speech(sec, rate=24000, f0=130.0):
    """Voiced syllables of irregular length and pitch with pauses, like real talk."""
    rng = np.random.default_rng(11)
    n = int(sec * rate)
    env, pitch, i = np.zeros(n), np.full(n, f0), 0
    while i < n:
        k, gap = int(rng.uniform(0.09, 0.32) * rate), int(rng.choice([0.03, 0.06, 0.12, 0.3]) * rng.uniform(0.7, 1.3) * rate)
        m = min(k, n - i)
        env[i:i + m] = (np.hanning(k) ** 0.5 * rng.uniform(0.5, 1.0))[:m]
        pitch[i:i + m] = f0 * rng.uniform(0.85, 1.2) * np.linspace(1.05, 0.93, k)[:m]
        i += k + gap
    src = sps.sawtooth(2 * np.pi * np.cumsum(pitch) / rate)
    out = sum(g * sps.lfilter(*sps.iirpeak(f, q, fs=rate), src) for f, q, g in ((600, 5, 1), (1300, 8, 0.8), (2500, 10, 0.5)))
    out = out * env
    return (out / np.max(np.abs(out)) * 0.9).astype(np.float32)


def noise(n, p=1.0):
    return (RNG.normal(size=n) + 1j * RNG.normal(size=n)) * np.sqrt(p / 2)


def fm(audio, rate=24000, dev=2500):
    return np.exp(2j * np.pi * dev * np.cumsum(audio) / rate)


def wideband(parts, sec):
    """parts: [(offset_hz, start_s, baseband@24k, snr_db in 12.5 kHz)] -> u8 IQ at FS."""
    n = int(sec * FS)
    x = noise(n)
    for off, start, bb, snr in parts:
        up = sps.resample_poly(bb, FS // 24000, 1)
        i = int(start * FS)
        up = up[: n - i]
        a = np.sqrt(10 ** (snr / 10) * 12500 / FS)
        x[i:i + len(up)] += a * up * np.exp(2j * np.pi * off * np.arange(len(up)) / FS)
    x *= 0.12
    raw = np.empty(2 * n)
    raw[0::2], raw[1::2] = x.real, x.imag
    return np.clip(np.round(raw * 127.5 + 127.4), 0, 255).astype(np.uint8).tobytes()


def run(raw, bank):
    for i in range(0, len(raw) - bank.block_bytes + 1, bank.block_bytes):
        bank.feed(u8_to_iq(raw[i:i + bank.block_bytes]))
    bank.flush()
    return bank.take()


def raster(center=145.0e6, step=12500, half=0.4e6):
    k = int(half // step)
    return [Channel(center + i * step) for i in range(-k, k + 1)]


def test_noise_only_opens_nothing():
    assert run(wideband([], 3), ChannelBank(145e6, FS, raster(), bw_hz=11000)) == []


def test_fm_speech_is_found_on_the_right_channel_and_recovered():
    a = speech(2.0)
    segs = run(wideband([(212_500 + 700, 0.7, fm(a), 20)], 3.5), ChannelBank(145e6, FS, raster(), bw_hz=11000))
    assert len(segs) == 1
    s = segs[0]
    assert s.channel.freq_hz == 145.2125e6
    assert 0.3 < s.start_s < 0.75 and 1.9 < len(s.iq) / s.rate < 2.7       # pre-roll, no clipped start
    assert abs(s.snr_db - 20) < 2.5
    gate, span = v.carrier_gate(s.iq, s.rate, s.snr_db)
    audio, off, dev = v.demod_fm(s.iq[span], s.rate)
    audio = audio * gate[span][1:]
    assert abs(len(audio) / s.rate - 2.0) < 0.15        # pre-roll and tail static removed
    assert abs(off - 700) < 120 and dev > 200
    voice = v.to_voice_band(audio, s.rate, deemphasis=False)
    ref = v.to_voice_band(a.astype(np.float32), 24000, deemphasis=False)
    c = sps.correlate(voice, ref, "full")
    rho = np.abs(c).max() / np.sqrt((voice ** 2).sum() * (ref ** 2).sum())
    assert rho > 0.8
    assert v.classify(voice).kind == v.SPEECH


def test_am_speech_recovered():
    a = speech(2.0, f0=180)
    segs = run(wideband([(-300_000, 0.5, 1 + 0.7 * a, 18)], 3), ChannelBank(145e6, FS, raster(step=25000, half=0.4e6), bw_hz=8000))
    assert len(segs) == 1 and segs[0].channel.freq_hz == 144.7e6
    audio, _, depth = v.demod_am(segs[0].iq, segs[0].rate)
    assert depth > 0.08
    assert v.classify(v.to_voice_band(audio, segs[0].rate, deemphasis=False)).kind == v.SPEECH


def test_two_simultaneous_transmissions():
    segs = run(wideband([(200_000, 0.4, fm(speech(1.5)), 18), (-350_000, 0.8, fm(speech(1.5, f0=200)), 25)], 3),
               ChannelBank(145e6, FS, raster(), bw_hz=11000))
    assert sorted(round(s.channel.freq_hz / 1e3) for s in segs) == [144650, 145200]


@pytest.mark.parametrize("name,z", [
    ("static", lambda n: noise(n)),
    ("carrier", lambda n: np.ones(n, complex) + noise(n, 0.02)),
    ("tone", lambda n: fm(np.sin(2 * np.pi * 1000 * np.arange(n) / 24000)) + noise(n, 0.02)),
    ("4fsk", lambda n: fm(np.repeat(RNG.choice([-1, -1 / 3, 1 / 3, 1], n // 5 + 1), 5)[:n], dev=1944) + noise(n, 0.02)),
    ("afsk", lambda n: fm(np.sin(2 * np.pi * np.cumsum(np.repeat(RNG.choice([1200, 2200], n // 20 + 1), 20)[:n]) / 24000)) + noise(n, 0.02)),
])
@pytest.mark.parametrize("mode", ["fm", "am"])
def test_non_speech_is_never_speech(name, z, mode):
    z = z(24000 * 4)
    audio = (v.demod_fm if mode == "fm" else v.demod_am)(z, 24000)[0]
    c = v.classify(v.to_voice_band(audio, 24000, deemphasis=mode == "fm"))
    assert c.kind != v.SPEECH, (name, c)


def test_speech_survives_conditioning_and_noise():
    a = speech(3.0).astype(np.float32)
    voice = v.to_voice_band(a + 0.05 * RNG.normal(size=len(a)).astype(np.float32), 24000, deemphasis=False)
    out = v.normalize(v.denoise(voice))
    assert v.classify(out).kind == v.SPEECH
    assert np.abs(out).max() <= 0.9 and len(out) == len(voice)


def test_elt_sweep_detected_but_not_speech_or_noise():
    r = v.AUDIO_RATE
    t = np.arange(4 * r) / r
    f = 1500 - 1000 * ((t * 3) % 1)
    siren = np.sign(np.sin(2 * np.pi * np.cumsum(f) / r)) + 0.3 * RNG.normal(size=len(t))
    assert v.elt_sweep_score(siren) > 0.6
    assert v.elt_sweep_score(-siren[::-1]) == 0          # upward sweep is not an ELT
    assert v.elt_sweep_score(RNG.normal(size=4 * r)) == 0
    assert v.elt_sweep_score(np.sin(2 * np.pi * 1000 * t)) == 0
    assert v.elt_sweep_score(speech(4, r)) == 0


def test_clock_spurs_measured_on_real_hardware():
    for mhz in (403.1998, 143.9998, 119.9998, 129.5998, 446.4002):
        assert is_clock_spur(mhz * 1e6), mhz
    for mhz in (121.5, 145.5, 156.8, 402.7, 406.025, 446.00625):
        assert not is_clock_spur(mhz * 1e6), mhz


def test_gain_acceptance_rejects_overload():
    n = 200_000
    def raw(rms):
        x = np.clip(np.round(RNG.normal(size=n) * rms * 127.5 + 127.4), 0, 255).astype(np.uint8)
        return x.tobytes()
    assert GainCalibrator.acceptable(raw(0.05))
    assert not GainCalibrator.acceptable(raw(0.5))


def test_periodic_telemetry_is_not_speech():
    """Seen live on 159.1 MHz: a 1.2 kHz beep plus a buzzy burst, repeated every second."""
    n = v.AUDIO_RATE
    t = np.arange(n) / n
    one = np.where(t < 0.12, np.sin(2 * np.pi * 1200 * t), 0) + np.where((t > 0.12) & (t < 0.3), sps.sawtooth(2 * np.pi * 150 * t), 0)
    x = np.tile(one, 12) + 0.01 * RNG.normal(size=12 * n)
    assert v.rhythm_regularity(20 * np.log10(np.convolve(np.abs(x), np.ones(320) / 320, "same")[::320] + 1e-6)) > 0.7
    assert v.classify(x.astype(np.float32)).kind != v.SPEECH
