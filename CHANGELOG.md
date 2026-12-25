# Changelog

## 1.1.0 (2026-12-25)

Reliability
- A failing database (full disk, I/O error) no longer stops the scheduler, the sender or the
  transcription. The error is logged once a minute, and work goes on as soon as the database
  does. Events found in between are kept in memory and sent afterwards.
- If one of these threads dies anyway, the program ends with an error code, so that systemd
  restarts it. While the database fails it waits instead of restarting in a loop.
- Late errors of the external tools are recorded: exit codes after the first seconds, and
  "no data from the SDR".
- A dongle that is missing for more than 5 minutes is reported once, and so is its return.
- A restart no longer loses recordings that wait for their transcript; they are sent without
  text. The closing message comes last and cannot hold up the shutdown.
- Emergency alarms are sent before the database is written, and messages that wait for the
  network are kept for `retention_days`; until now they were dropped after 20 attempts.
- With a full disk the oldest recordings are still pruned, so the program can recover by itself.
- Folders older than 24 hours in `data/tmp` are deleted. There can be thousands of them at first.

Listening and messages
- `sdr.ppm` reaches every tool and the receiver's own spur list; readsb has no such option and
  does not need it. The 406 and 121.5 MHz windows tolerate an uncorrected or drifting beacon.
- AIS: messages were suppressed by a wrong option of AIS-catcher. They arrive now, and the log
  shows their median frequency error and level.
- ADS-B messages and the summary use the closest point of a flight, not the first contact.
- `targets.acars.report_mode: none` only counts ACARS/VDL2 messages for the daily summary.
- Satellite passes without a result are only counted (`report_empty_passes: true` sends them).
- Spectrum: a signal is reported after it was seen in two sweeps, at most one per sweep.
- Voice: long data transmissions on FM are no longer taken for speech.
- Normal slots end in time for the next satellite pass, so its beginning is not missed.
- `/mute` stops neither the emergency target nor the ADS-B and AIS slots, which also look for
  squawk 7500/7600/7700 and AIS-SART. The Emergency category cannot be muted.
- Daily summary: closest aircraft, satellite passes and their results, listening time and events
  per target, muted categories, and at most one notable event per type. Lines without data are
  left out.
- `/status`, the startup message and the log show the version.

Tools
- `tools/deploy.sh` updates an installation: it makes a backup, watches the new version for
  3 minutes and goes back to the old one if it does not work.
- The tests run on GitHub Actions with Python 3.11 and 3.13.
