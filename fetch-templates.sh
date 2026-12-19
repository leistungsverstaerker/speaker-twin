#!/bin/bash
# Fetches the templates for speaker-twin from your own, real WiiM device (read-only requests only).
#   ./fetch-templates.sh <IP-of-your-WiiM>            → templates/ (only if still empty)
#   ./fetch-templates.sh <IP> --replace               → move existing templates to templates.old-<time>/
#   ./fetch-templates.sh <IP> --dest <dir>            → somewhere else (e.g. to compare)
# Then: ./install.sh (or sudo systemctl restart speaker-twin). Background: TEMPLATES block in speaker_twin.py.
# 🔴 The templates contain identifiers of your own device → do not publish them. Account data is rejected.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
DIR="$(cd "$(dirname "$0")" && pwd)"
IP="${1:-}"; shift || true
DEST="$DIR/templates"; REPLACE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --replace) REPLACE=1; shift ;;
    --dest) [ $# -ge 2 ] || { echo "--dest needs a value" >&2; exit 2; }; DEST="$2"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ "$IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "usage: $0 <IP-of-your-WiiM> [--replace] [--dest <dir>]" >&2; exit 2; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
fail() { echo "✗ $*" >&2; exit 1; }
ok_xml() { python3 -I -c 'import sys,xml.etree.ElementTree as E; E.parse(sys.argv[1])' "$1" 2>/dev/null; }

# 1) check the device
curl -skf --max-time 5 "https://$IP/httpapi.asp?command=getStatusEx" -o "$TMP/getStatusEx.json" \
  || fail "$IP does not answer on https://$IP/httpapi.asp (not a WiiM device?)"
python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d.get("uuid") and d.get("MAC")' "$TMP/getStatusEx.json" \
  || fail "getStatusEx has no uuid/MAC — not a suitable device"
curl -sf --max-time 5 "http://$IP:59152/description.xml" -o "$TMP/description.xml" && ok_xml "$TMP/description.xml" \
  || fail "description.xml missing or broken (UPnP port 59152)"
echo "✓ Device: $(python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("DeviceName"), "·", d.get("project"), "· firmware", d.get("firmware"))' "$TMP/getStatusEx.json")"

# 2) service descriptions
for n in rendertransportSCPD rendercontrolSCPD PlayQueueSCPD renderconnmgrSCPD QPlaySCPD; do
  curl -sf --max-time 5 "http://$IP:59152/upnp/$n.xml" -o "$TMP/scpd_upnp_$n.xml" && ok_xml "$TMP/scpd_upnp_$n.xml" \
    || fail "SCPD $n missing"
done

# 3) SOAP answers (read-only) — required: GetControlDeviceInfo, GetInfoEx, GetMediaInfo
AVT=urn:schemas-upnp-org:service:AVTransport:1; RCS=urn:schemas-upnp-org:service:RenderingControl:1
CM=urn:schemas-upnp-org:service:ConnectionManager:1; PQ=urn:schemas-wiimu-com:service:PlayQueue:1
soap() {  # soap <action> <service-URN> <control> <arguments-XML> <required 0/1>
  local body="<?xml version=\"1.0\" encoding=\"utf-8\"?><s:Envelope s:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\" xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body><u:$1 xmlns:u=\"$2\">$4</u:$1></s:Body></s:Envelope>"
  if curl -sf --max-time 6 -H 'Content-Type: text/xml; charset="utf-8"' -H "SOAPACTION: \"$2#$1\"" \
       --data-binary "$body" "http://$IP:59152/upnp/control/$3" -o "$TMP/soap_$1.xml" \
     && ok_xml "$TMP/soap_$1.xml" && ! grep -q faultcode "$TMP/soap_$1.xml"; then
    return 0
  fi
  rm -f "$TMP/soap_$1.xml"
  [ "$5" = 1 ] && fail "required answer $1 missing"
  echo "  (no $1 — speaker-twin fetches it later if needed)"
}
I='<InstanceID>0</InstanceID>'
soap GetControlDeviceInfo $RCS rendercontrol1 "$I" 1
soap GetInfoEx            $AVT rendertransport1 "$I" 1
soap GetMediaInfo         $AVT rendertransport1 "$I" 1
soap GetTransportInfo     $AVT rendertransport1 "$I" 0
soap GetPositionInfo      $AVT rendertransport1 "$I" 0
soap GetPlayType          $AVT rendertransport1 "$I" 0
soap GetVolume            $RCS rendercontrol1 "$I<Channel>Master</Channel>" 0
soap GetSimpleDeviceInfo  $RCS rendercontrol1 "$I" 0
soap StreamServicesCapability $RCS rendercontrol1 "$I<AppVersion>1.0</AppVersion>" 0
soap GetProtocolInfo      $CM renderconnmgr1 "" 0
soap GetQueueLoopMode     $PQ PlayQueue1 "" 0
soap GetKeyMapping        $PQ PlayQueue1 "" 0
soap BrowseQueue          $PQ PlayQueue1 "<QueueName>TotalQueue</QueueName>" 0
# StreamServicesCapability with AppVersion: speaker-twin looks it up under the argument key → store it there too
if [ -f "$TMP/soap_StreamServicesCapability.xml" ]; then
  K=$(python3 -I -c 'import hashlib,json; print(hashlib.sha1(json.dumps({"AppVersion":"1.0"},sort_keys=True).encode()).hexdigest()[:12])')
  cp "$TMP/soap_StreamServicesCapability.xml" "$TMP/soap_StreamServicesCapability_$K.xml"
fi

# 4) never store account data (access tokens, e-mail addresses)
if grep -liE 'access_?token|refresh_?token|"secret"|password|"email"|@[a-z0-9-]+\.[a-z]{2,}' "$TMP"/*.json "$TMP"/soap_*.xml 2>/dev/null; then
  fail "the files above contain account data — nothing stored"
fi

# 5) store
if [ -d "$DEST" ] && [ -n "$(ls -A "$DEST" 2>/dev/null)" ]; then
  [ "$REPLACE" = 1 ] || fail "$DEST is not empty — use --replace to move the existing templates aside"
  OLD="${DEST%/}.old-$(date +%Y%m%d-%H%M%S)"; mv "$DEST" "$OLD"; echo "  old templates → $OLD"
fi
mkdir -p "$DEST"; chmod 700 "$DEST"
cp "$TMP"/* "$DEST"/
echo "✓ $(ls "$DEST" | wc -l) templates in $DEST — next: ./install.sh (or sudo systemctl restart speaker-twin)"
