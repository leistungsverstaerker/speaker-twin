#!/usr/bin/env python3
"""speaker-twin: makes a Linux PC show up as a playback device in the WiiM Home app (PC and phone) and plays
through mpv to the default PipeWire output.

It answers with recorded responses of your own WiiM device (./templates, created by ./fetch-templates.sh)
and replaces that device's identity (uuid, MAC, name, IP) with this PC's. Unofficial, not affiliated with WiiM/Linkplay.
Runtime data (log, TLS certificate, volume, event subscriptions) lives in ./state."""
import fcntl, hashlib, html, ipaddress, json, os, re, socket, ssl, struct, subprocess, sys, threading, time, uuid
import urllib.parse, urllib.request, xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(BASE, "templates")
STATE = os.path.join(BASE, "state")
NAME = os.environ.get("SPEAKER_TWIN_NAME") or socket.gethostname()
UPNP_PORT = 59152
HTTPS_PORT = int(os.environ.get("SPEAKER_TWIN_HTTPS", "443"))
MPV_SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or STATE, "speaker-twin-mpv.sock")


# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
# TEMPLATES from a real WiiM device  (./templates/)  — create with:  ./fetch-templates.sh <IP-of-your-WiiM>
#
# speaker-twin answers with real responses of an existing WiiM device and replaces that device's identity
# (uuid, MAC, name, IP) with its own. The template device's identity is read below from getStatusEx.json +
# description.xml — no particular device is hard-coded.
#
# Required: getStatusEx.json, description.xml, scpd_upnp_*.xml (5 services), soap_GetControlDeviceInfo.xml,
# soap_GetInfoEx.xml, soap_GetMediaInfo.xml. fetch-templates.sh fetches these and a few more read-only answers.
# Anything else is fetched once at runtime from the template device (SPEAKER_TWIN_SOURCE, default = IP found
# in the templates) — read-only requests only, never account requests.
# 🔴 Never store GetUserInfo/login responses: they contain access tokens of music services.
# 🔴 ./templates/ contains identifiers of your own device → do not publish it (it is in .gitignore).
# ═════════════════════════════════════════════════════════════════════════════════════════════════════════
def template_identity():
    need = [os.path.join(TPL, f) for f in ("getStatusEx.json", "description.xml")]
    if not all(os.path.exists(f) for f in need):
        sys.exit(f"Templates missing in {TPL} — create them with: ./fetch-templates.sh <IP-of-your-WiiM>")
    st = json.load(open(need[0], encoding="utf-8"))
    desc = open(need[1], encoding="utf-8", errors="replace").read()
    udn = re.search(r"<UDN>uuid:([^<]+)</UDN>", desc)
    fn = re.search(r"<friendlyName>([^<]*)</friendlyName>", desc)
    ip = next((st.get(k) for k in ("eth0", "apcli0") if st.get(k) not in (None, "", "0.0.0.0")), "")
    return {"udn": udn.group(1) if udn else "", "uuid": st.get("uuid", ""), "ssid": st.get("ssid", ""),
            "name": fn.group(1) if fn else st.get("DeviceName", ""), "ip": ip,
            "macs": [st.get(k, "") for k in ("MAC", "BTMAC", "ETH_MAC", "STA_MAC")], "ap_mac": st.get("AP_MAC", "")}


TI = template_identity()
# Real WiiM device that new read-only answers are fetched from: default = the template device
SOURCE = os.environ.get("SPEAKER_TWIN_SOURCE") or TI["ip"] or "192.168.1.1"


def own_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect((SOURCE, 9)); ip = s.getsockname()[0]; s.close(); return ip     # route lookup only, sends nothing


IP = own_ip()


def own_mac():
    # MAC of the interface that carries IP (SIOCGIFADDR per interface; no external tools needed)
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for ifn in sorted(os.listdir("/sys/class/net")):
            try:
                a = fcntl.ioctl(sk.fileno(), 0x8915, struct.pack("256s", ifn.encode()[:15]))
                if socket.inet_ntoa(a[20:24]) == IP:
                    return open(f"/sys/class/net/{ifn}/address").read().strip().upper()
            except OSError:
                continue
    finally:
        sk.close()
    # fallback: stable, locally administered MAC derived from /etc/machine-id
    try: h = hashlib.sha1(open("/etc/machine-id").read().strip().encode()).hexdigest()
    except Exception: h = hashlib.sha1(socket.gethostname().encode()).hexdigest()
    return "02:" + ":".join(h[i:i + 2] for i in range(0, 10, 2)).upper()


MAC = own_mac()
_m = MAC.replace(":", "")
UUID24 = ("FF98F9ED" + _m + "0044")[:24]
UUIDD = f"FF98F9ED-{_m[0:4]}-{_m[4:8]}-{_m[8:12]}-0044FF98F9ED"
if "--info" in sys.argv:   # for install.sh (the Avahi record must carry the same uuid)
    print(f"NAME={NAME}\nIP={IP}\nMAC={MAC}\nUUIDD={UUIDD}"); sys.exit(0)   # key=value lines, not meant for eval
BOOTID = str(uuid.uuid4())

os.makedirs(STATE, mode=0o700, exist_ok=True)
LOG_FILE = os.path.join(STATE, "speaker-twin.log")
LOG_MAX = 5 * 1024 * 1024          # above 5 MB → .log.1 (one generation)
LOG = open(LOG_FILE, "a", buffering=1, encoding="utf-8")
LOG_LOCK = threading.Lock()
CTRL = re.compile(r"[\x00-\x1f\x7f]")   # control characters are escaped in the log


def log(*a):
    global LOG
    with LOG_LOCK:
        t = CTRL.sub(lambda m: "\\x%02x" % ord(m.group()), " ".join(str(x) for x in a)[:4000])
        LOG.write(time.strftime("%Y-%m-%d %H:%M:%S ") + t + "\n")
        if LOG.tell() > LOG_MAX:
            LOG.close(); os.replace(LOG_FILE, LOG_FILE + ".1")
            LOG = open(LOG_FILE, "a", buffering=1, encoding="utf-8")


# Template identity (from template_identity) → ours. IPs are replaced only as whole addresses, short names not at all.
_SUBST = [(TI["udn"], UUIDD), (TI["uuid"], UUID24), (f"<friendlyName>{TI['name']}<", f"<friendlyName>{NAME}<")]
if len(TI["ssid"]) >= 6: _SUBST.append((TI["ssid"], NAME))
for _x in TI["macs"]:
    if _x and _x.strip("0:"):
        _SUBST += [(_x.upper(), MAC), (_x.lower(), MAC.lower())]
if TI["ap_mac"].strip("0:"):
    _SUBST += [(TI["ap_mac"].upper(), "00:00:00:00:00:00"), (TI["ap_mac"].lower(), "00:00:00:00:00:00")]
