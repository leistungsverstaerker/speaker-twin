# speaker-twin

**Use your Linux PC as a playback device in the WiiM Home app.**

speaker-twin makes a Linux PC show up in the WiiM Home app (desktop and phone) next to your WiiM devices.
Pick it like any other WiiM device, and the music plays through the PC's own speakers or monitor
(mpv → PipeWire default output). The app's volume slider, play/pause, next/previous and seeking work as usual.

> **Unofficial project.** Not affiliated with, endorsed or supported by WiiM or Linkplay Technology Inc.
> "WiiM" is used only to describe compatibility. Use at your own risk.

## What works, what doesn't

| Works (tested) | Does not work |
| --- | --- |
| WiiM Radio (the stream URL comes from the app; song titles from the stream) | Qobuz, TIDAL, Amazon Music, YouTube Music … — a real device logs in and streams itself |
| Radio Paradise (resolved via its public API) | Spotify Connect, AirPlay, Bluetooth |
| Your own music from the WiiM Home desktop app (Folders / My Library) | Grouping with real WiiM devices (multiroom) |
| Volume, mute, play/pause, next/previous, seek | Device settings (EQ, inputs, firmware) |
| Control from the desktop app and the phone app at the same time | |

Tested on 2026-12-19 with Linux Mint and a fresh Ubuntu 26.04, WiiM Home desktop app 0.2.12.9 and the phone app,
templates taken from a WiiM Amp Ultra (firmware Linkplay.5.2.833833).

## Requirements

- Linux with systemd, PipeWire and Avahi (any current desktop distribution)
- Python ≥ 3.9 (standard library only), `mpv`, `openssl`, `curl`
- **A real WiiM device in the same network.** speaker-twin answers the app with recorded responses of your own
  device (`fetch-templates.sh`), so you need one WiiM device once. It is only read from, never changed.
