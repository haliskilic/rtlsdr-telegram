"""Frequency correction, decoder command lines, and which receptions become a message.

No tool or dongle is needed: commands are captured and signals are synthetic."""
import copy
import json
import logging
import re
import sqlite3
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from scipy import signal as sps

from rtlsdr_telegram import audio, proc
from rtlsdr_telegram.config import DEFAULTS, Config
from rtlsdr_telegram.i18n import set_language
from rtlsdr_telegram.satellites import Pass
from rtlsdr_telegram.sdr import receiver, voicedsp as v
from rtlsdr_telegram.sdr.device import SdrManager
from rtlsdr_telegram.storage import Storage
from rtlsdr_telegram.targets import TARGET_CLASSES, TargetContext, emergency
from rtlsdr_telegram.targets.base import TargetBase

from .test_receiver import RNG, fm, noise, run, wideband

RATE = 24000
STOP = threading.Event()        # never set


class _Store(Storage):
    """Real storage that also records the tallies for the daily summary."""

    def __init__(self, path):
        super().__init__(path)
        self.tallied = []

    def tally(self, key, value, info="", keep="last"):
        self.tallied.append((key, value, info, keep))


@pytest.fixture
def make(tmp_path):
    set_language("en")

    def _make(key, *, ppm=0, **conf):
        """A target on a made-up station; returns it with the list of the events it sends."""
        cfg = Config(copy.deepcopy(DEFAULTS))
        cfg.data["paths"].update(data_dir=str(tmp_path / "data"), recordings_dir=str(tmp_path / "rec"),
                                 log_dir=str(tmp_path / "logs"), min_free_disk_pct=0)
        cfg.data["station"] = {"lat": 50.0, "lon": 10.0}
        cfg.data["audio"]["format"] = "wav"
        cfg.data["sdr"]["ppm"] = ppm
        cfg.data["targets"] = {key: conf}
        cfg.ensure_dirs()
        cfg.which = lambda *names: next(n for n in names if n)
        log = logging.getLogger("signal")
        sdr = SdrManager(cfg, log)
        sdr.release_gap_s = 0
        sdr.bin_rtl_sdr, sdr.bin_rtl_fm, sdr.bin_rtl_power = "rtl_sdr", "rtl_fm", "rtl_power"
        sent = []
        ctx = TargetContext(cfg=cfg, sdr=sdr, storage=_Store(tmp_path / f"{key}.db"), transcriber=None, logger=log,
                            dispatcher=types.SimpleNamespace(submit=sent.append), audio=audio.AudioRecorder(cfg, sdr, log))
        TARGET_CLASSES[key].register_defaults(cfg, key)
        return TARGET_CLASSES[key](key, ctx), sent

    yield _make
    receiver.set_crystal_ppm(0)


@pytest.fixture
def tools(monkeypatch):
    """Replaces the external tools: out / err / rc say what a tool prints and returns, cmd is how it was started."""
    t = types.SimpleNamespace(out={}, err={}, rc={}, cmd={})

    def run_tool_lines(self, cmd, stop_event, duration_s, on_line, *, name="", on_stderr=None, **kw):
        t.cmd[name] = [str(c) for c in cmd]
        for line in t.out.get(name, []):
            on_line(line)
        for line in t.err.get(name, []) if on_stderr else []:
            on_stderr(line)
        return t.rc.get(name, 0)
    monkeypatch.setattr(TargetBase, "run_tool_lines", run_tool_lines)
    return t


# ------------------------------------------------------------ frequency correction
def test_ppm_reaches_every_tool_except_readsb(make, tools, monkeypatch):
    class Readsb:               # the ADS-B target starts it without run_tool_lines
        def __init__(self, cmd, **kw):
            tools.cmd["readsb"] = cmd

        def start(self):
            raise OSError("not installed")
    monkeypatch.setattr(proc, "ManagedProcess", Readsb)
    for key in ("acars", "ais", "ism", "gsm", "adsb"):
        make(key, ppm=65)[0].run_slot(STOP, 1)
    meteor = make("meteor", ppm=65)[0]
    meteor._run_pass(_pass(100), {"name": "METEOR", "freq_mhz": 137.9}, STOP, 60)
    tools.cmd.update(rtl_sdr=meteor.sdr.iq_cmd(145_000_000, 960_000), rtl_fm=meteor.sdr.rtl_fm_cmd(145_000_000),
                     rtl_power=meteor.sdr.power_scan(144_000_000, 146_000_000, 25_000).cmd)
    for tool, option in {"acarsdec": "-p", "dumpvdl2": "--correction", "AIS-catcher": "-p", "rtl_433": "-p",
                         "grgsm-GSM900": "-p", "satdump": "--ppm_correction",
                         "rtl_sdr": "-p", "rtl_fm": "-p", "rtl_power": "-p"}.items():
        cmd = tools.cmd[tool]
        assert cmd[cmd.index(option) + 1] == "65", cmd
    # readsb has no such option: it would print an error and exit
    assert not {"--ppm", "65"} & set(tools.cmd["readsb"])


