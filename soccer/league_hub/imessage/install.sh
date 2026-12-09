#!/bin/zsh
# Builds commishbot.swift and runs it in the background (launchd), restarting it if it stops.
#
#   ./install.sh --chat "fantasy prem⚽️" --my-name "Varun Kadikar"   # any commishbot options
#   ./install.sh --uninstall
#
# After the first install, give the program Full Disk Access (see README.md). Rebuilding changes the
# program, so macOS may ask for Full Disk Access again after re-running this.
set -euo pipefail

LABEL="com.leaguehub.commishbot"
DIR="$HOME/Library/Application Support/league-hub-imessage"
BIN="$DIR/commishbot"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/league-hub-commishbot.log"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$PLIST"
  echo "Uninstalled. Remove $BIN from Full Disk Access in System Settings too."
  exit 0
fi
if [[ $# -eq 0 ]]; then
  echo "Usage: $0 --chat NAME --my-name NAME [other commishbot options] | --uninstall" >&2
  exit 2
fi

mkdir -p "$DIR" "$(dirname "$PLIST")" "$(dirname "$LOG")"
swiftc -O "${0:A:h}/commishbot.swift" -o "$BIN" 2> >(grep -v -E "deprecated|^\s*\^|unarchiveObject|^$" >&2 || true)
codesign --force --sign - --identifier "$LABEL" "$BIN"
"$BIN" --self-test > /dev/null

/usr/bin/python3 - "$PLIST" "$LABEL" "$BIN" "$LOG" "$@" <<'EOF'
import plistlib, sys
plist, label, binary, log, *args = sys.argv[1:]
with open(plist, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [binary, *args],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
EOF
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed $BIN, running as: $*"
echo "Log: $LOG"