SUBST = [(re.compile(re.escape(a)), b) for a, b in _SUBST if a and a != "<friendlyName><"]
if TI["ip"]:
    SUBST.append((re.compile(r"(?<![\d.])" + re.escape(TI["ip"]) + r"(?![\d])"), IP))


def patch(s):
    for rx, b in SUBST:
        s = rx.sub(lambda m: b, s)
    return s


def tread(name):
    return patch(open(os.path.join(TPL, name), encoding="utf-8", errors="replace").read())


STATUS = json.loads(tread("getStatusEx.json"))
STATUS.update({"DeviceName": NAME, "GroupName": NAME, "ssid": NAME, "max_volume": "100", "eth0": IP, "ETH_MAC": MAC,
               "BleRemoteControl": "0", "BleRemoteConnected": "0", "VersionUpdate": "0", "NewVer": "0"})
for _k in ("AP_MAC", "essid"):   # Wi-Fi access point of the template device: not ours to publish
    if _k in STATUS: STATUS[_k] = "00:00:00:00:00:00" if _k == "AP_MAC" else ""

# ---------------------------------------------------------------- state + player
DIDL_EMPTY = ('<?xml version="1.0" encoding="UTF-8"?><DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
              'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" xmlns:song="www.wiimu.com/song/" '
              'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"><upnp:class>object.item.audioItem.musicTrack</upnp:class>'
              '<item id="0"><res protocolInfo="http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;" duration="00:00:00.000"></res>'
              '<dc:title></dc:title><upnp:artist></upnp:artist><upnp:album></upnp:album><upnp:albumArtURI>un_known</upnp:albumArtURI></item></DIDL-Lite>')
VOL_FILE = os.path.join(STATE, "volume.json")


class State:
    # Volume: SPEAKER_TWIN_VOL forces it, otherwise the last value from volume.json, otherwise 20
    try: _z = json.load(open(VOL_FILE))
    except Exception: _z = {}
    vol = int(os.environ.get("SPEAKER_TWIN_VOL") or _z.get("vol", 20))
    mute = 0
    transport = "STOPPED"
    uri = ""
    meta = DIDL_EMPTY
    medium = "NONE"
    source = ""
    loop = 4
    queue_name = ""
    search = ""
    queue = []      # [(url, didl)]
    index = 0       # 1-based like WiiM
    pos = 0.0
    dur = 0.0
    lock = threading.RLock()


S = State()


class Mpv:
    def __init__(self):
        self.p = None

    _start_lock = threading.Lock()

    def start(self):
        with self._start_lock:
            self._start()

    def _start(self):
        if self.p and self.p.poll() is None:
            return
        try: os.unlink(MPV_SOCK)
        except FileNotFoundError: pass
        self.p = subprocess.Popen(["mpv", "--no-config", "--load-scripts=no", "--ytdl=no", "--input-default-bindings=no",
                                   "--ao=pipewire,pulse,alsa", "--idle=yes", "--no-video", "--no-terminal", "--keep-open=no",
                                   f"--input-ipc-server={MPV_SOCK}", f"--volume={S.vol}", "--volume-max=100",
                                   "--cache=yes", "--demuxer-max-bytes=8MiB"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # no PDEATHSIG: it would fire when the (short-lived) starting thread ends; systemd's
        # KillMode=control-group and main()'s finally clean up mpv
        for _ in range(50):
            if os.path.exists(MPV_SOCK): break
            time.sleep(0.1)

    def cmd(self, *args):
        self.start()
        try:
            c = socket.socket(socket.AF_UNIX); c.settimeout(2); c.connect(MPV_SOCK)
            c.sendall((json.dumps({"command": list(args)}) + "\n").encode())
            buf = b""
            while True:
                ch = c.recv(65536)
                if not ch: break
                buf += ch
                for line in buf.split(b"\n"):
                    if line.strip():
                        d = json.loads(line)
                        if "error" in d and "event" not in d:
                            c.close(); return d.get("data")
            c.close()
        except Exception as e:
            log("mpv error", args, e)
        return None

    def get(self, prop):
        return self.cmd("get_property", prop)


MPV = Mpv()


ALLOWED_URL = re.compile(r"^https?://[^\s]+$", re.I)
_HOST_OK = {}   # host → (ok, expires)


def _resolve(host, out):
    try: out.extend(ai[4][0] for ai in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP))
    except Exception: pass


def url_ok(url):
    """Only http(s) URLs whose host resolves (within 3 s) and is not loopback/link-local/unspecified/multicast.
    This PC's LAN IP is allowed: the WiiM Home desktop app serves local music from it.
    Never call this while holding S.lock (DNS may be slow). mpv itself may still follow .m3u/.pls entries."""
    if not ALLOWED_URL.match(url or ""): return False
    try: host = urlparse(url).hostname
    except ValueError: return False
    if not host: return False
    hit = _HOST_OK.get(host)
    if hit and hit[1] > time.monotonic(): return hit[0]
    addrs = []
    t = threading.Thread(target=_resolve, args=(host, addrs), daemon=True); t.start(); t.join(3)
    try:
        ok = bool(addrs) and not any(a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast
                                     for a in (ipaddress.ip_address(x.split("%")[0]) for x in addrs))
    except ValueError:
        ok = False
    if len(_HOST_OK) > 1000: _HOST_OK.clear()
    _HOST_OK[host] = (ok, time.monotonic() + 300)
    return ok


def play_url(url, meta=None, start=0):
    if not url_ok(url):
        log("REJECTED URL", repr(url)[:200]); return
    S.icy = None
    with S.lock:
        S.uri = url; S.meta = meta or S.meta; S.transport = "TRANSITIONING"
    log("PLAY", url, f"from {start:.0f}s" if start else "")
    if start:
        MPV.cmd("loadfile", url, "replace", -1, f"start={start:.1f}")
    else:
        MPV.cmd("loadfile", url, "replace")
    MPV.cmd("set_property", "pause", False)
    MPV.cmd("set_property", "volume", 0 if S.mute else S.vol)
    with S.lock:
        S.transport = "PLAYING"
    notify_avt(full=True)


def icy_update():
    """Radio stream reports the current song (icy-title "Artist - Title") → show it as now playing."""
    t = MPV.get("metadata/by-key/icy-title")
    if not t or t == getattr(S, "icy", None): return
    S.icy = t
    artist, _, title = t.partition(" - ") if " - " in t else ("", "", t)
    base = S.queue[S.index - 1][1] if S.queue and 0 < S.index <= len(S.queue) else S.meta
    art = didl_field(base, "upnp:albumArtURI")
    station = didl_field(base, "dc:title") or S.queue_name
    with S.lock:
        S.meta = make_didl(title.strip(), artist.strip(), station, art, 0, "0")
    log("radio title", t); notify_avt(full=True)


def poll_loop():
    st = {"last": None, "saved_vol": S.vol}
    while True:
        time.sleep(1)
        try: poll_once(st)
        except Exception as e: log("poll error", repr(e))


def poll_once(st):
    if S.vol != st["saved_vol"]:
        st["saved_vol"] = S.vol
        atomic_json(VOL_FILE, {"vol": S.vol})
    if not (MPV.p and MPV.p.poll() is None):
        return
    if S.transport == "PLAYING":
        try: icy_update()
        except Exception as e: log("icy", e)
    idle = MPV.get("idle-active"); paused = MPV.get("pause")
    if S.transport in ("PLAYING", "PAUSED_PLAYBACK") and idle and S.queue and S.index >= len(S.queue):
        refill_queue()      # network access outside the lock
    with S.lock:
        S.pos = MPV.get("time-pos") or 0.0
        S.dur = MPV.get("duration") or 0.0
        if S.transport in ("PLAYING", "PAUSED_PLAYBACK") and idle:
            # track finished → next one in the queue
            if S.queue and S.index < len(S.queue):
                S.index += 1; u, m = S.queue[S.index - 1]
                threading.Thread(target=play_url, args=(u, m), daemon=True).start()
                notify_pq(); return
            S.transport = "STOPPED"
        elif S.transport == "PLAYING" and paused:
            S.transport = "PAUSED_PLAYBACK"
        cur = (S.transport, S.uri)
    if cur != st["last"]:
        notify_avt(full=True); st["last"] = cur


# ---------------------------------------------------------------- helpers
def atomic_json(path, obj):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f: json.dump(obj, f)
        os.replace(tmp, path)
    except Exception as e:
        log("write error", path, e)


def fmt(t):
    t = int(t or 0); return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def set_tag(xml, tag, val):
    v = html.escape(str(val), quote=False)
    return re.sub(rf"<{tag}>.*?</{tag}>", lambda m: f"<{tag}>{v}</{tag}>", xml, flags=re.S)


def soap_ok(svc, act, body=""):
    return (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{act}Response xmlns:u="{svc}">'
            f'{body}</u:{act}Response></s:Body></s:Envelope>')


MAX_META = 64 * 1024


def meta_ok(md):
    """Track metadata (DIDL-Lite) as sent by the app; oversized metadata is dropped."""
    return md if md and len(md) <= MAX_META else DIDL_EMPTY


def didl_field(didl, tag):
    m = re.search(rf"<{tag}(?:\s[^<>]*)?>([^<]*)</{tag}>", html.unescape(didl or ""))
    return m.group(1).strip() if m else ""


class UPnPError(Exception):
    def __init__(self, code, desc):
        super().__init__(desc); self.code, self.desc = code, desc


def soap_fault(code, desc):
    return ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><s:Fault><faultcode>s:Client</faultcode>'
            '<faultstring>UPnPError</faultstring><detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
            f'<errorCode>{code}</errorCode><errorDescription>{html.escape(desc)}</errorDescription></UPnPError>'
            '</detail></s:Fault></s:Body></s:Envelope>')


