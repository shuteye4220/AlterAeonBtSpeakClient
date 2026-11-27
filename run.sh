#!/bin/bash
# Start the Alter Aeon client. Extra arguments are passed through (e.g. --ui console).
cd "$(dirname "$0")" || exit 1
if [ -d venv ]; then source venv/bin/activate; fi
exec python3 -m aaclient.app "$@"
