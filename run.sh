#!/bin/bash
# Start the Alter Aeon client. Extra arguments are passed through (e.g. --ui console).
cd "$(dirname "$0")" || exit 1
# The BTSpeak's menus start programs as root. Hand anything created during the
# session back to the folder's owner, so later updates over SSH still work.
if [ "$(id -u)" = 0 ]; then
    trap 'chown -R --reference=. mushz venv config.json aaclient.log 2>/dev/null' EXIT
    # Sound on the BTSpeak goes through the folder owner's PipeWire session
    # (/run/user/1000), which a root process can't find on its own.
    OWNER_UID=$(stat -c %u .)
    RUNDIR=/run/user/$OWNER_UID
    if [ -d "$RUNDIR" ]; then
        export XDG_RUNTIME_DIR="$RUNDIR"
        [ -S "$RUNDIR/pulse/native" ] && export PULSE_SERVER="unix:$RUNDIR/pulse/native"
        OWNER_HOME=$(getent passwd "$OWNER_UID" | cut -d: -f6)
        [ -f "$OWNER_HOME/.config/pulse/cookie" ] && export PULSE_COOKIE="$OWNER_HOME/.config/pulse/cookie"
    fi
fi
if [ -d venv ]; then source venv/bin/activate; fi
python3 -m aaclient.app "$@"