def to_int(v, default, lo, hi):
    try: return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError, OverflowError): return default


def status_json():
    st = dict(STATUS); st["time"] = time.strftime("%H:%M:%S"); st["date"] = time.strftime("%Y:%m:%d")
    return json.dumps(st)


# ---------------------------------------------------------------- UPnP actions
QUEUE_ACTS = ("CreateQueue", "ReplaceQueue", "AppendQueue", "AppendTracksInQueue", "AppendTracksInQueueEx")
# Accounts: never fetched from the real device or stored (contain access tokens). Radio Paradise works anonymously.
USER_INFO = {"RadioParadise2": {"anonUserId": "0", "clientId": "33"}, "WiiMRadio": {}}
SECRET_ACT = re.compile(r"User|Login|Logout|Account|Token|Auth|Passw|Regist|Bind|Secret", re.I)
# same filter as fetch-templates.sh: never store or pass on answers that look like account data
SECRET_DATA = re.compile(r'access_?token|refresh_?token|"secret"|password|"email"|@[a-z0-9-]+\.[a-z]{2,}', re.I)
MAX_TEMPLATES = 300


def upnp_action(svc, act, args):
    if act in QUEUE_ACTS:   # may need the network (resolve a station) → not under S.lock
        take_queue(args.get("QueueContext", ""), append=act.startswith("Append")); return soap_ok(svc, act)
    if act == "SetAVTransportURI":   # URL check may need DNS → before taking S.lock
        args["_ok"] = url_ok(args.get("CurrentURI", ""))
    if act == "GetUserInfo":
        info = USER_INFO.get(args.get("AccountSource") or args.get("ServiceName") or "", {"msg": "not login"})
        return soap_ok(svc, act, "<Result>" + html.escape(json.dumps(info)) + "</Result>")
    with S.lock:
        if act == "GetControlDeviceInfo":
            x = tread("soap_GetControlDeviceInfo.xml")
            x = set_tag(x, "CurrentVolume", S.vol); x = set_tag(x, "CurrentMute", S.mute); x = set_tag(x, "Ssid", NAME)
            return set_tag(x, "Status", status_json())
        if act == "GetVolume":
            return soap_ok(svc, act, f"<CurrentVolume>{S.vol}</CurrentVolume>")
        if act == "GetMute":
            return soap_ok(svc, act, f"<CurrentMute>{S.mute}</CurrentMute>")
        if act == "SetVolume":
            S.vol = to_int(args.get("DesiredVolume"), S.vol, 0, 100)
            MPV.cmd("set_property", "volume", 0 if S.mute else S.vol); notify_rcs(); return soap_ok(svc, act)
        if act == "SetMute":
            S.mute = 1 if str(args.get("DesiredMute", "0")) in ("1", "true", "True") else 0
            MPV.cmd("set_property", "volume", 0 if S.mute else S.vol); notify_rcs(); return soap_ok(svc, act)
        if act == "GetInfoEx":
            x = tread("soap_GetInfoEx.xml")
            for t, v in (("CurrentTransportState", S.transport), ("Track", 1 if S.uri else 0), ("TrackDuration", fmt(S.dur)),
                         ("TrackMetaData", S.meta if S.uri else ""), ("TrackURI", S.uri), ("RelTime", fmt(S.pos)),
                         ("CurrentVolume", S.vol), ("CurrentMute", S.mute), ("LoopMode", S.loop), ("PlayMedium", S.medium),
                         ("TrackSource", S.source), ("TimeStamp", int(time.time()))):
                x = set_tag(x, t, v)
            return x
        if act == "GetTransportInfo":
            return soap_ok(svc, act, f"<CurrentTransportState>{S.transport}</CurrentTransportState>"
                                     "<CurrentTransportStatus>OK</CurrentTransportStatus><CurrentSpeed>1</CurrentSpeed>")
        if act == "GetPositionInfo":
            return soap_ok(svc, act, f"<Track>{1 if S.uri else 0}</Track><TrackDuration>{fmt(S.dur)}</TrackDuration>"
                                     f"<TrackMetaData>{html.escape(S.meta)}</TrackMetaData><TrackURI>{html.escape(S.uri)}</TrackURI>"
                                     f"<RelTime>{fmt(S.pos)}</RelTime><AbsTime>NOT_IMPLEMENTED</AbsTime>"
                                     "<RelCount>2147483647</RelCount><AbsCount>2147483647</AbsCount>")
        if act == "GetMediaInfo":
            x = tread("soap_GetMediaInfo.xml")
            for t, v in (("NrTracks", len(S.queue) or (1 if S.uri else 0)), ("MediaDuration", fmt(S.dur)), ("CurrentURI", S.uri),
                         ("CurrentURIMetaData", S.meta), ("PlayMedium", S.medium), ("TrackSource", S.source)):
                x = set_tag(x, t, v)
            return x
        if act == "SetAVTransportURI":
            if not args.get("_ok"):
                log("REJECTED URL", repr(args.get("CurrentURI", ""))[:200])
                MPV.cmd("stop"); S.uri = ""; S.queue = []; S.index = 0; S.transport = "STOPPED"; notify_avt(full=True)
                raise UPnPError(716, "Resource not found")
            S.uri = args.get("CurrentURI", ""); S.meta = meta_ok(args.get("CurrentURIMetaData"))
            S.queue = [(S.uri, S.meta)]; S.index = 1; S.medium = "UPNP"; S.source = ""; S.transport = "STOPPED"
            return soap_ok(svc, act)
        if act == "Play":
            if S.transport == "PAUSED_PLAYBACK":
                MPV.cmd("set_property", "pause", False); S.transport = "PLAYING"; notify_avt()
            elif S.uri:
                threading.Thread(target=play_url, args=(S.uri, S.meta), daemon=True).start()
            return soap_ok(svc, act)
        if act == "Pause":
            MPV.cmd("set_property", "pause", True); S.transport = "PAUSED_PLAYBACK"; notify_avt(); return soap_ok(svc, act)
        if act == "Stop":
            MPV.cmd("stop"); S.transport = "STOPPED"; notify_avt(); return soap_ok(svc, act)
        if act == "Seek":
            tgt = args.get("Target", "0")
            p = sum(to_int(x, 0, 0, 10 ** 6) * f for x, f in zip(reversed(tgt.split(":")[-3:]), (1, 60, 3600)))
            MPV.cmd("seek", p, "absolute"); return soap_ok(svc, act)
        if act in ("Next", "Previous"):
            if S.queue:
                S.index = max(1, min(len(S.queue), S.index + (1 if act == "Next" else -1)))
                u, m = S.queue[S.index - 1]; threading.Thread(target=play_url, args=(u, m), daemon=True).start()
            return soap_ok(svc, act)
        if act in ("SetPlayMode", "SetQueueLoopMode"):
            v = str(args.get("LoopMode", args.get("NewPlayMode", "")))
            modes = {"NORMAL": 4, "REPEAT_ALL": 0, "REPEAT_ONE": 1, "SHUFFLE": 3, "SHUFFLE_NOREPEAT": 3}
            S.loop = to_int(v, S.loop, 0, 5) if v.isdigit() else modes.get(v.upper(), S.loop)
            return soap_ok(svc, act)
        if act == "GetQueueLoopMode":
            return soap_ok(svc, act, f"<LoopMode>{S.loop}</LoopMode>")
        if act == "PlayQueueWithIndex":
            i = to_int(args.get("Index"), 1, 1, 10 ** 6)
            if S.queue:
                S.index = max(1, min(len(S.queue), i)); u, m = S.queue[S.index - 1]
                threading.Thread(target=play_url, args=(u, m), daemon=True).start(); notify_pq()
            return soap_ok(svc, act)
        if act == "GetQueueIndex":
            return soap_ok(svc, act, f"<CurrentIndex>{S.index}</CurrentIndex><PreloadingIndex>0</PreloadingIndex>"
                                     f"<CurrentPage>1</CurrentPage><TrackNums>{len(S.queue)}</TrackNums>")
    if act == "BrowseQueue" and args.get("QueueName") == "CurrentQueue":
        return soap_ok(svc, act, "<QueueContext>" + html.escape(current_queue_xml()) + "</QueueContext>")
    # Read-only actions: answer recorded from the real template device (cached per action + arguments, identity replaced)
    a = {k: v for k, v in args.items() if k != "InstanceID"}
    key = act + ("_" + hashlib.sha1(json.dumps(a, sort_keys=True).encode()).hexdigest()[:12] if a else "")
    f = os.path.join(TPL, f"soap_{key}.xml")
    if os.path.exists(f):
        return tread(f"soap_{key}.xml")
    if (re.fullmatch(r"(Get|Browse|List|StreamServices)\w*", act) and not SECRET_ACT.search(act)
            and len(json.dumps(a)) <= 256):
        r = proxy_soap(svc, act, args)
        if r and SECRET_DATA.search(r):
            log("template discarded (account data)", act); return soap_ok(svc, act)
        if r and "faultcode" not in r and "<Result>Failed" not in r:
            if len(os.listdir(TPL)) < MAX_TEMPLATES: open(f, "w").write(r)
            return patch(r)
    return soap_ok(svc, act)


