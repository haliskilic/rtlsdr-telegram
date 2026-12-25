"""Core fixes of 1.1.0: a failing database, silent tools, a missing dongle, muting, clean
shutdown, left-over folders, the start of satellite passes and the daily summary."""
import contextlib
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from rtlsdr_telegram import __version__, i18n
from rtlsdr_telegram import scheduler as sched_mod
from rtlsdr_telegram import storage as storage_mod
from rtlsdr_telegram import telegram as telegram_mod
from rtlsdr_telegram.commands import CommandHandler
from rtlsdr_telegram.dispatcher import Dispatcher
from rtlsdr_telegram.events import Attachment, Category, Event
from rtlsdr_telegram.scheduler import Scheduler
from rtlsdr_telegram.storage import Storage
from rtlsdr_telegram.summary import SummaryReporter
from rtlsdr_telegram.transcription import TranscriptionWorker

LOG = logging.getLogger("core")
REPO = Path(__file__).resolve().parent.parent
PATIENCE_S = 20


def wait_for(cond):
    end = time.monotonic() + PATIENCE_S
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def english():
    i18n.set_language("en")


@pytest.fixture
def store(tmp_path):
    """A real database; `store.full = True` lets every write fail like on a full disk."""
    st = Storage(tmp_path / "t.db")
    st.full, write = False, st._exec

    def _exec(sql, params=()):
        if st.full:
            raise sqlite3.OperationalError("database or disk is full")
        return write(sql, params)
    st._exec = _exec
    return st


def config(tmp_path=None, **sections):
    return types.SimpleNamespace(get=lambda key, default=None: default, data_dir=tmp_path,
                                 section=lambda name: sections.get(name, {}))


class Client:
    """Telegram that only takes notes."""

    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append(text)
        return [len(self.sent)]


class Target:
    """A target that is always due."""

    priority, period_s, dwell_s, event_count, enabled, last_run = 5, 0, 20, 0, True, 0.0
    pass_retry_after = 0.0

    def __init__(self, key, category=Category.TARAMA, cls="opportunistic", window=None):
        self.KEY, self.CATEGORY, self.CLASS, self.window = key, category, cls, window
        self.band_label, self.runs = key, []

    needs_device = check_tools = lambda self: True
    display_name = lambda self: self.KEY                     # noqa: E731
    wants_slot = lambda self, now: True                      # noqa: E731
    next_window = lambda self, now: self.window              # noqa: E731

    def run_slot(self, stop, secs):
        self.runs.append(secs)
        stop.wait(0.01)


def scheduler(store, *targets):
    sdr = types.SimpleNamespace(info=None, on_dead=None, device_present=lambda: True, note_device_ok=lambda: None,
                                lease=lambda owner: contextlib.nullcontext())
    s = Scheduler(config(), sdr, list(targets), LOG, None, store)
    s.error_wait_s = 0.01
    return s


def dispatcher(store):
    d = Dispatcher(config(telegram={"chat_id": 1, "min_interval_s": 0}), store, Client(), LOG)
    d.error_wait_s = 0.01
    return d


def chosen(s, n=12):
    """Keys of the next `n` targets that get the dongle."""
    out = []
    for _ in range(n):
        action = s._choose_action()
        if action is None:
            break
        action[1].last_run = time.time()
        out.append(action[1].KEY)
    return out


