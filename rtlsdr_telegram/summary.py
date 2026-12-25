"""Daily summary report (feature B, spec section 6).

Sends an automatic summary every day at the configured local time. Content:
event counts per category; number of aircraft and the closest one; satellite
passes; other unique and new devices; recorded audio; listening time and events
per target; muted categories; the most notable events; errors and uptime.
Lines without data are left out. Optional CSV.
"""
from __future__ import annotations

import csv
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .events import Event, Category, Attachment, esc, fmt_duration, PRIO_LOW, CATEGORY_EMOJI, LEGACY_TR_TO_KEY
from .i18n import t


class SummaryReporter:
    def __init__(self, cfg, storage, dispatcher, logger, start_time):
        self.cfg = cfg
        self.st = storage
        self.dispatcher = dispatcher
        self.log = logger
        self.start_time = start_time
        sm = cfg.section("summary")
        self.enabled = bool(sm.get("enabled", True))
        self.time_str = sm.get("time", "09:00")
        self.attach_csv = bool(sm.get("attach_csv", True))
        self.top_n = int(sm.get("top_n", 5))
        try:
            self.tz = ZoneInfo(cfg.get("timezone", "Europe/Istanbul"))
        except Exception:
            self.tz = ZoneInfo("UTC")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        if not self.enabled:
            self.log.info("daily summary disabled")
            return
        self._thread = threading.Thread(target=self._loop, name="summary", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _next_fire(self) -> float:
        try:
            hh, mm = [int(x) for x in self.time_str.split(":")]
        except ValueError:
            hh, mm = 9, 0
        now = datetime.now(self.tz)
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target.timestamp()

    def _loop(self):
        while not self._stop.is_set():
            fire = self._next_fire()
            wait = max(5, fire - time.time())
            self.log.info("next daily summary: %s", datetime.fromtimestamp(fire, self.tz).strftime("%Y-%m-%d %H:%M"))
            if self._stop.wait(wait):
                return
            try:
                self.generate_and_send()
            except Exception as e:
                self.log.exception("daily summary error: %s", e)

    # ------------------------------------------------------------ generation
    @staticmethod
    def _cat_label(raw: str) -> tuple[str, str]:
        key = LEGACY_TR_TO_KEY.get(raw, raw)
        try:
            c = Category(key)
            return CATEGORY_EMOJI.get(c, "•"), c.label
        except ValueError:
            return "•", raw

    def generate_and_send(self, manual: bool = False, reply: dict | None = None):
        now = time.time()
        t0 = now - 86400
        last = self.st.kv_get("last_summary_ts")
        if not manual and last:
            t0 = max(t0, float(last) - 60)
        period_h = (now - t0) / 3600

        total = self.st.events_count(t0, now)
        aircraft = self.st.registry_count("aircraft", t0, now)
        tallies = self.st.tallies(t0)

        lines = [f"📅 <b>{t('sum.title')}</b> — {datetime.now(self.tz).strftime('%Y-%m-%d %H:%M')}",
                 f"<i>{t('sum.period', h=f'{period_h:.0f}')}</i>", ""]
        if total:
            cats = [" ".join((*self._cat_label(cat), str(n))) for cat, n in self.st.count_by("category", t0, now)]
            lines.append(f"📊 <b>{t('sum.total')}:</b> {total} — {' · '.join(cats)}")
        lines += self._facts(t0, now, aircraft, tallies)
        lines += self._listening(t0, now, tallies)
        top = self.st.top_events(t0, now, self.top_n)
        if top:
            lines.append("")
            lines.append(f"<b>{t('sum.top_events', n=len(top))}:</b>")
            for r in top:
                when = datetime.fromtimestamp(r["ts"], tz=timezone.utc).astimezone(self.tz).strftime("%H:%M")
                sig = f" ({esc(r['signal'])})" if r["signal"] else ""
                lines.append(f"  • {when} {esc(r['event_type'])}: {esc((r['summary'] or '')[:70])}{sig}")
        if lines[-1]:
            lines.append("")
        errs = self.st.errors_between(t0, now)
        if errs:
            lines.append(f"⚠️ {t('sum.errors')}: {sum(n for _, n in errs)} ({', '.join(f'{x}:{n}' for x, n in errs[:4])})")
        lines.append(f"⏱️ {t('sum.uptime')}: {self._uptime()}")

        ev = Event(t("evt.summary"), Category.SISTEM, band="—",
                   summary=f"{t('sum.total')}: {total}" + (f" · {t('sum.aircraft')}: {aircraft}" if aircraft else ""),
                   body="\n".join(lines), priority=PRIO_LOW, target="summary")
        ev.silent = True
        if reply:
            ev.reply_to = reply
        if self.attach_csv:
            csv_path = self._write_csv(t0, now)
            if csv_path:
                ev.attachments.append(Attachment("document", csv_path, caption=t("sum.csv_caption"), delete_after=True))
        self.dispatcher.submit(ev)
        self.st.kv_set("last_summary_ts", now)
        self.log.info("daily summary sent (%d events)", total)

    def _facts(self, t0: float, now: float, aircraft: int, tallies: dict) -> list[str]:
        """What was received, one line per subject and only for subjects with data."""
        lines = []
        if aircraft:
            line = f"✈️ <b>{t('sum.aircraft')}:</b> {aircraft}"
            if "adsb_closest_km" in tallies:
                km, info = tallies["adsb_closest_km"]
                line += f" — {t('sum.closest', d=f'{km:.1f}')}" + (f" ({esc(info)})" if info else "")
            lines.append(line)
        passes = tallies.get("pass_total", (0, ""))[0]
        if passes:
            parts = [f"🛰️ <b>{t('sum.passes')}:</b> {passes:.0f}"]
            empty = tallies.get("pass_empty", (0, ""))[0]
            if empty:
                parts.append(t("sum.pass_empty", n=f"{empty:.0f}"))
            if "pass_best_snr" in tallies:
                db, info = tallies["pass_best_snr"]
                parts.append(t("sum.pass_best", db=f"{db:.1f}") + (f" ({esc(info)})" if info else ""))
            lines.append(" · ".join(parts))
        photos = self.st.photos_total(t0, now)
        if photos:
            lines.append(f"🖼️ {t('sum.images')}: {photos}")
        seen = [(t(label), self.st.registry_count(kind, t0, now)) for label, kind in (
            ("sum.u.vessels", "ship"), ("sum.u.ism", "ism_device"),
            ("sum.u.aprs", "aprs_station"), ("sum.u.cells", "gsm_cell"))]
        if any(n for _, n in seen):
            lines.append("📡 " + " · ".join(f"{label}: {n}" for label, n in seen if n))
        new = [(key, self.st.registry_count(kind, t0, now, new_only=True)) for key, kind in (
            ("sum.new_devices", "ism_device"), ("sum.new_cells", "gsm_cell"), ("sum.new_anom", "spectrum_anom"))]
        if any(n for _, n in new):
            lines.append("🆕 " + " · ".join(t(key, n=n) for key, n in new if n))
        audio = []
        audio_s = self.st.audio_total_s(t0, now)
        if audio_s:
            audio.append(f"{t('sum.audio')}: {fmt_duration(audio_s)}")
        rejected = tallies.get("voice_rejected", (0, ""))[0]
        if rejected:
            audio.append(t("sum.rejected", n=f"{rejected:.0f}"))
        if audio:
            lines.append("🎙️ " + " · ".join(audio))
        return lines

    def _listening(self, t0: float, now: float, tallies: dict) -> list[str]:
        """Listening time and events per target, and what is muted."""
        lines, parts = [], []
        for target, secs, events in self.st.runtime_by_target(t0, now):
            notes = [str(events)] if events else []
            if target == "ais" and "ais_messages" in tallies:   # AIS can be received without any event
                notes.append(t("sum.messages", n=f"{tallies['ais_messages'][0]:.0f}"))
            if target == "acars" and "acars_messages" in tallies:
                notes = [t("sum.messages", n=f"{tallies['acars_messages'][0]:.0f}")]
            spent = f"{secs / 3600:.1f} {t('unit.h')}" if secs >= 3600 else f"{secs / 60:.0f} {t('unit.min')}"
            parts.append(f"{esc(target)} {spent}" + (f" ({', '.join(notes)})" if notes else ""))
        if parts:
            lines.append(f"🎧 <b>{t('sum.listening')}:</b> " + " · ".join(parts))
        muted = [self._cat_label(m)[1] for m in self.st.kv_get("muted_categories", []) or []
                 if m != Category.ACIL.value]
        if muted:
            lines.append(f"🔇 <b>{t('sum.muted')}:</b> {', '.join(sorted(muted))}")
        return lines

    def _write_csv(self, t0, t1) -> str | None:
        rows = self.st.events_between(t0, t1)
        if not rows:
            return None
        path = self.cfg.data_dir / "tmp" / f"summary_{datetime.now(self.tz).strftime('%Y%m%d_%H%M')}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["time_utc", "time_local", "category", "event_type", "freq_mhz",
                            "summary", "signal", "lat", "lon", "priority"])
                for r in rows:
                    dt = datetime.fromtimestamp(r["ts"], tz=timezone.utc)
                    w.writerow([dt.strftime("%Y-%m-%d %H:%M:%S"),
                                dt.astimezone(self.tz).strftime("%Y-%m-%d %H:%M:%S"),
                                self._cat_label(r["category"])[1], r["event_type"], r["freq_mhz"] or "",
                                (r["summary"] or "").replace("\n", " "), r["signal"] or "",
                                r["lat"] or "", r["lon"] or "", r["priority"]])
            return str(path)
        except OSError as e:
            self.log.warning("CSV write failed: %s", e)
            return None

    def _uptime(self) -> str:
        s = int(time.time() - self.start_time)
        d, r = divmod(s, 86400)
        h, r = divmod(r, 3600)
        m, _ = divmod(r, 60)
        return (f"{d}d " if d else "") + f"{h}h {m}m"