CTL = {"urn:schemas-upnp-org:service:AVTransport:1": "rendertransport1", "urn:schemas-upnp-org:service:RenderingControl:1": "rendercontrol1",
       "urn:schemas-wiimu-com:service:PlayQueue:1": "PlayQueue1", "urn:schemas-upnp-org:service:ConnectionManager:1": "renderconnmgr1",
       "urn:schemas-tencent-com:service:QPlay:1": "QPlay1"}


def proxy_soap(svc, act, args):
    ctl = CTL.get(svc)
    if not ctl: return None
    a = "".join(f"<{k}>{html.escape(str(v))}</{k}>" for k, v in args.items())
    body = (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
            f'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><u:{act} xmlns:u="{svc}">{a}</u:{act}></s:Body></s:Envelope>')
    try:
        r = urllib.request.Request(f"http://{SOURCE}:59152/upnp/control/{ctl}", data=body.encode(),
                                   headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{svc}#{act}"'})
        out = urllib.request.urlopen(r, timeout=4).read().decode("utf-8", "replace")
        log("template fetched", act, args); return out
    except Exception as e:
        log("template fetch failed", act, e); return None


def current_queue_xml():
    with S.lock:
        tr = "".join(f"<Track{i}><URL>{html.escape(u)}</URL><Metadata>{html.escape(m)}</Metadata></Track{i}>"
                     for i, (u, m) in enumerate(S.queue, 1))
        return (f'<?xml version="1.0"?><PlayList><ListName>{html.escape(S.queue_name)}</ListName><ListInfo><SourceName>{html.escape(S.source)}</SourceName>'
                f'<TrackNumber>{len(S.queue)}</TrackNumber><SearchUrl></SearchUrl><Quality>0</Quality><UpdateTime>0</UpdateTime>'
                f'<LastPlayIndex>{S.index}</LastPlayIndex><RealIndex>{S.index}</RealIndex></ListInfo><Tracks>{tr}</Tracks></PlayList>')


def make_didl(title="", artist="", album="", art="", dur=0, ident="0"):
    e = lambda x: html.escape(str(x or ""), quote=False)
    return ('<?xml version="1.0" encoding="UTF-8"?><DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" xmlns:song="www.wiimu.com/song/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"><upnp:class>object.item.audioItem.musicTrack</upnp:class>'
            f'<item id="{e(ident)}"><song:id>{e(ident)}</song:id><res protocolInfo="http-get:*:audio/flac:*;" duration="{fmt(dur)}.000"></res>'
            f'<dc:title>{e(title)}</dc:title><upnp:artist>{e(artist)}</upnp:artist><upnp:album>{e(album)}</upnp:album>'
            f'<upnp:albumArtURI>{e(art) or "un_known"}</upnp:albumArtURI></item></DIDL-Lite>')


def fetch_json(url, deadline=10, maxbytes=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": "Linkplay"})
    t0, buf = time.monotonic(), b""
    with urllib.request.urlopen(req, timeout=5) as r:
        while True:
            if time.monotonic() - t0 > deadline: raise TimeoutError("overall deadline exceeded")
            ch = r.read(65536)
            if not ch: break
            buf += ch
            if len(buf) > maxbytes: raise ValueError("response too large")
    return json.loads(buf.decode("utf-8", "replace"))


def resolve_radioparadise(search_url):
    u = urlparse(search_url)
    if u.scheme != "https" or u.hostname != "api.radioparadise.com":
        raise ValueError(f"not allowed: {search_url[:100]}")
    d = fetch_json(search_url)
    base = "https:" + d.get("image_base", "//img.radioparadise.com/")
    out = []
    for sg in d.get("songs", []):
        u = sg.get("gapless_url")
        if not u: continue
        md = make_didl(sg.get("title"), sg.get("artist"), sg.get("album"), base + sg.get("cover_large", ""),
                       (sg.get("duration") or 0) / 1000, sg.get("song_id", "0"))
        out.append((u, md, (sg.get("cue") or 0) / 1000 if not out else 0))
    return out


RESOLVER = {"RadioParadise2": resolve_radioparadise}


def take_queue(ctx, append=False):
    """WiiM queue: XML with tracks (URL + metadata) or only a SearchUrl (station) → resolver."""
    log("QUEUE", ctx[:6000])
    try:
        root = ET.fromstring(ctx.encode() if isinstance(ctx, str) else ctx)
    except Exception as e:
        log("queue unreadable", e); return
    name = root.findtext(".//ListName") or root.findtext(".//QueueName") or "Queue"
    src = root.findtext(".//SourceName") or root.findtext(".//Source") or ""
    search = root.findtext(".//SearchUrl") or ""
    start = root.findtext(".//StartPlayIndex")
    tracks = []
    for tr in root.iter():
        if re.fullmatch(r"Track\d+", tr.tag or ""):
            u = tr.findtext("URL") or tr.findtext("Url") or ""
            md = tr.findtext("Metadata") or DIDL_EMPTY
            if u and url_ok(u): tracks.append((u, meta_ok(md)))
            elif u: log("REJECTED URL", repr(u)[:200])
    cue = 0
    if not tracks and search:
        try:
            res = RESOLVER.get(src, lambda u: [])(search)
            if res:
                cue = res[0][2]; tracks = [(u, m) for u, m, _ in res]
            else:
                log("no resolver for", src, search)
        except Exception as e:
            log("resolving failed", src, e)
    with S.lock:
        S.queue = (S.queue if append else []) + tracks
        S.queue_name = name; S.source = src; S.medium = "SONGLIST-NETWORK"
        S.search = search
        if not append: S.index = 1
    log("queue", name, src, len(tracks), "tracks")
    notify_pq()
    if tracks and not append:   # a real device starts playing right after CreateQueue/ReplaceQueue
        S.index = to_int(start, 1, 1, len(tracks))
        u, m = S.queue[S.index - 1]
        threading.Thread(target=play_url, args=(u, m, cue), daemon=True).start()


def refill_queue():
    """Stations (e.g. Radio Paradise): queue finished → fetch again, skip tracks already played."""
    if not getattr(S, "search", "") or S.source not in RESOLVER: return False
    try: res = RESOLVER[S.source](S.search)
    except Exception as e: log("refill failed", e); return False
    played = {u for u, _ in S.queue}
    new = [(u, m) for u, m, _ in res if u not in played]
    if not new: return False
    with S.lock:
        S.queue += new
    log("refilled", len(new), "tracks"); return True


# ---------------------------------------------------------------- events (GENA)
SUBS_FILE = os.path.join(STATE, "subscriptions.json")
try: SUBS = json.load(open(SUBS_FILE))   # sid → dict(url, svc, seq, exp); survives restarts
except Exception: SUBS = {}
SUBS_LOCK = threading.Lock()
SEQ_LOCK = threading.Lock()
SUBS_PER_HOST = 4


def save_subs():
    with SUBS_LOCK:
        now = time.time()
        for k in [k for k, v in SUBS.items() if v.get("exp", 0) < now]: SUBS.pop(k, None)
        atomic_json(SUBS_FILE, dict(SUBS))


def callback_ok(u, peer):
    try: p = urlparse(u); return p.scheme == "http" and p.hostname == peer
    except ValueError: return False


SVC_OF = {"rendertransport1": "AVT", "rendercontrol1": "RCS", "PlayQueue1": "PQ", "renderconnmgr1": "CM", "QPlay1": "QP"}


def _send(sid, body):
    sub = SUBS.get(sid)
    if not sub: return
    lc = f'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0"><e:property><LastChange>{html.escape(body)}</LastChange></e:property></e:propertyset>'
    with SEQ_LOCK:
        seq = sub["seq"]; sub["seq"] += 1
    req = urllib.request.Request(sub["url"], data=lc.encode(), method="NOTIFY",
                                 headers={"CONTENT-TYPE": 'text/xml; charset="utf-8"', "NT": "upnp:event", "NTS": "upnp:propchange",
                                          "SID": sid, "SEQ": str(seq)})
    try: urllib.request.urlopen(req, timeout=3).read()
    except Exception as e: log("NOTIFY error", sub["url"], e)


def notify(svc, body):
    for sid, sub in list(SUBS.items()):
        if sub["exp"] < time.time(): SUBS.pop(sid, None); continue
        if sub["svc"] == svc: threading.Thread(target=_send, args=(sid, body), daemon=True).start()


def avt_body(full=True):
    with S.lock:
        e = lambda s: html.escape(str(s))
        parts = [f'<TransportState val="{S.transport}"/>']
        if full:
            parts += [f'<CurrentTrack val="{S.index if S.uri else 0}"/>', f'<NumberOfTracks val="{len(S.queue)}"/>',
                      f'<PlaybackStorageMedium val="{S.medium}"/>', f'<TrackSource val="{e(S.source)}"/>',
                      f'<CurrentTrackMetaData val="{e(S.meta)}"/>', f'<AVTransportURIMetaData val="{e(S.meta)}"/>',
                      f'<CurrentTrackURI val="{e(S.uri)}"/>', f'<AVTransportURI val="{e(S.uri)}"/>',
                      f'<CurrentTrackDuration val="{fmt(S.dur)}"/>', f'<CurrentMediaDuration val="{fmt(S.dur)}"/>',
                      f'<CurrentTransportActions val="{"Stop,Seek,X_DLNA_SeekTime,Pause" if S.transport == "PLAYING" else "Play"}"/>']
    return '<Event xmlns="urn:schemas-upnp-org:metadata-1-0/AVT/"><InstanceID val="0">' + "".join(parts) + "</InstanceID></Event>"


def rcs_body():
    return (f'<Event xmlns="urn:schemas-upnp-org:metadata-1-0/RCS/"><InstanceID val="0"><Volume channel="Master" val="{S.vol}"/>'
            f'<Mute channel="Master" val="{S.mute}"/></InstanceID></Event>')


def pq_body():
    # "CurretPlayListName" (sic) is what real devices send
    return (f'<Event xmlns="urn:schemas-wiimu-com:metadata-1-0/PlayQueue/"><QueueID val="0"><CurretPlayListName val="{html.escape(S.queue_name)}"/>'
            f'<MusicSource val="{html.escape(S.source)}"/><LoopMode val="{S.loop}"/><CurrentIndex val="{S.index}"/><CurrentPage val="1"/>'
            f'<TrackNums val="{len(S.queue)}"/></QueueID></Event>')


notify_avt = lambda full=False: notify("AVT", avt_body(full))
notify_rcs = lambda: notify("RCS", rcs_body())
notify_pq = lambda: notify("PQ", pq_body())


# ---------------------------------------------------------------- HTTP (UPnP)
MAX_BODY = 1024 * 1024    # 1 MB per request is plenty for any queue


def content_length(headers):
    """Body length, or None if invalid / chunked (not supported)."""
    if "chunked" in (headers.get("Transfer-Encoding") or "").lower(): return None
    v = (headers.get("Content-Length") or "0").strip()
    return int(v) if v.isdigit() else None


class Guarded:
    """At most DEADLINE seconds per connection in total (against trickling peers)."""
    DEADLINE = 30

    def setup(self):
        super().setup()
        self._wd = threading.Timer(self.DEADLINE, self._kill); self._wd.daemon = True; self._wd.start()

    def _kill(self):
        try: self.connection.shutdown(socket.SHUT_RDWR)
        except Exception: pass

    def finish(self):
        self._wd.cancel()
        try: super().finish()
        except Exception: pass

    def version_string(self): return "Linux/2.6.21 UPnP/1.0 https 3.0"

    def host_ok(self):
        """Against DNS rebinding: the Host header must be this PC's IP (with or without port), or absent."""
        h = (self.headers.get("Host") or "").strip()
        if not h or h.rsplit(":", 1)[0].lower().rstrip(".") in OWN_HOSTS: return True
        log("REJECTED Host header", self.client_address[0], repr(h)[:100])
        self.close_connection = True; self.send_response(400); self.send_header("Content-Length", "0"); self.end_headers()
        return False

    def log_message(self, fmt, *a):
        # log other peers (e.g. the phone app), not requests from this PC itself
        if self.client_address[0] != IP:
            log("VISIT", self.client_address[0], self.headers.get("User-Agent", "") if self.headers else "", fmt % a)


_hn = socket.gethostname().lower()
OWN_HOSTS = {IP, _hn, _hn + ".local", _hn.split(".")[0] + ".local"}


class LimitedServer(ThreadingHTTPServer):
    """At most MAX concurrent connections; further ones are closed immediately."""
    daemon_threads = True
    MAX = 48

    def __init__(self, *a, **k):
        super().__init__(*a, **k); self._sem = threading.BoundedSemaphore(self.MAX)
        self._lk = threading.Lock(); self._per = {}

    PER_HOST = 16

    def process_request(self, request, client_address):
        h = client_address[0]
        with self._lk:
            if self._per.get(h, 0) >= self.PER_HOST and h != IP:   # this PC (desktop app) is exempt
                self.shutdown_request(request); return
            self._per[h] = self._per.get(h, 0) + 1
        if not self._sem.acquire(blocking=False):
            self._done(h); self.shutdown_request(request); return
        try: super().process_request(request, client_address)
        except Exception: self._sem.release(); self._done(h); raise

    def _done(self, h):
        with self._lk:
            self._per[h] -= 1
            if self._per[h] <= 0: self._per.pop(h, None)

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (BrokenPipeError, ConnectionResetError, TimeoutError, OSError)):
            return   # peer gone / cut off — no traceback in the journal
        log("error handling request from", client_address[0], repr(e))

    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request, client_address)
        finally: self._sem.release(); self._done(client_address[0])