# ------------------------------------------------------------------ hourly values
def test_tally_joins_by_its_keep_rule(store, monkeypatch):
    clock = [3600.0 * 1000]
    monkeypatch.setattr(storage_mod, "time", types.SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    for hour in ([(5, "a"), (3, "b"), (4, "c")], [(3.5, "d"), (9, "e")]):
        for value, info in hour:
            for keep in ("min", "max", "sum", "last"):
                store.tally(keep, value, info, keep=keep)
        clock[0] += 3600
    assert store._query("SELECT COUNT(*) AS n FROM tallies")[0]["n"] == 8       # one row per hour and key
    assert store.tallies(0) == {"min": (3, "b"), "max": (9, "e"), "sum": (24.5, "e"), "last": (9, "e")}
    assert store.tallies(3600 * 1000, 3600 * 1001)["min"] == (3, "b")           # first hour only
    assert store.tallies(3600 * 1001 + 5)["min"] == (3.5, "d")                  # second hour only
    store.tally("min", 1)
    clock[0] += 14 * 86400
    store.cleanup(14)
    assert store.tallies(0)["min"] == (1, "")                                   # same age limit as events


def test_tally_never_raises(store):
    for bad in (None, "x", float("nan")):
        store.tally("k", bad)
    store.tally("k", 1, keep="median")
    store.full = True
    store.tally("k", 1)
    store.full = False
    assert store.tallies(0) == {}


def test_old_database_is_upgraded_and_keeps_its_data(tmp_path):
    st = Storage(tmp_path / "old.db")
    st.insert_event(Event("A", Category.ISM))
    st.kv_set("muted_categories", ["ism"])
    st._exec("DROP TABLE IF EXISTS tallies")
    st.close()
    st = Storage(tmp_path / "old.db")
    st.tally("k", 2)
    assert st.tallies(0) == {"k": (2, "")}
    assert st.events_count(0, time.time() + 1) == 1 and st.kv_get("muted_categories") == ["ism"]


# ------------------------------------------------------------- failing database
def test_scheduler_goes_on_after_database_errors(store):
    t = Target("ism")
    s = scheduler(store, t)
    s.start()
    try:
        assert wait_for(lambda: len(t.runs) >= 2)
        store.full = True
        time.sleep(0.1)
        store.full, before = False, len(t.runs)
        assert wait_for(lambda: len(t.runs) >= before + 3)
        assert s._thread.is_alive()
    finally:
        s.stop()


def test_dispatcher_goes_on_and_repeats_nothing(store):
    d = dispatcher(store)
    d.submit(Event("first", Category.ISM))
    store.full = True
    d.start()
    try:
        d.submit(Event("second", Category.ISM))             # must not disturb the target that calls it
        assert wait_for(lambda: d.client.sent)
        time.sleep(0.2)                                     # many attempts to delete the sent row
        assert len(d.client.sent) == 1 and "first" in d.client.sent[0]
        store.full = False
        assert wait_for(lambda: len(d.client.sent) == 2 and store.queue_len() == 0)
        assert "second" in d.client.sent[1] and d._thread.is_alive()
        assert store.events_count(0, time.time() + 1) == 2
    finally:
        d.stop()


def test_transcriber_goes_on_after_a_failed_hand_over():
    got = []

    def submit(ev):
        got.append(ev)
        if len(got) == 1:
            raise sqlite3.OperationalError("disk I/O error")
    w = TranscriptionWorker(types.SimpleNamespace(available=True), types.SimpleNamespace(submit=submit), None, LOG)
    w.start()
    w.submit(Event("a", Category.TARAMA))
    w.submit(Event("b", Category.TARAMA))
    assert wait_for(lambda: len(got) == 2) and w._thread.is_alive()
    w.stop()


def test_same_error_is_logged_once_per_minute(monkeypatch, caplog):
    clock = [0.0]
    monkeypatch.setattr(storage_mod, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    throttle = storage_mod.ErrorThrottle(LOG)
    for clock[0] in range(0, 180, 10):                      # three minutes, one failure every 10 s
        throttle.report("scheduler", sqlite3.OperationalError("database or disk is full"))
    throttle.report("scheduler", sqlite3.OperationalError("disk I/O error"))
    assert [r.levelname for r in caplog.records] == ["ERROR"] * 4
    assert "disk I/O error" in caplog.text and "\n" not in caplog.records[0].getMessage()


def test_failed_commit_is_not_written_later(store):
    class Connection:
        commits = 0

        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            return getattr(self.real, name)

        def commit(self):
            self.commits += 1
            if self.commits == 1:
                raise sqlite3.OperationalError("database or disk is full")
            self.real.commit()
    store._conn = Connection(store._conn)
    with pytest.raises(sqlite3.OperationalError):
        store.queue_push(Event("A", Category.ISM))
    store.kv_set("k", 1)
    assert store.queue_len() == 0       # the caller tries again; a leftover would be a second message


def test_unfinished_runs_are_not_listening_time(store):
    now = time.time()
    store._exec("INSERT INTO target_runs (target, started) VALUES ('ism', ?)", (now - 50000,))      # power cut
    store._exec("INSERT INTO target_runs (target, started, ended, events) VALUES ('ism', ?, ?, 2)", (now - 100, now - 40))
    (target, secs, events), = store.runtime_by_target(now - 86400, now)
    assert (target, round(secs), events) == ("ism", 60, 2)


# ------------------------------------------------------------------ application
@pytest.fixture
def app(tmp_path, store):
    """The application object with a real configuration, but without dongle, tools and network."""
    from rtlsdr_telegram.app import Application
    (tmp_path / "config.yaml").write_text(
        "telegram: {token: '1:x', chat_id: 1}\nstation: {lat: 50, lon: 10}\n"
        "paths: {min_free_disk_pct: 0}\ntranscription: {engine: none}\n")
    a = Application(str(tmp_path / "config.yaml"))
    a.storage, a.client = store, Client()
    a.dispatcher = types.SimpleNamespace(events=[], submit=lambda ev: a.dispatcher.events.append(ev))
    yield a
    a._stop.set()
    for h in list(a.log.handlers):
        a.log.removeHandler(h)
        h.close()
    a.log.propagate = True


def test_dead_thread_ends_the_program_with_an_error_code(app, store):
    stopped = []
    dead = types.SimpleNamespace(_thread=threading.Thread(target=print), stop=lambda: stopped.append(1))
    app.components, app._cleanup = [dead], lambda days: None
    app.start_time -= 3600
    th = threading.Thread(target=app._maintenance_loop, daemon=True)
    th.start()
    th.join(PATIENCE_S)
    assert not th.is_alive() and app.exit_code == 1 and stopped


def test_no_restart_loop_while_the_database_fails(app, store):
    app.components = [types.SimpleNamespace(_thread=threading.Thread(target=print))]
    assert not app._worker_died()       # the program has only just started
    app.start_time -= 3600
    store.full = True
    assert not app._worker_died()
    store.full = False
    assert app._worker_died()


def test_start_waits_until_the_database_works(app, monkeypatch):
    from rtlsdr_telegram import app as app_mod
    attempts = []

    def broken_twice(path):
        attempts.append(path)
        if len(attempts) < 3:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return Storage(path)
    monkeypatch.setattr(app_mod, "Storage", broken_twice)
    app.DB_RETRY_S = 0.01
    app.build()
    assert len(attempts) == 3 and isinstance(app.storage, Storage)


def test_closing_message_comes_last_and_cannot_block(app):
    order, hang = [], threading.Event()

    def send_message(chat, text, *, attempts, timeout, **kw):
        order.append(("message", attempts, timeout))
        hang.wait(60)
    app.client = types.SimpleNamespace(send_message=send_message, close=lambda: None)
    app.components = [types.SimpleNamespace(stop=lambda: order.append("sender")),
                      types.SimpleNamespace(stop=lambda: order.append("scheduler"))]
    app.CLOSING_S, t0 = 0.3, time.monotonic()
    app.shutdown()
    hang.set()
    assert order == ["scheduler", "sender", ("message", 1, 0.3)]
    assert time.monotonic() - t0 < PATIENCE_S


def test_old_folders_in_tmp_are_deleted(app, monkeypatch):
    def folder(base, name, age_h):
        d = base / name
        (d / "getState").mkdir(parents=True)
        (d / "aircraft.json").write_text("{}")
        os.utime(d, (time.time() - age_h * 3600,) * 2)
        return d
    tmp, rec = app.cfg.data_dir / "tmp", app.cfg.recordings_dir
    old, young, kept = folder(tmp, "adsb_a", 30), folder(tmp, "adsb_b", 1), folder(rec, "meteor", 300)
    queued = tmp / "summary.csv"        # may still wait for the network
    queued.write_text("x")
    os.utime(queued, (time.time() - 30 * 3600,) * 2)
    app._cleanup(14)
    assert wait_for(lambda: not old.exists())
    app._tmp_cleaner.join(PATIENCE_S)
    assert young.exists() and queued.exists() and (kept / "aircraft.json").exists()

    # the first run has thousands of folders to delete: nobody waits for it, and it runs only once
    slow, started = threading.Event(), []
    monkeypatch.setattr(shutil, "rmtree", lambda path: started.append(path) or slow.wait(PATIENCE_S))
    folder(tmp, "adsb_c", 30)
    app._cleanup(14)
    assert wait_for(lambda: started)
    app._cleanup(14)
    assert len(started) == 1 and app._tmp_cleaner.is_alive()
    slow.set()


def test_version_is_shown_at_the_start_and_in_the_changelog(app):
    app.cfg.data["telegram"]["startup_message"] = True
    app.sdr = types.SimpleNamespace(probe=lambda: types.SimpleNamespace(present=True, detail="RTL-SDR"))
    app.targets, app.predictor = [], types.SimpleNamespace(available=False)
    app.transcriber = types.SimpleNamespace(available=False)
    app._startup_message()
    assert f"v{__version__}" in app.dispatcher.events[0].body
    newest = re.search(r"^## (\S+)", (REPO / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    assert newest.group(1) == __version__


# ------------------------------------------------------- silent tools, missing dongle
@pytest.fixture
def tool(monkeypatch, tmp_path):
    """Runs a shell line as an external tool. Its clock is 20 times faster than the real one."""
    from rtlsdr_telegram.targets import base
    t0 = time.time()
    monkeypatch.setattr(base, "time", types.SimpleNamespace(time=lambda: t0 + 20 * (time.time() - t0),
                                                            sleep=lambda s: time.sleep(0.02)))
    me = types.SimpleNamespace(KEY="acars", errors=[], captures=[], log=LOG)
    me.log_error = me.errors.append
    me.sdr = types.SimpleNamespace(wait_ready=lambda: None, mark_released=lambda: None, note_capture=me.captures.append)
    me.run = lambda line, secs=600: base.TargetBase.run_tool_lines(me, ["sh", "-c", line], threading.Event(), secs, print)
    return me


def test_late_error_code_is_recorded(tool):
    assert tool.run("sleep 0.5; echo 'bad option' >&2; exit 3") == 3
    assert len(tool.errors) == 1 and "rc=3" in tool.errors[0] and "bad option" in tool.errors[0]
    assert tool.captures == []


def test_lost_samples_are_recorded_and_counted_once_per_run(tool):
    line = "echo 'No data from the SDR for 5 seconds' >&2; "
    assert tool.run(line * 3) == 0
    assert len(tool.errors) == 1 and "no data from the SDR" in tool.errors[0]
    assert tool.captures == [False]     # the SDR manager resets the USB port after the second one in a row


def test_dongle_that_stays_busy_is_recorded(tool, tmp_path):
    tool.run(f"echo x >> {tmp_path}/runs; echo 'usb_claim_interface error -6' >&2; exit 1")
    assert len(tool.errors) == 1 and "usb_claim_interface" in tool.errors[0]


def test_tool_stopped_by_us_is_no_error(tool):
    tool.run("echo x; exec sleep 30", secs=4)
    tool.run("exit 0")
    assert tool.errors == [] and tool.captures == []


def test_missing_dongle_is_reported_once_and_so_is_its_return(store, monkeypatch):
    clock, alerts, plugged = [1e6], [], [False]
    monkeypatch.setattr(sched_mod, "time", types.SimpleNamespace(time=lambda: clock[0]))
    s = scheduler(store, Target("ism"))
    s.sdr.on_dead, s.sdr.device_present = alerts.append, lambda: plugged[0]
    s._stop.set()                       # no real waiting between the steps

    def minutes(n):
        for _ in range(n):
            s._step()
            clock[0] += 60
    minutes(5)
    assert alerts == []
    minutes(60)
    assert alerts == [-1]
    plugged[0] = True
    minutes(3)
    assert alerts == [-1, 0]
    for plugged[0] in (False, True) * 3:        # a short gap, e.g. a USB reset
        minutes(1)
    assert alerts == [-1, 0]


def test_dongle_alert_texts(app):
    for code in (-1, 0, 0, 4, 0):       # the return may be noticed twice: found again, data again
        app._dongle_alert(code)
    assert [ev.summary for ev in app.dispatcher.events] == [
        "Receiver not found", "Receiver works again", "Receiver is not delivering data", "Receiver works again"]


# ---------------------------------------------------------------------- muting
def test_muted_categories_still_listen_for_emergencies(store):
    s = scheduler(store, Target("emergency", Category.ACIL), Target("adsb", Category.HAVACILIK),
                  Target("acars", Category.HAVACILIK), Target("ais", Category.DENIZCILIK),
                  Target("marine_voice", Category.DENIZCILIK))
    s.by_key["emergency"].wants_slot = lambda now: s.by_key["emergency"].last_run == 0
    assert s.mute("aviation") and s.mute("maritime")
    assert set(chosen(s)) == {"emergency", "adsb", "ais"}
    assert dispatcher_mutes(store, s) == {"adsb": True, "squawk 7700": False}


def dispatcher_mutes(store, s):
    d = dispatcher(store)
    d.scheduler = s
    return {"adsb": d._muted(Event("adsb", Category.HAVACILIK, priority=2)),
            "squawk 7700": d._muted(Event("squawk 7700", Category.HAVACILIK, priority=0))}


def test_emergencies_cannot_be_muted(store):
    store.kv_set("muted_categories", ["emergency", "ism"])      # an older version allowed it
    s = scheduler(store, Target("emergency", Category.ACIL))
    assert s.muted == {"ism"} and not s.mute("Acil Durum") and chosen(s, 1) == ["emergency"]
    client = Client()
    cmd = CommandHandler(config(), client, s, store, None, None, LOG, time.time())
    cmd.cmd_mute(["Emergency"], {"chat_id": 1}, 1)
    assert client.sent == ["🚨 Emergencies cannot be muted."] and s.muted == {"ism"}
    cmd.cmd_mute([], {"chat_id": 1}, 1)
    assert "Aviation" in client.sent[1] and "Emergency" not in client.sent[1]
    cmd.cmd_status([], {"chat_id": 1}, 1)
    assert f"v{__version__}" in client.sent[2]


# -------------------------------------------------------------------- shutdown
def test_stop_hands_over_all_recordings(tmp_path):
    busy, got = threading.Event(), []

    def transcribe(path, **kw):
        busy.set()
        time.sleep(1)                   # longer than stop() waits
        return types.SimpleNamespace(text="too late", language="en", status="done")
    w = TranscriptionWorker(types.SimpleNamespace(available=True, transcribe=transcribe),
                            types.SimpleNamespace(submit=lambda ev: got.append((ev.event_type, ev.transcript_status))),
                            None, LOG)
    w.STOP_WAIT_S = 0.1
    w.start()
    for n in range(5):
        ev = Event(f"voice {n}", Category.TARAMA, attachments=[Attachment("voice", "x.ogg")])
        ev.transcript_status = "pending"
        w.submit(ev)
    assert busy.wait(PATIENCE_S)
    w.stop()
    w._thread.join(PATIENCE_S)          # the late text must not send the first one again
    assert got == [(f"voice {n}", "none") for n in range(5)]


def test_single_attempt_does_not_wait(monkeypatch):
    calls, naps = [], []
    c = telegram_mod.TelegramClient("1:x", LOG)

    def _call(method, **kw):
        calls.append(kw["timeout"])
        raise telegram_mod.TelegramError("network error", transient=True)
    c._call = _call
    monkeypatch.setattr(telegram_mod, "time", types.SimpleNamespace(sleep=naps.append))
    with pytest.raises(telegram_mod.TelegramError):
        c.send_message(1, "bye", attempts=1, timeout=5)
    assert calls == [5] and naps == []
    with pytest.raises(telegram_mod.TelegramError):
        c.send_message(1, "event")
    assert calls == [5] + [None] * 4 and naps == [1, 2, 4]


# -------------------------------------------------------------- satellite passes
def test_slot_ends_before_the_next_pass(store):
    now = time.time()
    sat = Target("meteor", Category.UYDU, "pass", window=(now + 100, now + 700))
    gsm = Target("gsm", Category.HUCRESEL)
    gsm.dwell_s = 300
    s = scheduler(store, gsm, sat)
    assert 60 < s._duration_for(gsm, "normal") <= 70                # the dongle is wanted 30 s before the rise
    assert s._duration_for(gsm, "acil") == 300                      # emergencies go first
    sat.pass_retry_after = now + 701                                # this pass is done
    assert s._duration_for(gsm, "normal") == 300
    sat.window, sat.pass_retry_after = (now - 10, now + 700), now + 45      # second attempt within the pass
    assert 35 < s._duration_for(gsm, "boost") <= 45
    sat.window = (now + 5, now + 700)
    sat.pass_retry_after = 0
    assert s._duration_for(gsm, "normal") == s.min_slot_s


def test_pass_slot_lasts_to_the_end_of_the_pass(store):
    now = time.time()
    sat = Target("meteor", Category.UYDU, "pass", window=(now + 30, now + 630))
    s = scheduler(store, sat)
    assert 625 < s._duration_for(sat, "uydu") <= 635


# --------------------------------------------------------------- daily summary
def test_top_events_emergencies_then_one_per_type(store):
    def add(kind, priority, n=1, signal=None):
        for i in range(n):
            store.insert_event(Event(kind, Category.HAVACILIK, summary=f"{kind} {i}", priority=priority, signal_value=signal))
    add("nearby aircraft", 2, 6, signal=-3)
    add("voice", 4)
    add("weather satellite", 5)
    add("EMERGENCY 7700", 0, 2)
    kinds = [r["event_type"] for r in store.top_events(0, time.time() + 1, 5)]
    assert kinds == ["EMERGENCY 7700", "EMERGENCY 7700", "nearby aircraft", "voice", "weather satellite"]


def summary(store, tmp_path):
    sent = []
    r = SummaryReporter(config(tmp_path, summary={"attach_csv": False}), store, types.SimpleNamespace(submit=sent.append),
                        LOG, time.time())
    r.generate_and_send(manual=True)
    return sent[0].body


def test_summary_without_data_is_short(store, tmp_path):
    body = summary(store, tmp_path)
    assert len(body.splitlines()) == 4 and "Uptime" in body
    assert not re.search(r"\b0\b(?!h)", body.split("\n", 2)[2])


def test_summary_content(store, tmp_path):
    now = time.time()
    for hexid in ("abc123", "abc124"):
        store.registry_touch("aircraft", hexid)
    store.tally("adsb_closest_km", 1.42, "T<1 · 2300 ft · 14:05", keep="min")
    for key, value, info, keep in (("pass_total", 8, "", "sum"), ("pass_empty", 6, "", "sum"), ("ais_messages", 0, "", "sum"),
                                   ("pass_best_snr", 9.25, "METEOR-M2 4", "max"), ("voice_rejected", 14, "", "sum")):
        store.tally(key, value, info, keep=keep)
    for target, hours, events in (("adsb", 3.2, 12), ("ais", 2.9, 0), ("gsm", 0.5, 0)):
        store._exec("INSERT INTO target_runs (target, started, ended, events) VALUES (?,?,?,?)",
                    (target, now - 20000, now - 20000 + hours * 3600, events))
    store.kv_set("muted_categories", ["aviation"])
    store.insert_event(Event("ACARS", Category.HAVACILIK, summary="<a href='x'>text</a>"))
    body = summary(store, tmp_path)
    for line in ("Aircraft:</b> 2 — closest 1.4 km (T&lt;1 · 2300 ft · 14:05)",
                 "Satellite passes:</b> 8 · 6 without result · best signal 9.2 dB (METEOR-M2 4)",
                 "adsb 3.2 h (12) · ais 2.9 h (0 messages) · gsm 30 min",
                 "14 recordings without speech dropped", "Muted:</b> Aviation",
                 "&lt;a href='x'&gt;text&lt;/a&gt;"):
        assert line in body, line
    assert "Errors" not in body and "Images" not in body and "vessels" not in body and "Audio" not in body


# ----------------------------------------------------------- release review
def test_full_disk_does_not_stop_the_disk_guard(app, store):
    calls = []
    app._disk_guard = lambda: calls.append("guard")
    store.full = True
    app._cleanup(14)
    assert calls == ["guard"]


def test_queue_survives_a_long_network_outage(store):
    store.queue_push(Event("a", Category.ACIL, priority=0))
    store._exec("UPDATE queue SET attempts=50")
    store.cleanup(14)
    assert store.queue_len() == 1
    store._exec("UPDATE queue SET ts=ts-15*86400")
    store.cleanup(14)
    assert store.queue_len() == 0


def test_event_that_always_fails_is_given_up(store):
    d = Dispatcher(config(), store, Client(), LOG)

    def broken(ev, qid):
        raise ValueError("bad event")
    d._send_event = broken
    ev = Event("a", Category.ISM)
    qid = store.queue_push(ev)
    d._deliver(qid, ev, 19)
    assert store.queue_len() == 1
    d._deliver(qid, ev, 20)
    assert store.queue_len() == 0


def test_stop_while_a_slot_is_being_chosen(store):
    ran = []
    target = types.SimpleNamespace(KEY="ism", dwell_s=30, run_slot=lambda *a: ran.append(a))
    s = Scheduler(config(), None, [], LOG, None, store)
    s.stop()
    s._run_action(("target", target, "normal"))
    s._run_action(("adhoc", sched_mod.AdhocRequest(145.5, "fm", 10, 0)))
    assert ran == [] and store._query("SELECT * FROM target_runs") == []


# ------------------------------------------------------------- tools/deploy.sh
SYSTEM = {      # bash functions in place of the real commands
    "id": "echo 0",
    "sleep": ":",
    "journalctl": 'echo "2026-12-25 10:00:00 INFO    rtlsdr: started"; '
                  '[ "$FAULT" != error ] || echo "2026-12-25 10:00:01 ERROR   rtlsdr: target crashed"',
    "systemctl": '''case "$*" in
        stop*|start*) echo "$1" >> "$CALLS" ;;
        is-active*) [ "$FAULT" != dead ] ;;
        *NRestarts*) if [ "$FAULT" = restart ]; then echo "$EPOCHREALTIME"; else echo 0; fi ;;
    esac''',
}


@pytest.fixture
def machine(tmp_path):
    """Version 1 is installed, version 2 is unpacked next to it."""
    new, inst, calls = tmp_path / "new", tmp_path / "app", tmp_path / "calls"

    def write(folder, files):
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8")
    code = {"rtlsdr_telegram/__init__.py": "", "rtlsdr_telegram/app.py": "", "rtlsdr_telegram/targets/__init__.py": "",
            "rtlsdr_telegram/config.py": (REPO / "rtlsdr_telegram/config.py").read_text(encoding="utf-8"),
            "requirements.txt": ""}
    config_yaml = "telegram: {token: '1:x', chat_id: 1}\nstation: {lat: 50, lon: 10}\n"
    write(new, code | {"run.py": "new", "my.yaml": config_yaml + "sdr: {ppm: 65}\n",
                       "tools/deploy.sh": (REPO / "tools/deploy.sh").read_text(encoding="utf-8")})
    write(inst, code | {"run.py": "old", "config.yaml": config_yaml, "rtlsdr_telegram/deleted.py": "", "logs/app.log": "",
                        "venv/bin/python": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'})
    (inst / "venv/bin/python").chmod(0o755)
    calls.touch()
    st = Storage(inst / "data" / "rtlsdr.db")
    st._exec("INSERT INTO target_runs (target, started, ended) VALUES ('ism', 1, 2)")

    def deploy(*args, fault=""):
        later = time.time() + 1000      # the run of the new version
        st._exec("INSERT INTO target_runs (target, started, ended, reason) VALUES ('ism', ?, ?, ?)",
                 (later, None if fault in ("idle", "pass") else later + 60, "uydu" if fault == "pass" else "normal"))
        env = os.environ | {f"BASH_FUNC_{name}%%": f"() {{ {body}\n}}" for name, body in SYSTEM.items()}
        env |= {"INSTALL_DIR": str(inst), "WATCH_S": "5", "CALLS": str(calls), "FAULT": fault}
        r = subprocess.run(["bash", str(new / "tools/deploy.sh"), *args], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr, calls.read_text().split()
    return types.SimpleNamespace(new=new, inst=inst, deploy=deploy, backup=tmp_path / "app-backup")


def test_deploy_replaces_the_code_and_keeps_the_data(machine):
    rc, out, calls = machine.deploy(str(machine.new / "my.yaml"))
    assert rc == 0 and calls == ["stop", "start"], out
    assert (machine.inst / "run.py").read_text() == "new"
    assert not (machine.inst / "rtlsdr_telegram/deleted.py").exists()
    assert "ppm: 65" in (machine.inst / "config.yaml").read_text() and (machine.inst / "logs/app.log").exists()
    backup, = machine.backup.iterdir()
    assert (backup / "old/rtlsdr_telegram/deleted.py").exists() and "ppm" not in (backup / "config.yaml").read_text()
    assert (backup / "config.yaml").stat().st_mode & 0o777 == 0o600 and backup.stat().st_mode & 0o777 == 0o700
    copy = sqlite3.connect(backup / "rtlsdr.db")
    assert copy.execute("SELECT COUNT(*) FROM target_runs").fetchone()[0] == 2


@pytest.mark.parametrize("fault, reason", [("error", "target crashed"), ("restart", "was restarted"),
                                           ("dead", "does not run"), ("idle", "No target run")])
def test_deploy_goes_back_when_the_new_version_fails(machine, fault, reason):
    rc, out, calls = machine.deploy(str(machine.new / "my.yaml"), fault=fault)
    assert rc == 1 and reason in out and calls == ["stop", "start"] * 2, out
    assert (machine.inst / "run.py").read_text() == "old" and (machine.inst / "rtlsdr_telegram/deleted.py").exists()
    assert "ppm" not in (machine.inst / "config.yaml").read_text()


def test_deploy_during_a_satellite_pass(machine):
    rc, out, calls = machine.deploy(fault="pass")       # longer than the watch, so it has no end yet
    assert rc == 0 and calls == ["stop", "start"], out


def test_deploy_checks_the_new_version_before_the_stop(machine):
    (machine.new / "rtlsdr_telegram/app.py").write_text("import package_that_is_not_installed")
    rc, out, calls = machine.deploy()
    assert rc == 1 and "package_that_is_not_installed" in out and calls == []
    assert (machine.inst / "run.py").read_text() == "old" and not list(machine.backup.iterdir())