def test_receiver_lines_move_with_the_correction(make):
    lines = (144.0094e6, 432.0281e6, 403.2262e6)
    make("ism")
    assert not any(receiver.is_clock_spur(f, 600) for f in lines)
    make("ism", ppm=65)
    assert all(receiver.is_clock_spur(f, 600) for f in lines) and not receiver.is_clock_spur(144.0e6, 600)


def test_406_watch_has_a_margin_on_both_sides(make, monkeypatch):
    seen = []
    monkeypatch.setattr(emergency, "run_bank", lambda sdr, bank, *a, **k: seen.extend(c.freq_hz for c in bank.channels))
    make("emergency", watch_121_5=False)[0].run_slot(STOP, 1)
    assert min(seen) < 405.98e6 and max(seen) > 406.12e6


def test_elt_50_ppm_off_frequency_raises_the_alarm(make, monkeypatch):
    t = np.arange(int(3.6 * RATE)) / RATE
    siren = np.sign(np.sin(2 * np.pi * np.cumsum(1500 - 1000 * ((t * 3) % 1)) / RATE))
    raw = wideband([(-150_000 + 121.5e6 * 50e-6, 0.3, 1 + 0.8 * siren, 15)], 4.2)

    def run_bank(sdr, bank, *a, on_segment, **k):
        for s in run(raw, bank):
            on_segment(s)
        return {}
    monkeypatch.setattr(audio, "run_bank", run_bank)
    tgt, sent = make("emergency", watch_406=False)
    tgt.run_slot(STOP, 10)
    assert [(e.freq_mhz, e.priority) for e in sent] == [(121.5, 0)]


# ------------------------------------------------------------ AIS
def test_ais_messages_arrive_are_counted_and_measured(make, tools, caplog):
    def ship(ppm, power):
        return json.dumps({"class": "AIS", "device": "AIS-catcher", "channel": "A", "signalpower": power, "ppm": ppm,
                           "type": 1, "mmsi": 271000001, "lat": 50.01, "lon": 10.0, "shipname": "TEST"})
    tgt, sent = make("ais")
    tools.out["AIS-catcher"] = [ship(1.0, -30.5), ship(2.5, -20.5), ship(9.0, -10.5), ship(None, None)]
    with caplog.at_level(logging.INFO):
        tgt.run_slot(STOP, 1)
    cmd = tools.cmd["AIS-catcher"]
    assert cmd[cmd.index("-M") + 1] == "D"
    assert "-q" not in cmd              # "-q" is "-o 0": nothing is printed any more
    assert len(sent) == 2               # nearby vessel and slot summary
    assert [r.getMessage() for r in caplog.records] == \
        ["4 messages, median frequency error +2.5 ppm, median power -20.5 dB"]
    tools.out.clear()
    tgt.run_slot(STOP, 1)
    assert tgt.st.tallied == [("ais_messages", 4, "", "sum"), ("ais_messages", 0, "", "sum")]


# ------------------------------------------------------------ spectrum
def _sweep(tgt, *signals):
    """One sweep of 150-155 MHz with (bin, dB above the noise) signals; returns the number of messages."""
    vals = RNG.normal(-60, 0.3, 200)
    for i, db in signals:
        vals[i] += db
    return tgt._analyze(150.0, 155.0, [(150e6, 25e3, list(vals))], int(tgt.conf["max_anomalies_per_slot"]))


def test_new_signal_is_reported_after_the_second_sweep(make):
    tgt, sent = make("spectrum", waterfall=False)
    assert [_sweep(tgt) for _ in range(4)] == [0] * 4
    # the peak may move by a bin; the third sweep falls into repeat_min
    assert [_sweep(tgt, (i, 30)) for i in (100, 101, 101)] == [0, 1, 0]
    assert [round(e.freq_mhz, 3) for e in sent] == [152.525]