class UPnP(Guarded, BaseHTTPRequestHandler):
    timeout = 20
    protocol_version = "HTTP/1.1"

    def _out(self, code, body=b"", ctype="text/xml; charset=\"utf-8\"", extra=None):
        if isinstance(body, str): body = body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if not self.host_ok(): return
        p = urlparse(self.path).path
        if p == "/description.xml":
            return self._out(200, tread("description.xml"))
        m = re.fullmatch(r"/upnp/(\w+SCPD)\.xml", p)
        if m and os.path.exists(os.path.join(TPL, f"scpd_upnp_{m.group(1)}.xml")):
            return self._out(200, tread(f"scpd_upnp_{m.group(1)}.xml"))
        log("GET unknown", p); self._out(404, "")

    def do_POST(self):
        if not self.host_ok(): return
        n = content_length(self.headers)
        if n is None: self.close_connection = True; return self._out(400, "")
        if n > MAX_BODY: self.close_connection = True; return self._out(413, "")
        body = self.rfile.read(n).decode("utf-8", "replace")
        sa = (self.headers.get("SOAPACTION") or self.headers.get("SOAPAction") or "").strip('"')
        svc, _, act = sa.partition("#")
        if not re.fullmatch(r"\w{1,64}", act or "") or not re.fullmatch(r"urn:[\w.:-]{1,120}", svc or ""):
            self.close_connection = True; return self._out(400, "")
        args = {}
        try:
            root = ET.fromstring(body)
            b = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
            for el in list(list(b)[0]): args[el.tag.split("}")[-1]] = el.text or ""
        except Exception as e:
            log("SOAP unreadable", e, body[:500])
        short = {k: (v[:300] + "…" if v and len(v) > 300 else v) for k, v in args.items()}
        log("UPnP", act, short)
        try:
            out, code = upnp_action(svc, act, args), 200
        except UPnPError as e:
            out, code = soap_fault(e.code, e.desc), 500
        except Exception as e:
            log("ERROR in", act, repr(e)); out, code = soap_ok(svc, act), 200
        self._out(code, out)

    def do_SUBSCRIBE(self):
        if not self.host_ok(): return
        svc = SVC_OF.get(self.path.rstrip("/").split("/")[-1])
        if not svc or not re.fullmatch(r"/upnp/event/\w+/?", urlparse(self.path).path): return self._out(412, "")
        sid = self.headers.get("SID")
        if sid and sid in SUBS:
            SUBS[sid]["exp"] = time.time() + 1800; save_subs()
        else:
            cb = [u for u in re.findall(r"<([^>]+)>", self.headers.get("CALLBACK", "")) if callback_ok(u, self.client_address[0])]
            save_subs()   # drops expired subscriptions
            if not cb or len(SUBS) >= 64: return self._out(412, "")
            host = self.client_address[0]
            # one subscription per callback; at most SUBS_PER_HOST per host and service (oldest dropped)
            for old in [k for k, v in SUBS.items() if v["url"] == cb[0] and v["svc"] == svc]: SUBS.pop(old, None)
            mine = sorted((v["exp"], k) for k, v in SUBS.items() if v.get("host") == host and v["svc"] == svc)
            for _, k in mine[:max(0, len(mine) - SUBS_PER_HOST + 1)]: SUBS.pop(k, None)
            sid = "uuid:" + str(uuid.uuid4())
            SUBS[sid] = {"url": cb[0], "svc": svc, "seq": 0, "exp": time.time() + 1800, "host": host}
            save_subs()
            log("SUBSCRIBE", svc, cb[0])
            body = {"AVT": avt_body(True), "RCS": rcs_body(), "PQ": pq_body()}.get(svc)
            if body: threading.Timer(0.3, _send, args=(sid, body)).start()
        self._out(200, "", extra={"SID": sid, "TIMEOUT": "Second-1800"})

    def do_UNSUBSCRIBE(self):
        sid = self.headers.get("SID", "")
        if sid not in SUBS or SUBS[sid].get("host") not in (None, self.client_address[0]): return self._out(412, "")
        SUBS.pop(sid, None); save_subs(); self._out(200, "")


