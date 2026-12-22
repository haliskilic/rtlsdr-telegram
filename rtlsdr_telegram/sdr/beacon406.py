"""COSPAS-SARSAT 406 MHz first-generation beacon decoder (C/S T.001).

A burst is 160 ms of bare carrier followed by 112 or 144 bits at 400 bit/s,
biphase-L, phase modulated by +-1.1 rad. The first protected field carries a
BCH(82,61) code, so a decoded burst is proof of a beacon - energy alone is not.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

BIT_RATE = 400
SYNC_NORMAL = "1" * 15 + "000101111"
SYNC_TEST = "1" * 15 + "011010000"
_G1 = 0b1001101101100111100011     # x^21+x^18+x^17+x^15+x^14+x^12+x^11+x^8+x^7+x^6+x^5+x+1


@dataclass
class Beacon:
    hex_id: str
    country: int
    self_test: bool
    long_msg: bool
    user_protocol: bool


def bch1_parity(data61: str) -> str:
    r = int(data61, 2) << 21
    for i in range(81, 20, -1):
        if r >> i & 1:
            r ^= _G1 << (i - 21)
    return format(r, "021b")


def parse_bits(bits: str) -> Beacon | None:
    """bits: from the first bit-sync bit (at least 106 bits)."""
    if len(bits) < 106 or bits[:24] not in (SYNC_NORMAL, SYNC_TEST):
        return None
    pdf = bits[24:85]
    if pdf == "0" * 61 or bch1_parity(pdf) != bits[85:106]:
        return None
    return Beacon(format(int(bits[25:85], 2), "015X"), int(bits[26:36], 2),
                  bits[:24] == SYNC_TEST, bits[24] == "1", bits[25] == "1")


def decode_burst(z: np.ndarray, rate: int) -> Beacon | None:
    """Decode one burst of complex baseband (a little margin on both sides is fine)."""
    p = np.convolve(np.abs(z) ** 2, np.ones(rate // 200) / (rate // 200), mode="same")
    on = np.flatnonzero(p > 0.4 * np.percentile(p, 80))
    if len(on) < rate * 0.35:
        return None
    s = on[0]
    c = z[s + int(rate * 0.02): s + int(rate * 0.14)]      # unmodulated part
    nfft = 1 << 17
    f = np.fft.fftfreq(nfft, 1 / rate)[np.argmax(np.abs(np.fft.fft(c, nfft)))]
    n = np.arange(len(z)) - s - int(rate * 0.02)
    y = z * np.exp(-2j * np.pi * f * n / rate)
    y = y * np.exp(-1j * np.angle(np.sum(y[s + int(rate * 0.02): s + int(rate * 0.14)])))
    q = np.concatenate([[0.0], np.cumsum(y.imag)])         # sin(phase): +-0.89, no wrapping
    spb = rate / BIT_RATE
    start0 = s + 0.15 * rate
    for shift in np.arange(0, 0.02 * rate, spb / 20):
        t = start0 + shift + np.arange(145) * spb
        t = t[t + spb < len(q)]
        a, m, b = (np.round(t).astype(int), np.round(t + spb / 2).astype(int), np.round(t + spb).astype(int))
        soft = (q[m] - q[a]) - (q[b] - q[m])
        for sign in (1, -1):
            bits = "".join("1" if v > 0 else "0" for v in sign * soft)
            for sync in (SYNC_NORMAL, SYNC_TEST):
                i = bits.find(sync, 0, 40)
                if i >= 0:
                    r = parse_bits(bits[i:])
                    if r:
                        return r
    return None
