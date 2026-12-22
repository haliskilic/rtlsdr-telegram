"""406 MHz beacon decoding, radiosonde detection and transcript filtering."""
from types import SimpleNamespace

import numpy as np

from rtlsdr_telegram.sdr import beacon406 as b
from rtlsdr_telegram.targets.radiosonde import find_carriers
from rtlsdr_telegram.transcription import Transcriber

RNG = np.random.default_rng(3)
R = 24000


def message(test=False, country=271, long_msg=False):
    pdf = ("1" if long_msg else "0") + "1" + format(country, "010b") + format(0x15A5A5A5A5A5, "049b")
    assert len(pdf) == 61
    tail = "0" * (38 if long_msg else 6)
    return (b.SYNC_TEST if test else b.SYNC_NORMAL) + pdf + b.bch1_parity(pdf) + tail, format(int(pdf[1:], 2), "015X")


def burst(bits, snr_db, offset=830.0):
    spb = R // b.BIT_RATE
    ph = np.concatenate([np.zeros(int(0.16 * R))] + [np.r_[np.full(spb // 2, 1.1), np.full(spb // 2, -1.1)] * (1 if c == "1" else -1) for c in bits])
    ph = np.convolve(ph, np.ones(5) / 5, mode="same")
    pad = int(0.1 * R)
    z = np.concatenate([np.zeros(pad), np.exp(1j * (ph + 0.7)), np.zeros(pad)])
    z = z * np.exp(2j * np.pi * offset * np.arange(len(z)) / R)
    n = np.sqrt(10 ** (-snr_db / 10) * R / 3000 / 2)
    return z + n * (RNG.normal(size=len(z)) + 1j * RNG.normal(size=len(z)))


def test_beacon_roundtrip_with_offset_and_noise():
    for test, long_msg, off in ((False, False, 830), (True, False, -1200), (False, True, 0)):
        bits, hid = message(test, long_msg=long_msg)
        r = b.decode_burst(burst(bits, 14, off), R)
        assert r and r.hex_id == hid and r.country == 271 and r.self_test == test and r.long_msg == long_msg


def test_corrupt_or_foreign_bursts_never_alarm():
    bits, _ = message()
    bad = bits[:40] + ("0" if bits[40] == "1" else "1") + bits[41:]
    assert b.decode_burst(burst(bad, 25), R) is None
    for _ in range(5):
        assert b.decode_burst(burst("".join(RNG.choice(["0", "1"], 112)), 25), R) is None
    assert b.decode_burst(RNG.normal(size=R) + 1j * RNG.normal(size=R), R) is None


def test_sonde_detection_ignores_spurs_and_carriers():
    fs, n = 2_400_000, 2_400_000
    t = np.arange(n) / fs
    x = (RNG.normal(size=n) + 1j * RNG.normal(size=n)) * 0.05
    sym = np.repeat(RNG.choice([-1.0, 1.0], n // 500 + 1), 500)[:n]
    x += 0.012 * np.exp(1j * (2 * np.pi * -300e3 * t + 2 * np.pi * 2400 * np.cumsum(sym) / fs))    # 4800 Bd FSK
    x += 0.05 * np.exp(2j * np.pi * 200e3 * t)                                                      # 403.2 = 14 x 28.8
    x += 0.05 * np.exp(2j * np.pi * 500e3 * t)                                                      # bare carrier
    raw = np.empty(2 * n)
    raw[0::2], raw[1::2] = x.real, x.imag
    raw = np.clip(np.round(raw * 127.5 + 127.4), 0, 255).astype(np.uint8).tobytes()
    found = find_carriers(raw, 403.0e6, fs, 10)
    assert len(found) == 1 and abs(found[0][0] - 402.7e6) < 3000


def test_whisper_hallucinations_dropped():
    ok = Transcriber._credible
    assert ok(SimpleNamespace(avg_logprob=-0.4, no_speech_prob=0.1, compression_ratio=1.4))
    assert not ok(SimpleNamespace(avg_logprob=-0.9, no_speech_prob=0.8, compression_ratio=1.4))
    assert not ok(SimpleNamespace(avg_logprob=-0.3, no_speech_prob=0.1, compression_ratio=5.0))
    assert not ok(SimpleNamespace(avg_logprob=-1.6, no_speech_prob=0.2, compression_ratio=1.2))