# ---------------------------------------------------------------- HTTPS (httpapi.asp)
def hexs(s): return (s or "").encode().hex().upper()


NEG_CACHE = {}


def httpapi(cmd):
    c = cmd.strip()
    lc = c.lower()
    play_ok = None
    if lc.startswith(("setplayercmd:play:", "setplayercmd:playlist:")):   # DNS check outside S.lock
        play_ok = url_ok(unquote(c.split(":", 2)[2]))
    with S.lock:
        if lc == "getstatusex" or lc == "getstatus":
            return status_json()
        if lc in ("getplayerstatus", "getplayerstatusex"):
            st = {"PLAYING": "play", "PAUSED_PLAYBACK": "pause", "STOPPED": "stop", "TRANSITIONING": "load"}.get(S.transport, "none")
            return json.dumps({"type": "0", "ch": "0", "mode": "10" if S.queue else "-1", "loop": str(S.loop), "eq": "0",
                               "vendor": S.source, "status": st, "curpos": str(int(S.pos * 1000)), "offset_pts": str(int(S.pos * 1000)),
                               "totlen": str(int(S.dur * 1000)), "Title": hexs(didl_field(S.meta, "dc:title")),
                               "Artist": hexs(didl_field(S.meta, "upnp:artist")), "Album": hexs(didl_field(S.meta, "upnp:album")),
                               "alarmflag": "0", "plicount": str(len(S.queue)), "plicurr": str(S.index), "vol": str(S.vol), "mute": str(S.mute)})
        if lc == "getmetainfo":
            return json.dumps({"metaData": {"album": didl_field(S.meta, "upnp:album") or "unknow", "title": didl_field(S.meta, "dc:title") or "unknow",
                                            "artist": didl_field(S.meta, "upnp:artist") or "unknow",
                                            "albumArtURI": didl_field(S.meta, "upnp:albumArtURI")}})
        if lc.startswith("setplayercmd:"):
            a = c.split(":", 1)[1]
            if a.startswith("vol:"):
                v = a[4:]; S.vol = max(0, min(100, S.vol + (2 if v == "+" else -2))) if v in ("+", "-") else to_int(v, S.vol, 0, 100)
                MPV.cmd("set_property", "volume", 0 if S.mute else S.vol); notify_rcs(); return "OK"
            if a.startswith("mute:"):
                S.mute = to_int(a[5:], 0, 0, 1); MPV.cmd("set_property", "volume", 0 if S.mute else S.vol); notify_rcs(); return "OK"
            if a in ("pause", "onepause") and S.transport == "PLAYING":
                MPV.cmd("set_property", "pause", True); S.transport = "PAUSED_PLAYBACK"; notify_avt(); return "OK"
            if a in ("resume", "onepause"):
                MPV.cmd("set_property", "pause", False); S.transport = "PLAYING"; notify_avt(); return "OK"
            if a == "stop":
                MPV.cmd("stop"); S.transport = "STOPPED"; notify_avt(); return "OK"
            if a.startswith("seek:"):
                MPV.cmd("seek", to_int(a[5:], 0, 0, 10 ** 6), "absolute"); return "OK"
            if a.startswith("play:") or a.startswith("playlist:"):
                url = unquote(a.split(":", 1)[1])
                if not play_ok:
                    log("REJECTED URL", repr(url)[:200]); return "Failed"
                S.queue = [(url, DIDL_EMPTY)]; S.index = 1
                threading.Thread(target=play_url, args=(url, DIDL_EMPTY), daemon=True).start(); return "OK"
            if a in ("next", "prev"):
                upnp_action("", "Next" if a == "next" else "Previous", {}); return "OK"
            if a.startswith("loopmode:"):
                S.loop = to_int(a.split(":")[1], S.loop, 0, 5); return "OK"
            return "OK"
        if lc == "getmaxvolume":
            return "100"
    # unknown: ONLY read-only commands (get…, multiroom:get…, without arguments, no accounts) from the real device
    if not re.fullmatch(r"(multiroom:)?get\w{1,60}", c) or SECRET_ACT.search(c):
        return "OK" if not lc.startswith("get") else "unknown command"
    f = os.path.join(TPL, "http_" + c.replace(":", "_") + ".txt")
    if os.path.exists(f):
        return tread(os.path.basename(f))
    if c in NEG_CACHE: return NEG_CACHE[c]
    try:
        ctx = ssl._create_unverified_context()   # WiiM devices use self-signed certificates
        r = urllib.request.urlopen(f"https://{SOURCE}/httpapi.asp?command=" + urllib.parse.quote(c, safe=":"),
                                   context=ctx, timeout=3).read(200_000).decode("utf-8", "replace")
    except Exception as e:
        log("template fetch failed", c, e); return "unknown command"
    log("template fetched", c)
    if SECRET_DATA.search(r):
        log("template discarded (account data)", c); return "unknown command"
    if r.strip() in ("", "Failed", "unknown command"):
        if len(NEG_CACHE) < 500: NEG_CACHE[c] = r      # remember failures in memory only
    elif len(os.listdir(TPL)) < MAX_TEMPLATES:
        open(f, "w").write(r)
    return patch(r)