def test_one_message_per_sweep_and_a_known_signal_does_not_hide_another(make):
    tgt, sent = make("spectrum", waterfall=False)
    for _ in range(4):
        _sweep(tgt)
    assert [_sweep(tgt, (60, 30), (120, 25)) for _ in range(4)] == [0, 1, 1, 0]
    assert [round(e.freq_mhz, 3) for e in sent] == [151.5, 153.0]


def test_baseline_of_another_format_or_ppm_is_learned_again(make):
    tgt, _ = make("spectrum", waterfall=False)
    for _ in range(4):
        _sweep(tgt)
    path = tgt._baseline_path("spectrum_baseline_150_155")
    with np.load(path) as z:
        assert len(z["freqs"]) == 200 and int(z["ppm"]) == 0        # every frequency once
    tgt.sdr.ppm = 1
    assert tgt._load_baseline(path.stem)[1] == 4
    tgt.sdr.ppm = 65
    assert tgt._load_baseline(path.stem) == ({}, 0)
    aside = path.with_name(path.name + ".eski")
    assert aside.exists() and not path.exists()
    aside.unlink()
    tgt.sdr.ppm = 0
    np.savez(path, freqs=[150.0, 150.0], vals=[-60.0, -50.0], scans=9)      # an earlier release
    assert tgt._load_baseline(path.stem) == ({}, 0)
    assert aside.exists() and not path.exists()


# ------------------------------------------------------------ voice
def _telemetry(sec):
    """Bursts of data noise of irregular length, about every ninth of them a buzz with a gliding pitch."""
    rng = np.random.default_rng(3)
    n = int(sec * RATE)
    data = sps.lfilter(*sps.iirpeak(1200, 4, fs=RATE), rng.normal(size=n))
    x, i, k = 0.3 * data / np.std(data), 0, 0
    while i < n:
        m = min(int(rng.uniform(0.2, 0.5) * RATE), n - i)
        if k % 9 == 4:
            m = m * 3 // 4
            x[i:i + m] = sps.sawtooth(2 * np.pi * np.cumsum(150 * np.linspace(1.15, 0.85, m)) / RATE)
        gap = int(rng.uniform(0.05, 0.5) * RATE)
        x[i + m:i + m + gap] = 0
        i, k = i + m + gap, k + 1
    return np.clip(x, -1, 1)


def _received(sound, secs):
    z = fm(sound) + noise(len(sound), 0.01)
    return receiver.RawSegment(receiver.Channel(159.1e6), 0.0, RATE, z.astype(np.complex64), 20.0, 22.0, secs)


def test_long_fm_data_with_a_little_pitch_is_not_speech(make):
    rec = make("marine_voice")[0].audio
    sound = _telemetry(12)
    voice = v.to_voice_band(sound.astype(np.float32), RATE, deemphasis=True)
    c = v.classify(voice)
    assert c.kind == v.SPEECH and 0.08 <= c.voiced < 0.15, c        # what the old limit let through
    assert v.classify(voice, fm=True).rule == "pitch"
    assert rec._process(_received(sound, 12), time.time(), False, "speech", 0.8, 0.5, "t") is None
    # short pieces and AM keep the old limit
    assert v.classify(voice[: 7 * v.AUDIO_RATE], fm=True).rule == ""


def test_dropped_sound_leaves_its_measures_and_a_count(make, monkeypatch, caplog):
    t = np.arange(RATE) / RATE
    beep = np.where(t < 0.12, np.sin(2 * np.pi * 1200 * t), 0) + np.where((t > 0.12) & (t < 0.3), sps.sawtooth(2 * np.pi * 150 * t), 0)
    stop = threading.Event()

    def run_bank(*a, on_segment, **k):
        stop.set()
        on_segment(_received(np.tile(beep, 5), 5))
        return {}
    monkeypatch.setattr(audio, "run_bank", run_bank)
    tgt, sent = make("marine_voice", scan_ranges=[], channels=[159.1])
    with caplog.at_level(logging.INFO):
        tgt.run_slot(stop, 30)
    assert sent == [] and tgt.st.tallied == [("voice_rejected", 1, "", "sum")]
    assert re.search(r"159\.1000 MHz: .* dropped \(not speech: \w+, score 0\.\d\d\): rule [a-z+ ]*rhythm.*, pitch \d.*, "
                     r"level \d.*, flatness \d.*, rhythm \d.*, offset [+-]\d+ Hz", caplog.text)


