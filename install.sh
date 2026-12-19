#!/bin/bash
# Installs speaker-twin: this PC as a playback device in the WiiM Home app (systemd service + Avahi record).
#   ./install.sh                    install / update (asks for sudo for /etc)
#   ./install.sh --name "Office"    device name shown in the app (default: the installed one, else host name)
#   ./install.sh --source <IP>      WiiM device to fetch missing answers from (default: the template device)
#   ./install.sh --check            only check, change nothing
#   ./install.sh --remove           remove service and Avahi record (this folder stays)
# Requires: templates/ from ./fetch-templates.sh <IP-of-your-WiiM>. See README.md.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
DIR="$(cd "$(dirname "$0")" && pwd)"
USR="$(id -un)"; UIDN="$(id -u)"; GRP="$(id -gn)"
UNIT=/etc/systemd/system/speaker-twin.service
AVAHI=/etc/avahi/services/speaker-twin.service
# default name: the one already installed, else the host name
NAME=""
[ -f "$UNIT" ] && NAME="$(sed -n 's/^Environment="SPEAKER_TWIN_NAME=\(.*\)"$/\1/p' "$UNIT" | head -1)" || true
NAME="${NAME:-$(uname -n)}"; MODE=install
SOURCE=""
[ -f "$UNIT" ] && SOURCE="$(sed -n 's/^Environment="SPEAKER_TWIN_SOURCE=\(.*\)"$/\1/p' "$UNIT" | head -1)" || true
while [ $# -gt 0 ]; do
  case "$1" in
    --name) [ $# -ge 2 ] || { echo "--name needs a value" >&2; exit 2; }; NAME="$2"; shift 2 ;;
    --source) [ $# -ge 2 ] || { echo "--source needs a value" >&2; exit 2; }; SOURCE="$2"; shift 2 ;;
    --check) MODE=check; shift ;;
    --remove) MODE=remove; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ "$USR" != root ] || { echo "Run as your normal user (sudo is only asked for /etc)." >&2; exit 1; }

check() {
  local ok=0 ip=""
  [[ "$DIR" =~ ^[A-Za-z0-9._/+-]+$ ]] || { echo "unsupported folder path: $DIR" >&2; return 1; }
  ip="$(SPEAKER_TWIN_SOURCE="$SOURCE" python3 -I "$DIR/speaker_twin.py" --info 2>/dev/null | sed -n 's/^IP=\([0-9.]*\)$/\1/p')" || true
  chk() { if eval "$2" >/dev/null 2>&1; then echo "  ✓ $1"; else echo "  ✗ $1"; ok=1; fi; }
  echo "Check:"
  chk "mpv installed"                  "command -v mpv"
  chk "avahi-daemon running"           "systemctl is-active avahi-daemon"
  chk "PipeWire running for $USR"      "[ -S /run/user/$UIDN/pipewire-0 ]"
  chk "templates present"              "[ -f '$DIR/templates/getStatusEx.json' ] && [ -f '$DIR/templates/description.xml' ]"
  chk "service installed + active"     "systemctl is-active speaker-twin"
  chk "service enabled at boot"        "systemctl is-enabled speaker-twin"
  chk "Avahi record"                   "[ -f '$AVAHI' ]"
  chk "UPnP answers (${ip:-?}:59152)"   "[ -n '$ip' ] && curl -sf --max-time 3 http://$ip:59152/description.xml"
  chk "HTTPS API answers (${ip:-?}:443)" "[ -n '$ip' ] && curl -skf --max-time 3 'https://$ip/httpapi.asp?command=getStatusEx'"
  return $ok
}

case "$MODE" in
check) check; exit $? ;;
remove)
  sudo systemctl disable --now speaker-twin 2>/dev/null || true
  sudo rm -f "$UNIT" "$AVAHI"; sudo systemctl daemon-reload
  echo "Removed: service and Avahi record. $DIR (templates, state) stays — delete it yourself if you like."
  exit 0 ;;
esac

for c in mpv python3 openssl avahi-daemon curl; do
  command -v "$c" >/dev/null || { echo "$c missing — see README.md (Requirements)" >&2; exit 1; }
done
[ -f "$DIR/templates/getStatusEx.json" ] || { echo "No templates yet: first run ./fetch-templates.sh <IP-of-your-WiiM>" >&2; exit 1; }
[[ -z "$SOURCE" || "$SOURCE" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "--source: an IPv4 address" >&2; exit 2; }
[[ "$NAME" =~ ^[[:alnum:]\ ._-]{1,40}$ ]] || { echo "Name: 1–40 characters, letters, digits, space, . _ - only" >&2; exit 2; }
[[ "$DIR" =~ ^[A-Za-z0-9._/+-]+$ ]] || { echo "Please use a folder path with only letters, digits and . _ / + - : $DIR" >&2; exit 2; }

# 1) read the identity (the Avahi uuid must match the service) — key=value, no eval
chmod 700 "$DIR"; mkdir -p "$DIR/state"; chmod 700 "$DIR/state" "$DIR/templates"
MAC=""; UUIDD=""
while IFS='=' read -r k v; do
  case "$k" in MAC) MAC="$v" ;; UUIDD) UUIDD="$v" ;; esac
done < <(SPEAKER_TWIN_NAME="$NAME" SPEAKER_TWIN_SOURCE="$SOURCE" python3 -I "$DIR/speaker_twin.py" --info)
[[ "$MAC" =~ ^[0-9A-F:]{17}$ && "$UUIDD" =~ ^[0-9A-F-]{36}$ ]] || { echo "Could not read identity (MAC=$MAC UUID=$UUIDD)" >&2; exit 1; }

# 2) prepare files, then install them together
TMPD=$(mktemp -d); trap 'rm -rf "$TMPD"' EXIT
sed -e "s#@DIR@#$DIR#g" -e "s#@USER@#$USR#g" -e "s#@GROUP@#$GRP#g" -e "s#@UID@#$UIDN#g" -e "s#@NAME@#$NAME#g" \
    -e "s#@SOURCE@#$SOURCE#g" "$DIR/system/speaker-twin.service.in" > "$TMPD/unit"
[ -n "$SOURCE" ] || sed -i '/SPEAKER_TWIN_SOURCE=/d' "$TMPD/unit"
sed -e "s#@NAME@#$NAME#g" -e "s#@MAC@#$MAC#g" -e "s#@UUIDD@#$UUIDD#g" \
    -e "s#@BOOTID@#$(cat /proc/sys/kernel/random/uuid)#g" "$DIR/system/speaker-twin.avahi.in" > "$TMPD/avahi"
sudo install -m 644 "$TMPD/unit" "$UNIT"
sudo install -m 644 "$TMPD/avahi" "$AVAHI"
sudo systemctl daemon-reload
sudo systemctl enable speaker-twin >/dev/null
sudo systemctl restart speaker-twin

sleep 3
check && echo "Done: \"$NAME\" now shows up as a device in the WiiM Home app (PC and phone)."