class Api(Guarded, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20

    def _cmd(self, body=None):
        q = parse_qs(urlparse(self.path).query)
        c = (q.get("command") or [""])[0]
        if body and not c:
            c = (parse_qs(body).get("command") or [body])[0]
        log("API", c[:300])
        try: out = httpapi(c)
        except Exception as e: log("ERROR API", c, repr(e)); out = "Failed"
        b = out.encode(); self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if not self.host_ok(): return
        if urlparse(self.path).path.endswith("httpapi.asp"): return self._cmd()
        log("HTTPS GET unknown", self.path); self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()

    def do_POST(self):
        if not self.host_ok(): return
        n = content_length(self.headers)
        if n is None or n > MAX_BODY:
            self.close_connection = True
            self.send_response(400 if n is None else 413); self.send_header("Content-Length", "0"); self.end_headers(); return
        b = self.rfile.read(n).decode("utf-8", "replace")
        log("HTTPS POST", self.path, b[:500]); return self._cmd(b)


# ---------------------------------------------------------------- SSDP
SSDP_ADDR = ("239.255.255.250", 1900)
LOC = f"http://{IP}:{UPNP_PORT}/description.xml"
TYPES = ["upnp:rootdevice", f"uuid:{UUIDD}", "urn:schemas-upnp-org:device:MediaRenderer:1",
         "urn:schemas-upnp-org:service:AVTransport:1", "urn:schemas-upnp-org:service:RenderingControl:1",
         "urn:schemas-upnp-org:service:ConnectionManager:1", "urn:schemas-wiimu-com:service:PlayQueue:1"]


def usn(t): return f"uuid:{UUIDD}" if t.startswith("uuid:") else f"uuid:{UUIDD}::{t}"


def ssdp_reply(st, addr, sock):
    msg = (f"HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nLOCATION: {LOC}\r\nSERVER: Linux/2.6.21 https 3.0\r\nST: {st}\r\n"
           f"MAC: {MAC}\r\nVER: 1.0.0\r\nBOOTID.UPNP.ORG: {BOOTID}\r\nUSN: {usn(st)}\r\nEXT:\r\n\r\n")
    sock.sendto(msg.encode(), addr)


SEEN = set()


def ssdp_loop():
    while True:
        try:
            rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)   # other UPnP software may also listen on 1900
            rx.bind(("", 1900))
            rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(SSDP_ADDR[0]) + socket.inet_aton(IP))
            break
        except OSError as e:
            log("SSDP setup failed, retrying in 10 s", repr(e)); time.sleep(10)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        try: ssdp_once(rx, tx)
        except Exception as e: log("SSDP error", repr(e)); time.sleep(1)


