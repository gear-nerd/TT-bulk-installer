#!/bin/bash
# Double-click to install every Toontrack download in one go.
# Shows the plan first and asks before changing anything.
cd "$(dirname "$0")" || exit 1
/usr/bin/python3 ./ttbulk.py "$@"
status=$?
echo
read -n 1 -s -r -p "Press any key to close this window..."
echo
exit $status
