#!/bin/bash
# Start the Alter Aeon client. Extra arguments are passed through (e.g. --ui console).
cd "$(dirname "$0")" || exit 1
# The BTSpeak's menus start programs as root. Hand anything created during the
# session back to the folder's owner, so later updates over SSH still work.
if [ "$(id -u)" = 0 ]; then
    trap 'chown -R --reference=. mushz venv config.json aaclient.log 2>/dev/null' EXIT
fi
if [ -d venv ]; then source venv/bin/activate; fi
python3 -m aaclient.app "$@"