def ssdp_once(rx, tx):
    data, addr = rx.recvfrom(4096)
    t = data.decode("utf-8", "replace")
    if not t.startswith("M-SEARCH"): return
    st = (re.search(r"^ST:\s*(.+?)\s*$", t, re.M | re.I) or [None, ""])[1]
    if (addr[0], st) not in SEEN and addr[0] != IP and len(SEEN) < 1000:
        SEEN.add((addr[0], st)); log("SSDP search", addr[0], st)
    if st in ("ssdp:all",):
        for ty in TYPES: ssdp_reply(ty, addr, tx)
    elif st == "ssdp:wiimudevice":
        ssdp_reply("urn:schemas-upnp-org:device:MediaRenderer:1", addr, tx)
    elif st in TYPES:
        ssdp_reply(st, addr, tx)


def ssdp_alive_loop():
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(IP))
    while True:
        for nt in TYPES:
            msg = (f"NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nCACHE-CONTROL: max-age=1800\r\nLOCATION: {LOC}\r\n"
                   f"NT: {nt}\r\nNTS: ssdp:alive\r\nSERVER: Linux/2.6.21 https 3.0\r\nUSN: {usn(nt)}\r\nBOOTID.UPNP.ORG: {BOOTID}\r\n\r\n")
            try: tx.sendto(msg.encode(), SSDP_ADDR)
            except Exception as e: log("SSDP alive error", repr(e)); break
        time.sleep(60)


def ssdp_byebye():
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for nt in TYPES:
        tx.sendto((f"NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nNT: {nt}\r\nNTS: ssdp:byebye\r\nUSN: {usn(nt)}\r\n\r\n").encode(), SSDP_ADDR)


# ---------------------------------------------------------------- start
def main():
    import signal; signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    cert = os.path.join(STATE, "cert.pem"); key = os.path.join(STATE, "key.pem")
    if not os.path.exists(cert):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-subj", "/CN=speaker-twin",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
    # only on the LAN address (not VPN/docker interfaces)
    up = LimitedServer((IP, UPNP_PORT), UPnP)
    api = LimitedServer((IP, HTTPS_PORT), Api)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(cert, key)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    api.socket = ctx.wrap_socket(api.socket, server_side=True, do_handshake_on_connect=False)
    for f in (up.serve_forever, api.serve_forever, ssdp_loop, ssdp_alive_loop, poll_loop):
        threading.Thread(target=f, daemon=True).start()
    MPV.start()
    log(f'started as "{NAME}" {IP} uuid {UUID24}, UPnP :{UPNP_PORT}, HTTPS :{HTTPS_PORT}')
    try:
        while True: time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        ssdp_byebye()
        if MPV.p: MPV.p.terminate()


if __name__ == "__main__":
    main()
