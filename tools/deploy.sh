#!/usr/bin/env bash
# Updates an installed system to the version this script belongs to. Run it as root on the
# target machine, from an unpacked copy of the new version:
#   sudo bash tools/deploy.sh [new-config.yaml]
# It backs up the database, config.yaml and the running code, replaces the code, restarts the
# service and watches it for 3 minutes. If the service restarts, logs an ERROR or finishes no
# target run, the old code and the old config.yaml come back. data/ and logs/ stay in place;
# the database is not taken back, because the old version can read it, too.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
INSTALL_DIR="$(cd "${INSTALL_DIR:-/opt/rtlsdr-telegram}" && pwd -P)"
BACKUP_DIR="${BACKUP_DIR:-$INSTALL_DIR-backup}"
SERVICE="${SERVICE:-rtlsdr-telegram}"
WATCH_S="${WATCH_S:-180}"
CONFIG="$INSTALL_DIR/config.yaml"
NEW_CONFIG="$(realpath "${1:-$CONFIG}")"
PY="$INSTALL_DIR/venv/bin/python"
ITEMS=(rtlsdr_telegram tools run.py requirements.txt)

say() { echo ">>> $*"; }
fail() { echo "!!! $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "Run this script as root."
[ -f "$CONFIG" ] && [ -x "$PY" ] || fail "No installation in $INSTALL_DIR."
[ "$SRC_DIR" != "$INSTALL_DIR" ] || fail "Run it from the new version, not from the install dir."

# 1) Backup and checks; the old version keeps running
umask 077                              # config.yaml contains the bot token
mkdir -p "$BACKUP_DIR"
B="$(cd "$BACKUP_DIR" && pwd -P)/$(date +%Y%m%d-%H%M%S)"
say "Backup in $B"
mkdir "$B" "$B/old" "$B/new"
trap 'rm -rf "$B"' EXIT                # nothing has changed yet
cd "$SRC_DIR"
cp -r "${ITEMS[@]}" "$B/new/"
chmod -R u=rwX,go=rX "$B/new"
chown -R --reference="$INSTALL_DIR/rtlsdr_telegram" "$B/new"
cd "$INSTALL_DIR"
old=()
for item in "${ITEMS[@]}"; do [ ! -e "$item" ] || old+=("$item"); done
cp -a "${old[@]}" "$B/old/"
install -m 600 "$CONFIG" "$B/config.yaml"

# A missing Python package or a broken configuration has to show up before the service is stopped
DB="$(cd "$B/new" && "$PY" -B - "$CONFIG" "$NEW_CONFIG" "$B/rtlsdr.db" <<'EOF'
import sqlite3, sys
import rtlsdr_telegram.app, rtlsdr_telegram.targets
from rtlsdr_telegram.config import load_config
problems = load_config(sys.argv[2]).validate()
if problems:
    sys.exit("; ".join(problems))
db, copy = load_config(sys.argv[1]).data_dir / "rtlsdr.db", sqlite3.connect(sys.argv[3])
sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=30).backup(copy)
if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
    sys.exit("the database is damaged")
print(db)
EOF
)" || fail "Nothing was changed. Missing packages: $PY -m pip install -r $SRC_DIR/requirements.txt"

# 2) Replace the code; from here on every exit but the last one goes back to the old version
rollback() {
    set +e
    trap '' HUP INT TERM PIPE          # this has to be finished
    say "Going back to the old version"
    systemctl stop "$SERVICE"
    rm -rf "${ITEMS[@]}"
    cp -a "$B"/old/* .
    cat "$B/config.yaml" > "$CONFIG"
    systemctl start "$SERVICE"
    sleep 5
    systemctl is-active --quiet "$SERVICE" || echo "!!! The old version does not run, either: journalctl -u $SERVICE" >&2
    exit 1
}
trap rollback EXIT
trap 'exit 1' HUP INT TERM
say "Replacing the code"
systemctl stop "$SERVICE"
rm -rf "${ITEMS[@]}"                   # whole folders: deleted modules leave nothing behind
mv "$B"/new/* .
[ "$NEW_CONFIG" = "$CONFIG" ] || cat "$NEW_CONFIG" > "$CONFIG"      # keeps owner and mode
sleep 1                                # the last log lines of the old version do not count
started="$(date +%s)"
systemctl start "$SERVICE"
restarts="$(systemctl show -p NRestarts --value "$SERVICE")"

# 3) Watch
say "Watching for $WATCH_S s"
for ((t = 0; t < WATCH_S; t += 5)); do
    sleep 5
    systemctl is-active --quiet "$SERVICE" || fail "The service does not run."
    [ "$(systemctl show -p NRestarts --value "$SERVICE")" = "$restarts" ] || fail "The service was restarted."
    error="$(journalctl -q -o cat -u "$SERVICE" --since "@$started" | grep -m 1 -E ' (ERROR|CRITICAL) |^Traceback' || true)"
    [ -z "$error" ] || fail "Error in the log: $error"
done
# A satellite pass ('uydu') lasts longer than the watch: the one that has begun counts, too
runs="$("$PY" - "$DB" "$started" <<'EOF'
import pathlib, sqlite3, sys
db = sqlite3.connect(f"{pathlib.Path(sys.argv[1]).as_uri()}?mode=ro", uri=True, timeout=30)
print(db.execute("SELECT COUNT(*) FROM target_runs WHERE started >= ? AND (ended IS NOT NULL OR reason = 'uydu')",
                 (float(sys.argv[2]),)).fetchone()[0])
EOF
)"
[ "$runs" -gt 0 ] || fail "No target run was finished."

trap - EXIT HUP INT TERM
rmdir "$B/new"
say "The new version works ($runs target runs). The old one is in $B."
