#!/bin/zsh
# Build "Lecture Scribe.app" in the project folder. Double-clicking it starts the
# app without a Terminal window; output goes to logs/app.log instead.
set -euo pipefail

PROJECT_ROOT="${0:A:h:h}"
APP="$PROJECT_ROOT/Lecture Scribe.app"
CONTENTS="$APP/Contents"

rm -rf "$APP"
mkdir -p "$CONTENTS/MacOS" "$CONTENTS/Resources"

cat > "$CONTENTS/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Lecture Scribe</string>
  <key>CFBundleDisplayName</key><string>Lecture Scribe</string>
  <key>CFBundleIdentifier</key><string>local.tools.lecture-scribe</string>
  <key>CFBundleExecutable</key><string>LectureScribe</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSDesktopFolderUsageDescription</key><string>Lecture Scribe는 데스크탑에 있는 프로젝트 폴더에서 실행되고 결과를 저장합니다.</string>
</dict>
</plist>
PLIST

# The project path is baked in, so the app keeps working from the Dock or after
# being dragged elsewhere as an alias. Rebuild it if the project folder moves.
cat > "$CONTENTS/MacOS/LectureScribe" <<LAUNCHER
#!/bin/zsh
PROJECT_ROOT=${(q)PROJECT_ROOT}
LAUNCHER
cat >> "$CONTENTS/MacOS/LectureScribe" <<'LAUNCHER'
cd "$PROJECT_ROOT" || exit 1
mkdir -p logs
LOG="$PROJECT_ROOT/logs/app.log"
# Apps opened from Finder get a bare PATH; take the login shell's so node, codex
# and claude are found exactly as when the app was started from Terminal.
login_path="$(/bin/zsh -ilc 'print -r -- "__LS_PATH__$PATH"' 2>/dev/null | grep '^__LS_PATH__' | tail -1)"
if [[ -n "$login_path" ]]; then
  export PATH="${login_path#__LS_PATH__}"
else
  export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
fi
if [[ ! -x .venv/bin/python ]]; then
  /usr/bin/osascript -e 'display alert "Lecture Scribe가 아직 설치되지 않았습니다." message "install.command를 먼저 실행해주세요."' >/dev/null 2>&1
  exit 1
fi
# Without access to the project folder (macOS Privacy > Files and Folders) the
# log cannot be written; say so instead of quitting without a word.
if ! print -r -- "---- $(date '+%Y-%m-%d %H:%M:%S') 시작 ----" >> "$LOG" 2>/dev/null; then
  /usr/bin/osascript -e 'display alert "Lecture Scribe가 프로젝트 폴더에 접근할 수 없습니다." message "시스템 설정 > 개인정보 보호 및 보안 > 파일 및 폴더에서 Lecture Scribe의 데스크탑 폴더 접근을 켜거나, run.command로 실행해주세요."' >/dev/null 2>&1
  exit 1
fi
exec .venv/bin/python app.py >> "$LOG" 2>&1
LAUNCHER
chmod +x "$CONTENTS/MacOS/LectureScribe"

# Best effort: turn the bundled SVG icon into an .icns. The app works without it.
ICON_SVG="$PROJECT_ROOT/lecture_scribe/ui/assets/app-icon.svg"
if [[ -f "$ICON_SVG" ]] && command -v qlmanage >/dev/null && command -v iconutil >/dev/null; then
  WORK="$(mktemp -d)"
  {
    qlmanage -t -s 1024 -o "$WORK" "$ICON_SVG" >/dev/null 2>&1
    BASE="$WORK/app-icon.svg.png"
    ICONSET="$WORK/AppIcon.iconset"
    mkdir -p "$ICONSET"
    for size in 16 32 128 256 512; do
      sips -z $size $size "$BASE" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
      sips -z $((size * 2)) $((size * 2)) "$BASE" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
    done
    iconutil -c icns "$ICONSET" -o "$CONTENTS/Resources/AppIcon.icns"
  } || print "앱 아이콘을 만들지 못했습니다. 기본 아이콘으로 계속합니다."
  rm -rf "$WORK"
fi

# Ad-hoc sign so macOS has a code identity to attach the folder permission to.
codesign --force --deep -s - "$APP" >/dev/null 2>&1 || true

# Ask Finder to pick up the new bundle and icon.
touch "$APP"
print "앱을 만들었습니다: $APP"
