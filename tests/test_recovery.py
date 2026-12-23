"""A hung dongle must be noticed and reset; a fixed carrier must not become a balloon."""
import logging
import threading
import types

import pytest

from rtlsdr_telegram.sdr import device
from rtlsdr_telegram.sdr.receiver import Channel, ChannelBank, run_bank
from rtlsdr_telegram.targets.radiosonde import RadiosondeTarget


@pytest.fixture
def sdr(monkeypatch):
    cfg = types.SimpleNamespace(section=lambda n: {}, get=lambda k, d=None: d)
    s = device.SdrManager(cfg, logging.getLogger("t"))
    s.release_gap_s = 0
    s.resets, s.alerts, clock = [], [], [1000.0]
    monkeypatch.setattr(device.time, "time", lambda: clock[0])
    s.usb_reset = lambda: s.resets.append(clock[0]) or True
    s.on_dead = s.alerts.append
    s.clock = clock
    return s


def test_reset_after_two_silent_captures_then_backs_off_and_alerts_once(sdr):
    sdr.note_capture(False)
    assert not sdr.resets
    sdr.note_capture(False)
    assert len(sdr.resets) == 1
    for _ in range(360):                    # one hour, a failing capture every 10 s
        sdr.clock[0] += 10
        sdr.note_capture(False)
    assert 5 <= len(sdr.resets) <= 8 and sdr.alerts == [4]
    sdr.note_capture(True)
    assert sdr.alerts == [4, 0] and sdr._silent == 0


def test_healthy_or_single_glitch_never_resets(sdr):
    for ok in (True, False, True, False, True):
        sdr.note_capture(ok)
    assert not sdr.resets and not sdr.alerts


def test_run_bank_reports_silence_but_not_a_user_stop(sdr, monkeypatch):
    monkeypatch.undo()
    seen = []
    fake = types.SimpleNamespace(wait_ready=lambda: None, mark_released=lambda: None, note_capture=seen.append,
                                 iq_cmd=lambda *a, **k: ["true"])
    bank = ChannelBank(145e6, 960_000, [Channel(145.1e6)], bw_hz=11000)
    with pytest.raises(RuntimeError):
        run_bank(fake, bank, 1, threading.Event(), gain=30, on_segment=print, logger=logging.getLogger("t"))
    assert seen == [False]
    stop = threading.Event()
    stop.set()
    run_bank(fake, bank, 1, stop, gain=30, on_segment=print, logger=logging.getLogger("t"))
    assert seen == [False]


@pytest.mark.parametrize("levels,reported", [([27, 27, 29, 27, 29, 29, 29], 0), ([14, 18, 23, 25, 19], 1), ([14, 20], 0)])
def test_sonde_needs_a_changing_level(monkeypatch, levels, reported):
    import rtlsdr_telegram.targets.radiosonde as r
    clock, reg, out = [1e6], {}, []
    monkeypatch.setattr(r.time, "time", lambda: clock[0])
    st = types.SimpleNamespace(registry_get=lambda k, key: reg.get(key),
                               registry_set_data=lambda k, key, d: reg[key].update(data=dict(d)))
    me = types.SimpleNamespace(st=st, log=logging.getLogger("t"), emit=out.append, make_event=lambda *a, **k: a,
                               registry_touch=lambda k, key, d: reg.setdefault(key, {}).update(last_seen=clock[0]))
    for x in levels:
        RadiosondeTarget._candidate(me, 404.97e6, x, 4100)
        clock[0] += 1700
    assert len(out) == reported