- Ports 443/tcp and 59152/tcp free on the PC (the apps expect them), see [Ports and firewall](#ports-and-firewall)
- A fixed IP for the PC (DHCP reservation in your router): the address is announced at start-up
- The WiiM device the templates come from should stay reachable (missing read-only answers are fetched from it)

```bash
sudo apt install mpv avahi-daemon avahi-utils openssl curl python3            # Debian / Ubuntu / Mint
sudo dnf install mpv avahi avahi-tools openssl curl python3                    # Fedora
sudo pacman -S --needed mpv avahi openssl curl python && sudo systemctl enable --now avahi-daemon   # Arch
```

## Install

```bash
git clone https://github.com/leistungsverstaerker/speaker-twin.git
cd speaker-twin
./fetch-templates.sh 192.168.1.50      # IP of your own WiiM device (WiiM app → device → settings → device info)
./install.sh --name "Office PC"        # name shown in the app; asks for sudo (systemd service + Avahi record)
```

`install.sh` ends with a check; all lines ✓ means it works. The PC now appears in the WiiM Home app.

- Check again: `./install.sh --check`
- Rename: run `./install.sh --name "New name"` again (without `--name` the installed name is kept)
- Uninstall: `./install.sh --remove` (then delete the folder)
- New templates (e.g. after a firmware update of your WiiM): `./fetch-templates.sh <IP> --replace`, then `./install.sh`
- Update: `git pull`, then `./install.sh`

The service starts with the system and also starts your user's service manager, so PipeWire runs even before you
log in. Sound goes to your default PipeWire output. On a desktop with autologin this just works; if nobody is logged
in, your user may need to be in the `audio` group to get the sound card (otherwise PipeWire offers only a dummy output).

### Ports and firewall

| Port | Used for |
| --- | --- |
| 443/tcp | HTTPS API (`httpapi.asp`) |
| 59152/tcp | UPnP control and events |
| 1900/udp | SSDP discovery |
| 5353/udp | mDNS (Avahi) |

If a firewall is active (e.g. firewalld on Fedora, ufw), open these for your LAN, e.g.
`sudo firewall-cmd --permanent --add-port={443,59152}/tcp --add-port=1900/udp --add-service=mdns && sudo firewall-cmd --reload`.
If port 443 is already used (a web server, Docker), the service keeps restarting: free the port — the WiiM apps
always use 443, so `SPEAKER_TWIN_HTTPS` (below) only helps for testing.

### Settings

`--name` and `--source` are options of `install.sh` (kept on later runs). The others go into the systemd unit
(`sudo systemctl edit speaker-twin`, `[Service]` → `Environment=…`):

| Variable | Meaning |
| --- | --- |
| `SPEAKER_TWIN_NAME` | device name — `install.sh --name "…"` |
| `SPEAKER_TWIN_SOURCE` | IP of the real WiiM device to fetch missing read-only answers from (default: the template device) — `install.sh --source <IP>`. It also selects the network interface: speaker-twin uses the PC address that routes to it |
| `SPEAKER_TWIN_VOL` | force a start volume (0–100); default: the last volume |
| `SPEAKER_TWIN_HTTPS` | HTTPS port (default 443) |

## The WiiM Home app on Linux

speaker-twin does not need the desktop app — the phone app is enough. If you want the desktop app on Linux too,
see the community projects [clauded/wha-linux](https://github.com/clauded/wha-linux) and
[grantcolin/wiim_home_linux](https://github.com/grantcolin/wiim_home_linux). Both run the official app natively.

## How it works

- **Discovery:** answers SSDP like a WiiM device and announces `_linkplay._tcp` via Avahi (the phone app needs mDNS).
- **Control:** UPnP AVTransport / RenderingControl / PlayQueue on port 59152 (with GENA events, so the apps update
  instantly) and the HTTPS `httpapi.asp` API on port 443.
- **Identity:** responses come from `templates/` (your own device); its uuid, MAC, name and IP are replaced by the PC's.
  Missing read-only answers are fetched once from that device and cached. Account requests are never forwarded
  or stored — speaker-twin answers them itself ("not logged in").
- **Playback:** mpv via its IPC socket, to the PipeWire default output. Queues, Radio Paradise station refills and
  ICY song titles are handled by speaker-twin.

## Security

- Runs as your user with only `CAP_NET_BIND_SERVICE` (for port 443). The systemd unit hides your home directory except
  this folder (read-only) and `templates/`, `state/`, `/run/user/<uid>`; system read-only, syscall filter.
  `systemd-analyze security speaker-twin` rates it OK.
- HTTP(S) listens only on the LAN address (not on VPN or container interfaces); SSDP (udp 1900) and the Avahi record
  are on all interfaces. The `Host` header must be the PC's IP or host name (against DNS rebinding).
- Accepts only `http(s)` URLs whose host resolves and is not loopback/link-local; mpv runs without config, scripts or
  yt-dlp. mpv resolves the name again itself and follows entries of `.m3u`/`.pls` playlists, so this is a filter
  against mistakes and simple abuse, not a sandbox — the systemd sandbox is the real boundary.
- Limits request size (1 MB), metadata (64 KB), connection time (30 s), connections (48, 16 per other host) and event
  subscriptions (64, 4 per host and service); events go only to the subscriber's own address; TLS ≥ 1.2.
- Forwards only read-only requests to your WiiM device, never account requests; answers that look like account data
  are discarded. Control characters are escaped in the log.
- Like any UPnP renderer, **every device in your LAN can control it and make it fetch URLs.** Do not expose it to
  the internet.
- `templates/` and `state/` contain identifiers of your WiiM device and a TLS key — they are git-ignored; do not share them.

## Troubleshooting

| Problem | Look at |
| --- | --- |
| Device missing in the app | `./install.sh --check`; `journalctl -u speaker-twin -n 50`; same network/VLAN as the phone? |
| Phone app does not see it, desktop app does | `avahi-browse -rt _linkplay._tcp` — is the PC listed? |
| Selected, but silent | `pw-dump` / `pactl list sink-inputs` shows `mpv`? App volume at 0? System volume? |
| A station does not start | `grep -E 'PLAY|REJECTED|resolv' state/speaker-twin.log \| tail` |
| After a restart the app shows "No Music Selected" | expected — the queue is not kept; pick the station again |
| Service keeps restarting | `journalctl -u speaker-twin` — port 443 in use? templates missing? |
| Wrong network interface / IP | `./install.sh --source <IP of a WiiM device in the right network>` |

`state/speaker-twin.log` records every request (rotated at 5 MB). `VISIT` lines show other devices talking to it.

## Credits

Written by leistungsverstaerker with the help of an AI coding assistant (Claude by Anthropic); tested and reviewed
on real hardware. Contributions and test reports welcome — please mention which WiiM device your templates come from.

## License

MIT — see [LICENSE](LICENSE).