@pytest.mark.parametrize("opened_s,ends_s", [(0, 10), (5, 30)])
def test_only_a_transmission_that_began_in_the_window_extends_it(monkeypatch, opened_s, ends_s):
    clock = [0.0]

    class Stream:
        dropped, stderr = 0, b""

        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def read(self, timeout):
            clock[0] += 0.5
            return bytes(8)
    monkeypatch.setattr(receiver, "IQStream", Stream)
    monkeypatch.setattr(receiver, "time", types.SimpleNamespace(time=lambda: clock[0]))
    nothing = lambda *a, **k: []
    bank = types.SimpleNamespace(center=145e6, fs=960_000, block_bytes=8, hop_s=0.015, feed=nothing, flush=nothing, take=nothing,
                                 open={3: types.SimpleNamespace(start=int(opened_s / 0.015))})
    sdr = types.SimpleNamespace(wait_ready=nothing, mark_released=nothing, note_capture=nothing, iq_cmd=nothing)
    receiver.run_bank(sdr, bank, 10, STOP, gain=30, on_segment=nothing, logger=None)
    assert clock[0] == ends_s


# ------------------------------------------------------------ satellite passes
def _pass(seconds_left, name="METEOR"):
    now = datetime.now(timezone.utc)
    return Pass(name, now - timedelta(seconds=30), now, now + timedelta(seconds=seconds_left), 45.0)


def _meteor(make, tools, **conf):
    tools.err["satdump"] = [f"\x1b[32m(I) Progress -nan%, SNR : 0.000000dB, Peak SNR: {snr}dB\x1b[m"
                            for snr in ("0.000000", "4.180000", "1.500000")]
    tgt, sent = make("meteor", **conf)
    tgt._pending = (_pass(60), {"name": "METEOR", "freq_mhz": 137.9})
    return tgt, sent


def _iss(make, tools, **conf):
    tgt, sent = make("iss", **conf)
    tgt._pending = _pass(60)
    tgt.audio.record_window = lambda *a, **k: []
    return tgt, sent


@pytest.mark.parametrize("build", [_meteor, _iss])
def test_pass_without_a_result_is_counted_but_not_sent(make, tools, build):
    tgt, sent = build(make, tools)
    tgt.run_slot(STOP, 0)               # listened to the end
    assert sent == []
    assert tgt.st.tallied[:2] == [("pass_total", 1, "", "sum"), ("pass_empty", 1, "", "sum")]
    assert tgt.st.tallied[2:] == ([("pass_best_snr", 4.2, "METEOR", "max")] if build is _meteor else [])
    tgt, sent = build(make, tools, report_empty_passes=True)
    tgt.run_slot(STOP, 0)
    assert len(sent) == 1


@pytest.mark.parametrize("build,rc,secs,text", [
    (_meteor, 0, 60, "SatDump could not run"),      # returns at once although 60 s are left
    (_meteor, -6, 0, "exit code -6"),               # crashes at the end
    (_iss, 0, 60, "not monitored"),
])
def test_failed_receiver_is_still_reported(make, tools, build, rc, secs, text):
    tgt, sent = build(make, tools)
    tools.rc["satdump"] = rc
    tgt.run_slot(STOP, secs)
    assert len(sent) == 1 and text in sent[0].summary + sent[0].body


def test_iss_signal_is_the_best_of_the_pass(make, tools):
    tgt, sent = _iss(make, tools)
    segs = [audio.Segment("x.wav", datetime.now(timezone.utc), 5.0, snr, snr + 2, 145_800_000, final_path="x.wav") for snr in (11.0, 14.0)]
    tgt.audio.record_window = lambda *a, **k: segs
    tgt.run_slot(STOP, 60)
    assert len(sent) == 2
    assert tgt.st.tallied == [("pass_total", 1, "", "sum"), ("pass_best_snr", 14.0, "ISS", "max")]


# ------------------------------------------------------------ ADS-B
def _fly(tgt, slot, *points, **more):
    """Poll aircraft.json once per (km, ft) point."""
    f = tgt.cfg.data_dir / "aircraft.json"
    for km, ft in points:
        f.write_text(json.dumps({"aircraft": [{"hex": "abc123", "flight": "TST123  ", "messages": 50, "seen": 0.1, "seen_pos": 0.1,
                                               "lat": 50 + km / 111.195, "lon": 10.0, "alt_baro": ft, "rssi": -9.0, **more}]}))
        tgt._poll(f, slot)


