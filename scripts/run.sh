#!/bin/zsh
set -euo pipefail

PROJECT_ROOT="${0:A:h:h}"
cd "$PROJECT_ROOT"
if [[ ! -x .venv/bin/python ]]; then
  print "가상환경이 없어 설치를 먼저 시작합니다."
  "$PROJECT_ROOT/scripts/install.sh"
fi

# Start the app directly from here rather than through "Lecture Scribe.app":
# Terminal already has access to the Desktop folder, while the app bundle has to
# be granted it separately and fails silently without it. The app runs in its
# own session, so closing this Terminal window below does not stop it.
mkdir -p logs
LOG="$PROJECT_ROOT/logs/app.log"
print -r -- "---- $(date '+%Y-%m-%d %H:%M:%S') 시작 (run.command) ----" >> "$LOG"
.venv/bin/python - "$LOG" <<'PY'
import subprocess
import sys

with open(sys.argv[1], "ab") as log:
    subprocess.Popen(
        [".venv/bin/python", "app.py"],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
PY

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
