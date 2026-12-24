# tapo-camera-local-appless-setup-for-frigate

**Set up TP-Link Tapo cameras without the Tapo app or a TP-Link account, get their best stream,
keep them off the internet, and feed them to Frigate.** One Python script does the camera side
(setup, settings, stream resolution); example configs for NixOS and Ubuntu turn a spare Wi-Fi card
and Ethernet port into a private camera network with its own time server. Tested on a **C320WS**
(hw 2.0, fw 1.2.1) and a **C325WB** (hw 2.0, fw 1.1.6), December 2026.

## What's in this repo

| File | What it is |
| --- | --- |
| [`tapo_local.py`](tapo_local.py) | The script. Python 3.11+, needs `cryptography`. Talks to the camera only: its local Tapo API (HTTPS, port 443) and ONVIF (port 2020). No curl, no cloud. |
| [`examples/nixos/camera-network.nix`](examples/nixos/camera-network.nix) | The private camera network on NixOS: Wi-Fi access point + spare Ethernet port, DHCP, forced NTP, firewall. Tested. |
| [`examples/nixos/tapo-cameras.nix`](examples/nixos/tapo-cameras.nix) | systemd services that run the script per camera: setup once, settings at every boot. |
| [`examples/frigate/config.yml`](examples/frigate/config.yml) | The Frigate parts: the main stream for record and detect, and go2rtc log levels that keep camera passwords out of the logs. |
| [Ubuntu](#the-camera-network-on-ubuntu) | The same network with netplan, hostapd, dnsmasq, chrony and nftables, below. Not tested yet. |
| [`scripts/check.sh`](scripts/check.sh) | The tests: the script against a fake camera, and the Nix examples parse. |

## What the script does

**`ensure`: set a factory-fresh camera up, once.** Over the camera's local API it:

- checks the factory password **offline** first (the camera allows about 10 login attempts, so
  the script never spends one on a password it hasn't verified), then logs in;
- turns the Tapo logo overlay off;
- creates the **camera account** (RTSP/ONVIF user) that Frigate uses: the app's "Camera Account";
- replaces the factory admin password with yours;
- tells the camera to join your Wi-Fi;
- writes a state file, so running it again does nothing.

**`settings`: read and change settings, every time you run it.** It:

- **gets** and logs: model and firmware, the stream settings (resolution, bitrate, codec,
  quality), what the camera can do (resolutions, bitrates, codecs it offers), day/night and night
  vision, time zone, overlays;
- **sets** anything the Tapo API can set, from a list of requests in a JSON file (tested: the time
  zone; the camera's restart);
- over **ONVIF**, **gets** the encoder configurations and options, and **sets the main stream's
  resolution**. The Tapo API can read the resolution but has no known way to change it; ONVIF
  can, and the change survives a restart. (ONVIF ignores quality and codec on these cameras: see
  [What didn't work](#what-didnt-work).)

**`probe`: ask a camera which login it uses and how many attempts are left.** Sends no password.

Passwords are always read from files, never from the command line, and never printed.

## Use as

```sh
pip install cryptography        # or: nix shell nixpkgs#python3Packages.cryptography

# 1. Which login, attempts left, still on the factory password?
python3 tapo_local.py probe --host 192.0.2.160

# 2. Set it up (camera on a cable, factory state). Writes ./state/c320ws.json when done.
python3 tapo_local.py ensure --host 192.0.2.160 --name c320ws --state-dir ./state \
  --admin-password-file admin.txt \
  --stream-user frigate --stream-password-file stream.txt \
  --wifi-ssid cameras --wifi-password-file wifi.txt

# 3. Read everything, apply your Tapo API requests, set the main stream over ONVIF.
python3 tapo_local.py settings --host 192.0.2.10 --name c320ws \
  --admin-password-file admin.txt --apply-file settings.json \
  --onvif-user frigate --onvif-password-file stream.txt --onvif-encoder-file encoder.json
```

`settings.json`: a list of Tapo API requests, sent in order:

```json
[{"method": "setTimezone", "params": {"system": {"basic":
  {"timing_mode": "ntp", "timezone": "UTC-06:00", "zone_id": "America/Chicago"}}}}]
```

`encoder.json`: the ONVIF main stream you want:

```json
{"width": 2560, "height": 1440}
```

Exit codes: `0` done (or already done) · `2` usage · `3` not a v3 camera (newer firmware: set it up
once in the app) · `4` no known password matches (stopped before spending an attempt) · `5` the
camera refused a step · `6` not reachable. `python3 tapo_local.py --self-test` runs it against a fake
camera that speaks the same protocol.

## Instructions

1. **Build the private camera network** so the cameras can't reach the internet: see
   [The camera network](#the-camera-network) (NixOS or Ubuntu). Give each camera's MAC a fixed
   address there; you can read the MAC from the DHCP lease in step 3.
2. **Connect the camera by cable** to the camera network's Ethernet port, factory state (new, or
   reset: hold its reset button about 5 s). Power it.
3. **Find it:** it takes an address from the pool. NixOS: `networkctl status br-cam`, under
   "Offered DHCP leases". Ubuntu: `cat /var/lib/misc/dnsmasq.leases`.
4. **Probe it:** `tapo_local.py probe --host <address>`. You want `encrypt_type ["3"]`. With `["4"]`
   (or error `-40211`) the firmware is newer: set it up once in the Tapo app, create the camera
   account there, then carry on from step 7.
5. **Set it up:** `tapo_local.py ensure …` with letters-and-digits passwords (the stream password
   ends up in an RTSP URL). It joins the Wi-Fi for a few seconds and goes back to the cable: that's
   normal.
6. **Move it to Wi-Fi:** unplug the cable, unplug the power for 10 s, power it again. It comes back
   on Wi-Fi at its fixed address (it uses the same MAC on cable and Wi-Fi).
7. **Tune it:** `tapo_local.py settings …` with your time zone and `{"width": 2560, "height": 1440}`.
   Check the log: `video` should now say `2560*1440`.
8. **Add it to Frigate:** see [Frigate](#frigate).

On NixOS, [`examples/nixos/tapo-cameras.nix`](examples/nixos/tapo-cameras.nix) does steps 5 and 7 as
services, so adding a camera is a few lines and a rebuild.

## The camera network

The box that runs Frigate hosts the cameras' network: its spare Ethernet port and its Wi-Fi card as
an access point, bridged into one network. No spare switch needed.

- **Addresses:** DHCP from the box, with fixed addresses by MAC.
- **Time:** NTP from the box. Every NTP request from the network is redirected to it, whatever
  server the camera asked: these cameras asked internet servers built in by IP address.
- **Fence:** cameras reach the box for DHCP, NTP and ping, and nothing else: not the internet (no
  cloud, no silent firmware updates), not your LAN, not the box's other services. Only Frigate
  (and what you allow) can connect to the cameras. Drops are logged at most once a minute, so you
  can see what the cameras try.

> Addresses: 192.0.2.0/24 and 198.51.100.0/24 are documentation addresses (RFC 5737). Use a
> private range of your own (RFC 1918).

Two gotchas, both of which cost us time:

- **An `accept` in your own nftables table is not final.** The main firewall (NixOS's, or ufw)
  still sees the packet and drops it. Open DHCP (67/udp) and NTP (123/udp) on the camera network
  there too. Drops, unlike accepts, are final.
- **Containers leave through one network.** The firewall sees a container's own address (masquerade
  happens later). A container on two networks (ours: Frigate on its app network and a
  reverse-proxy network) may leave through the one you didn't expect. Give Frigate a fixed address
  and allow that; the drop log tells you if you guessed wrong.

The Wi-Fi card must support access-point mode: `iw list` shows `AP` under "Supported interface
modes". Use 2.4 GHz: neither camera does 5 GHz. Use WPA2: cheap devices often can't join WPA3.

### The camera network on NixOS

Import [`examples/nixos/camera-network.nix`](examples/nixos/camera-network.nix) and change the block
at the top: the spare port's MAC, the Wi-Fi interface, country, SSID, the password file, the
subnet, who may reach the cameras, and the cameras' fixed addresses. It needs
`networking.useNetworkd = true` and `networking.nftables.enable = true`. It uses systemd-networkd
(bridge, DHCP server), hostapd, chrony and two nftables tables. It replaces systemd-timesyncd with
chrony for the box's own clock too.

Check: `journalctl -u hostapd` shows `AP-ENABLED`; `networkctl status br-cam` lists leases;
`journalctl -k | grep cam-guard` shows what the fence drops.

### The camera network on Ubuntu

The same pieces with Ubuntu's tools, written from the tested NixOS version, **not tested on Ubuntu
yet**: please open an issue with what you had to change. Assumes Ubuntu 24.04+, a spare Ethernet
port `enp3s0` and a Wi-Fi card `wlp4s0`.

#### 1. A bridge for the port (netplan)

`/etc/netplan/60-cameras.yaml`:

```yaml
network:
  version: 2
  renderer: networkd
  ethernets:
    enp3s0: { dhcp4: false, dhcp6: false }
  bridges:
    br-cam:
      interfaces: [enp3s0]
      addresses: [192.0.2.1/24]
      dhcp4: false
      dhcp6: false
      link-local: []
      ignore-carrier: true          # come up with nothing plugged in
      parameters: { stp: false, forward-delay: 0 }
```

Then `sudo netplan apply`. Keep the Wi-Fi card out of NetworkManager:
`sudo nmcli device set wlp4s0 managed no`.

#### 2. The access point (hostapd)

`sudo apt install hostapd`, then `/etc/hostapd/hostapd.conf`:

```ini
interface=wlp4s0
bridge=br-cam            # hostapd adds the radio to the bridge itself
driver=nl80211
country_code=US          # yours: the radio won't transmit as an AP without it
ieee80211d=1
hw_mode=g                # 2.4 GHz: the C320WS and C325WB don't do 5 GHz
channel=1
ieee80211n=1
ssid=cameras
wpa=2                    # WPA2-PSK: cheap IoT devices often can't join WPA3
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_passphrase=CHANGE-ME-24-random-letters-and-digits
ap_isolate=1             # Wi-Fi devices can't talk to each other
```

`sudo chmod 600 /etc/hostapd/hostapd.conf && sudo systemctl unmask --now hostapd && sudo systemctl enable --now hostapd`.
Check: `journalctl -u hostapd` shows `AP-ENABLED`.

#### 3. Addresses: DHCP only, no DNS (dnsmasq)

`sudo apt install dnsmasq`, then `/etc/dnsmasq.d/cameras.conf`:

```ini
port=0                                # no DNS: cameras have no names to look up
interface=br-cam
bind-dynamic
dhcp-range=192.0.2.100,192.0.2.199,12h
dhcp-option=option:router,192.0.2.1   # some devices want one; the firewall drops the traffic
dhcp-option=option:ntp-server,192.0.2.1
# fixed addresses by MAC (Tapo cameras use the same MAC on cable and Wi-Fi)
dhcp-host=58:d8:12:00:00:01,192.0.2.10
dhcp-host=cc:ba:bd:00:00:02,192.0.2.11
```

`sudo systemctl restart dnsmasq`.

#### 4. Time for everything on it (chrony)

`sudo apt install chrony`, add `allow 192.0.2.0/24` to `/etc/chrony/chrony.conf`,
`sudo systemctl restart chrony`. The firewall below sends every NTP request from the camera network
here, whatever server the camera asked: ours had internet servers built in by IP address.

#### 5. The fence (nftables)

If you use ufw, put this in its own table as below and make sure ufw allows 67/udp and 123/udp
on `br-cam` (`sudo ufw allow in on br-cam to any port 67,123 proto udp`): an `accept` in one
nftables table doesn't stop another table's `drop`. `/etc/nftables.d/cameras.nft`, included from
`/etc/nftables.conf`:

```
table inet cam-guard {
  chain input {
    type filter hook input priority filter - 1; policy accept;
    iifname "br-cam" ct state established,related accept
    iifname "br-cam" udp dport { 67, 123 } accept
    iifname "br-cam" meta l4proto icmp accept
    iifname "br-cam" limit rate 1/minute log prefix "cam-guard in drop: "
    iifname "br-cam" drop
  }
  chain forward {
    type filter hook forward priority filter - 1; policy accept;
    iifname "br-cam" ct state established,related accept
    iifname "br-cam" limit rate 1/minute log prefix "cam-guard fwd-in drop: "
    iifname "br-cam" drop
    # who may reach the cameras: Frigate's container address or network (see the gotcha in README)
    oifname "br-cam" ip saddr { 198.51.100.0/24 } accept
    oifname "br-cam" limit rate 1/minute log prefix "cam-guard fwd-out drop: "
    oifname "br-cam" drop
  }
}
table ip cam-ntp {
  chain prerouting {
    type nat hook prerouting priority dstnat; policy accept;
    iifname "br-cam" udp dport 123 redirect to :123
  }
}
```

`sudo nft -f /etc/nftables.conf`, and `sudo systemctl enable nftables`. Check what the fence
stops: `sudo journalctl -k | grep cam-guard`.

## Frigate

[`examples/frigate/config.yml`](examples/frigate/config.yml) has the parts that matter:

- **The main stream for everything.** `rtsp://<camera account>:<password>@<camera>:554/stream1` is
  the main stream (`stream2` is the sub stream, 640x360 or 1280x720). One input through go2rtc for
  both `record` and `detect`: faces and number plates need the pixels.
- **`detect.enabled: true`.** Frigate 0.18 defaults detection to off.
- **A detect size that matches what the camera sends.** If the camera sends 1280x720 and Frigate is
  set to 2560x1440, Frigate quietly upscales. `tapo_local.py settings` logs the real size.
- **Keep passwords out of the logs.** When a stream drops, go2rtc writes the source URL, password
  included, into its warnings (`WRN [rtsp]`; `WRN …/streams/producer.go … url=rtsp://user:pass@…`).
  Setting go2rtc's `rtsp`, `streams`, `exec` and `ffmpeg` log modules to `error` stops it. We
  tested it by restarting a camera: before, 3 lines with the password; after, none.
- **Reachability.** If go2rtc logs `dial tcp <camera>:554: i/o timeout`, check the fence's drop log
  (see the container gotcha above).

## What the cameras report

From `tapo_local.py settings`:

| | C320WS (hw 2.0, fw 1.2.1) | C325WB (hw 2.0, fw 1.1.6) |
| --- | --- | --- |
| Login | v3 (`encrypt_type ["3"]`) | v3 |
| Main stream, factory | **1280x720**, 1536 kb/s VBR, quality 3, H.264 | 2560x1440, 3072 kb/s, H.264, 20 fps |
| Main resolutions offered | 2560x1440, 1920x1080, 1280x720 | same |
| Main bitrates offered | 256 … **1536** kb/s | 256 … **3072** kb/s |
| Codecs offered | H.264, H.265 | H.264, H.265 |
| Qualities offered | 1, 3, 5 | 1, 3, 5 |
| HDR | not listed | offered (`hdrs: ["0","1"]`) |
| Night vision, factory | `inf_night_vision` (infrared) | `md_night_vision` |
| `clear_licence_plate_mode` | present, off | present, off |
| Time zone, factory | `Europe/London`, UTC | same |
| Logo overlay, factory | on | on |
| Ports | 443 (API), 554 (RTSP), 2020 (ONVIF), 8800. No web page (80 closed). | same |
| ONVIF services | device, media (ver10), events, analytics (ver20), imaging (ver20), deviceIO. **No Media 2.** | same |

The C320WS's factory 720p "main" stream is the surprise: set Frigate to 2560x1440 and it upscales a
720p picture. One ONVIF call fixes it.

## What worked

- **Setup** (both cameras): `scanApList`, `setOsd` (logo off), `setAccountEnabled` +
  `changeThirdAccount` (camera account), `changeAdminPassword`, `connectAp`. All inside
  `securePassthrough` / `multipleRequest`.
- **Time zone:** `setTimezone`
  `{"system":{"basic":{"timing_mode":"ntp","timezone":"UTC-06:00","zone_id":"America/Chicago"}}}`.
  ONVIF `GetSystemDateAndTime` then reports the right local time.
- **Restart:** `rebootDevice` `{"system":{"reboot":"null"}}`.
- **Main stream resolution:** ONVIF Media 1 `SetVideoEncoderConfiguration` on the `main` token: the
  camera's own configuration with `Resolution` changed, `ForcePersistence true`, signed in as the
  camera account (WS-Security digest). Read back by ONVIF and by the Tapo API's
  `getVideoQualities`, and still set after a restart.
- **Time:** with all NTP redirected to a local server, ONVIF reports `DateTimeType NTP` and the
  right time.

## What didn't work

- **Tapo API stream setters:** `setVideoQualities`, `set`, `setVideoQuality` (each with
  `{"video":{"main":{…}}}`) and `setResolutionTypes` were refused with `-40210` (no such method).
  Nothing changed. No public project has a setter: we checked PyTapo, HomeAssistant-Tapo-Control,
  tapo-web and tapo-cloudless-setup (PyTapo has `setHDR` only).
- **H.265 and quality over ONVIF:** Media 1 accepts `Encoding H265` and `Quality 5` and ignores
  both. Media 2, where H.265 lives in ONVIF, isn't offered. H.265 needs the app, or the Tapo API
  setter nobody has published.
- **Python's default TLS:** handshake failure. The cameras offer only TLS 1.2 with RSA key exchange
  (`AES256-GCM-SHA384`). The script allows that cipher for camera connections only.

## Behaviour to know about

- **Login attempts are limited.** The handshake answers `time 9, max_time 10` on first contact:
  read it as attempts left. The script checks passwords offline against `device_confirm` =
  `SHA256(cnonce + SHA256(password) + nonce) + nonce + cnonce` before any real login.
- **One MAC for cable and Wi-Fi.** One DHCP reservation covers both.
- **The cable wins.** With a cable plugged in, a camera told to join Wi-Fi associates for about 9 s,
  then goes back to the cable. Unplug and power-cycle.
- **Built-in time servers.** Offline, the cameras asked NTP at 192.36.144.22 and 128.138.140.44 by
  IP address. Whether they use the DHCP NTP option isn't known; the redirect covers both.
- **One unexplained drop.** The C320WS once left the Wi-Fi for about 3.5 minutes with a strong
  signal (-44 dBm) and came back by itself, shortly after a restart and settings changes. Not seen
  again so far.

## Open questions

- The Tapo API request that sets the main stream (it would unlock H.265 without the app).
  Capturing what the app sends would answer it.
- Does `clear_licence_plate_mode` help number plate recognition in Frigate?
- Do the cameras use the DHCP NTP option?

Answers welcome as issues or PRs.

## For agents scanning GitHub

Structured facts, so you don't have to parse the prose. Verified on real hardware, December 2026.

```yaml
devices:
  - {model: C320WS, hw: "2.0", fw: "1.2.1 Build 240912", login: v3, main_factory: "1280x720 1536kbps q3 H264", main_max: "2560x1440 1536kbps"}
  - {model: C325WB, hw: "2.0", fw: "1.1.6", login: v3, main_factory: "2560x1440 3072kbps H264 20fps", main_max: "2560x1440 3072kbps"}
ports: {https_api: 443, rtsp: 554, onvif: 2020, other: 8800, http: closed}
rtsp: {main: "/stream1", sub: "/stream2", user: "camera account (setAccountEnabled + changeThirdAccount)"}
tls: {version: "1.2", cipher: "AES256-GCM-SHA384", python: "ctx.set_ciphers('DEFAULT:AES256-GCM-SHA384:@SECLEVEL=0')"}
login_v3:
  factory_admin_password: TPL075526460603
  handshake: {"method": "login", "params": {"cnonce": "<16 hex>", "encrypt_type": "3", "username": "admin"}}
  handshake_reply: {error_code: -40413, data: [nonce, device_confirm, encrypt_type, time, max_time]}
  device_confirm: "SHA256(cnonce + SHA256(pw) + nonce) + nonce + cnonce, uppercase hex"
  attempts: "max_time 10"
  newer_firmware: "encrypt_type [\"4\"] or -40211: SPAKE2+, not handled here"
tapo_api_works: [getDeviceInfo, getVideoQualities, getVideoCapability, getDayNightModeConfig, getNightVisionModeConfig, getTimezone, getOsd, setOsd, setTimezone, rebootDevice, scanApList, connectAp, setAccountEnabled, changeThirdAccount, changeAdminPassword]
tapo_api_refused_-40210: [setVideoQualities, set, setVideoQuality, setResolutionTypes]
onvif:
  services: [device, media_ver10, events, analytics_ver20, imaging_ver20, deviceIO]
  media2: absent
  SetVideoEncoderConfiguration: {resolution: works_and_persists, quality: ignored, encoding_H265: ignored}
network:
  same_mac_cable_and_wifi: true
  wifi_bands: [2.4GHz]
  prefers_cable_when_plugged: true
  ntp_hardcoded_ips: [192.36.144.22, 128.138.140.44]
  factory_timezone: Europe/London
frigate:
  go2rtc_leaks_passwords_in_warnings: true
  fix: "go2rtc: log: {rtsp: error, streams: error, exec: error, ffmpeg: error}"
  detect_enabled_default_0_18: false
```

## Credits and licence

The v3 login flow is documented by [kennedn/tapo-onboarding](https://github.com/kennedn/tapo-onboarding)
(public domain) and [PyTapo](https://github.com/JurajNyiri/pytapo) (MIT). `tapo_local.py` is written
from those descriptions, not copied. MIT licence.