def test_nearby_aircraft_is_sent_once_with_its_closest_approach(make):
    tgt, sent = make("adsb")
    slot = {}
    _fly(tgt, slot, (7.8, 2900), (3.9, 2500), (1.1, 2100))
    assert sent == []                   # still coming closer
    _fly(tgt, slot, (9.6, 2600), (9.9, 2700))
    assert len(sent) == 1
    assert "1.1 km" in sent[0].summary and "2100 ft" in sent[0].body and "1.1 km" in sent[0].location_text
    tgt._finish_slot(slot, None, 90)
    assert len(sent) == 2               # only the summary is added
    assert "1.1 km" in sent[1].summary and re.search(r"TST123 +2100 ft +1\.1 km", sent[1].body)
    (key, km, info, keep), = tgt.st.tallied
    assert (key, km, keep) == ("adsb_closest_km", 1.1, "min") and re.fullmatch(r"TST123 · 2100 ft · \d\d:\d\d", info)


def test_aircraft_still_approaching_at_the_end_of_the_slot(make):
    tgt, sent = make("adsb")
    slot = {}
    _fly(tgt, slot, (7.8, 2900), (3.9, 2500))
    tgt._finish_slot(slot, None, 90)
    assert ["3.9 km" in e.summary for e in sent] == [True, True]


def test_only_emergency_squawks_when_aircraft_reports_are_off(make):
    tgt, sent = make("adsb", report_mode="none", report_nearby_km=0)
    slot = {}
    _fly(tgt, slot, (7.8, 2900), (1.1, 2100), (9.6, 2600))
    tgt._finish_slot(slot, None, 90)
    assert sent == [] and tgt.st.tallied[0][:2] == ("adsb_closest_km", 1.1)
    _fly(tgt, slot, (9.8, 2600), squawk="7700")
    assert [e.priority for e in sent] == [0]        # at once, not at the end of the slot


@pytest.mark.parametrize("key", ["adsb", "ais"])
def test_emergency_is_sent_although_the_database_cannot_be_written(make, key):
    tgt, sent = make(key, report_mode="none", report_nearby_km=0)

    def full(*a, **kw):
        raise sqlite3.OperationalError("database or disk is full")
    works, tgt.st._exec = tgt.st._exec, full
    tgt._slot, tgt._messages, tgt._quality = {}, 0, {}
    line = json.dumps({"mmsi": 970123456, "lat": 50.1, "lon": 10.0})

    def receive():
        if key == "adsb":
            _fly(tgt, tgt._slot, (40, 30000), squawk="7700")
        else:
            tgt._on_json(line)
    with pytest.raises(sqlite3.Error):
        receive()
    assert [e.priority for e in sent] == [0]
    # nothing half-written may count as "already reported" later, and a normal slot reports once
    tgt.st._exec = works
    assert tgt.st.registry_get("adsb_emerg" if key == "adsb" else "ais_sart",
                               "abc123-7700" if key == "adsb" else "970123456") is None
    tgt._slot = {}
    for _ in range(3):
        receive()
    assert len(sent) == 2


def test_failed_registry_commit_is_rolled_back(make):
    tgt, _ = make("adsb")
    real = tgt.st._conn

    class Conn:
        def __getattr__(self, name):
            return getattr(real, name)

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")
    tgt.st._conn = Conn()
    with pytest.raises(sqlite3.Error):
        tgt.registry_touch("aircraft", "abc123")
    tgt.st._conn = real
    tgt.st.kv_set("x", 1)
    assert tgt.registry_touch("aircraft", "abc123")[0] is True      # still new


def _readsb(tgt, tmp_path, script):
    """A stand-in for readsb: like the real one it creates a folder of its own in the JSON folder."""
    exe = tmp_path / "readsb"
    exe.write_text('#!/bin/sh\nwhile [ "$1" != --write-json ]; do shift; done\nmkdir "$2/getState"\n' + script)
    exe.chmod(0o755)
    tgt.cfg.which = lambda *names: str(exe)


@pytest.mark.parametrize("script,error", [
    ("exec sleep 30", None),
    ("echo 'unknown option' >&2; exit 1", "readsb exited early (rc=1): unknown option"),
    ("exit 0", "readsb exited early (rc=0): "),
    (None, "readsb failed to start: "),
])
def test_readsb_leaves_no_folder_and_never_dies_unnoticed(make, tmp_path, script, error):
    tgt, _ = make("adsb")
    if script:
        _readsb(tgt, tmp_path, script)
    else:
        tgt.cfg.which = lambda *names: str(tmp_path / "missing" / "readsb")
    tgt.run_slot(STOP, 1.5 if script == "exec sleep 30" else 20)
    errors = [r["message"] for r in tgt.st._query("SELECT message FROM errors")]
    assert len(errors) == (1 if error else 0) and all(m.startswith(error) for m in errors), errors
    assert list((tgt.cfg.data_dir / "tmp").iterdir()) == []


