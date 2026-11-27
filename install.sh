#!/bin/bash
# Set up the Alter Aeon client on a BTSpeak (or any Debian-style Linux).
#
#   ./install.sh [MUSH-Z folder] [sounds folder]
#
# MUSH-Z folder: where you copied MUSH-Z (scripts; sounds can be elsewhere).
#                Default: ./mushz next to this script.
# Sounds folder: where MUSH-Z's worlds/alteraeon/sounds lives, e.g. on the SD card.
#                Default: /media/sdcard/part1/alteraeon-sounds if it exists.
set -e
cd "$(dirname "$0")"
APP="$(pwd)"
MUSHZ="${1:-$APP/mushz}"
SOUNDS="${2:-}"
if [ -z "$SOUNDS" ] && [ -d /media/sdcard/part1 ]; then
    SOUNDS=/media/sdcard/part1/alteraeon-sounds
fi

say() { echo "$*"; }

if [ ! -d "$MUSHZ/lua/mushz" ]; then
    say "No MUSH-Z folder at $MUSHZ, so a fresh copy will be downloaded."
    mkdir -p "$MUSHZ"
fi

say "Creating Python environment."
python3 -m venv --system-site-packages venv
# shellcheck disable=SC1091
source venv/bin/activate
python3 -c "import pygame" 2>/dev/null || pip install -q "pygame>=2.1"
python3 -c "import numpy" 2>/dev/null || pip install -q numpy
python3 -c "import lupa" 2>/dev/null || pip install -q "lupa>=2.0"
python3 -c "from lupa import lua51" || { say "lupa installed but Lua 5.1 is missing."; exit 1; }

if [ ! -f config.json ]; then
    say "Writing config.json."
    python3 - "$MUSHZ" "$SOUNDS" <<'PY'
import json, sys
cfg = {"mushz_dir": sys.argv[1]}
if sys.argv[2]:
    cfg["sounds_dir"] = sys.argv[2]
with open("config.json", "w") as f:
    json.dump(cfg, f, indent=2)
PY
fi
chmod +x run.sh

# Fetch MUSH-Z's scripts and sound pack (or just what's new) straight from the
# Mush-Z server. About 650 MB the first time; run again to resume if interrupted.
if [ ! -d "$MUSHZ/lua/mushz" ] || [ "${SKIP_DOWNLOAD:-0}" != "1" ]; then
    say "Downloading Mush-Z sounds and updates. This can take a while the first time."
    ./run.sh --update || say "Some files didn't download. Run ./run.sh --update to try again."
fi

if python3 -c "import BTSpeak.user_menu" 2>/dev/null; then
    python3 - "$APP/run.sh" <<'PY'
import sys
from pathlib import Path
from BTSpeak import script, user_menu
# The User Menu needs "run <program>". Drop any older Alter Aeon entry
# (earlier installers wrote the bare path, which the menu ignores).
menu = Path(script.getUserDirectory()) / "user.menu"
if menu.exists():
    lines = menu.read_text(encoding="utf-8").splitlines()
    kept = [ln for ln in lines if not ln.startswith("Alter Aeon:")]
    if kept != lines:
        menu.write_text("\n".join(kept) + "\n", encoding="utf-8")
print(user_menu.add_item("Alter Aeon", "run " + sys.argv[1]))
PY
fi
say "Done. Start it from the User Menu, or run $APP/run.sh"
