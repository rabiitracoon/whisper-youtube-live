#!/bin/zsh
set -euo pipefail

PROJECT_ROOT="${0:A:h:h}"
cd "$PROJECT_ROOT"
if [[ ! -x .venv/bin/python ]]; then
  print "가상환경이 없어 설치를 먼저 시작합니다."
  "$PROJECT_ROOT/scripts/install.sh"
fi

# Start through the app bundle so no Terminal window stays open with the app.
APP="$PROJECT_ROOT/Lecture Scribe.app"
LAUNCHER="$APP/Contents/MacOS/LectureScribe"
if [[ ! -x "$LAUNCHER" ]] || ! grep -qF "PROJECT_ROOT=${(q)PROJECT_ROOT}" "$LAUNCHER"; then
  "$PROJECT_ROOT/scripts/make_mac_app.sh" >/dev/null
fi
open "$APP"

# Close the Terminal window this script was opened in. The closer runs in its own
# session, off this window's tty, and waits until this script has exited, so
# Terminal has no running process to ask about.
if [[ "${TERM_PROGRAM:-}" == "Apple_Terminal" ]] && my_tty="$(tty 2>/dev/null)"; then
  .venv/bin/python - "$my_tty" <<'PY'
import subprocess
import sys

script = """
on run argv
  set targetTty to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        if tty of t is targetTty then
          close w
          return
        end if
      end repeat
    end repeat
  end tell
end run
"""
subprocess.Popen(
    ["/bin/sh", "-c", 'sleep 1; exec /usr/bin/osascript -e "$1" "$2"', "closer", script, sys.argv[1]],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
PY
fi