# ------------------------------------------------------------ GSM
def test_gsm_cell_that_changes_its_channel_is_reported_every_time(make):
    tgt, sent = make("gsm")
    for arfcn in (975, 980, 985, 985):
        tgt._on_line(f"ARFCN: {arfcn:4d}, Freq: 925.2M, CID: 12345, LAC: 6789, MCC: 286, MNC:   1, Pwr: -45")
    assert len(sent) == 3


# ------------------------------------------------------------ text from the air
EVIL = '</code><a href="https://example.org">A & B</a>'
ACARS = json.dumps({"tail": EVIL, "flight": EVIL, "label": EVIL, "msgno": EVIL, "text": EVIL})
VDL2 = json.dumps({"vdl2": {"avlc": {"src": {"addr": EVIL}, "acars": {"reg": EVIL, "flight": EVIL, "msg_text": EVIL}}}})
SHIP = {"mmsi": 271000001, "shipname": EVIL, "callsign": EVIL, "destination": EVIL, "status_text": EVIL, "lat": 50.01, "lon": 10.0}


@pytest.mark.parametrize("key,conf,out,events", [
    ("acars", {"max_events_per_slot": 1}, {"acarsdec": [ACARS] * 2, "dumpvdl2": [VDL2] * 2}, 4),        # each + overflow
    ("ais", {}, {"AIS-catcher": [json.dumps(SHIP)]}, 2),                                                # nearby + summary
    ("aprs", {}, {"aprs": [f"APRS: N0CALL>APRS:>{EVIL}"]}, 1),
    ("ism", {}, {"rtl_433": [json.dumps({"model": EVIL, "id": EVIL, "channel": EVIL, "humidity": EVIL})]}, 1),
    ("ism", {"individual_max": 0}, {"rtl_433": [json.dumps({"model": EVIL, "id": 1})]}, 1),             # as one summary
    ("inmarsat", {"active": True, "decoder_cmd": "x", "auto_skip_if_no_signal": False}, {"inmarsat": [EVIL]}, 1),
])
def test_text_from_the_air_cannot_add_markup(make, tools, key, conf, out, events):
    tgt, sent = make(key, **conf)
    tools.out.update(out)
    tgt.run_slot(STOP, 1)
    assert len(sent) == events
    for ev in sent:
        assert "&lt;a href" in ev.body and "<a " not in ev.body, ev.body
        assert "&lt;" not in ev.summary                 # the header escapes the summary itself


def test_aircraft_iss_and_sonde_text_cannot_add_markup(make, tools, tmp_path):
    tgt, sent = make("adsb")
    slot = {}
    _fly(tgt, slot, (3.0, 2000), flight=EVIL, squawk="7700")
    tgt._finish_slot(slot, None, 90)
    iss, packets = make("iss")
    tools.out["iss-aprs"] = [f"APRS: NA1SS>APRS:>{EVIL}"]
    iss._run_aprs(STOP, 1, None)
    sonde, launches = make("radiosonde")
    log = tmp_path / "x_sonde.log"
    log.write_text("serial,lat,lon,alt,vel_v\n" + EVIL.replace('"', "") + ",50.1,10.1,900,5\n")
    sonde._process_sonde_log(log)
    assert (len(sent), len(packets), len(launches)) == (3, 1, 1)
    for ev in sent + packets + launches:
        assert "&lt;a href" in ev.body and "<a " not in ev.body, ev.body


def test_acars_can_be_left_to_the_daily_summary(make):
    tgt, sent = make("acars", report_mode="none")
    tgt._on_acars_line(json.dumps({"tail": "TC-ABC", "flight": "XX1", "text": "HELLO"}))
    tgt._on_vdl2_line(json.dumps({"vdl2": {"avlc": {"src": {"addr": "ABC123"}}}}))
    tgt._flush_overflow("ACARS")
    assert not sent
    assert tgt.st.tallied == [("acars_messages", 1, "", "sum")] * 2

    tgt, sent = make("acars")
    tgt._on_acars_line(json.dumps({"tail": "TC-ABC", "text": "HELLO"}))
    assert len(sent) == 1
