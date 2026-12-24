"""Set up a TP-Link Tapo camera without the Tapo app or a TP-Link account, read and change its
settings, over the local network only. For cameras with the "v3" local login (tested: C320WS
hw 2.0 fw 1.2.1, C325WB hw 2.0 fw 1.1.6).

What it does, once per camera, over the camera's own local HTTPS API:
  1. logs in as `admin` with the factory password (the same on every v3 camera),
  2. turns the Tapo logo overlay off,
  3. creates the camera account Frigate uses for RTSP/ONVIF (the app's "Camera Account"),
  4. replaces the factory admin password with our own,
  5. tells the camera to join our Wi-Fi.
`settings` logs the camera's settings (stream quality, night vision, firmware) and applies the
Tapo API requests you list in a file, then logs what changed. It can also set the main stream's
resolution over ONVIF, which the Tapo API can't (no known setter).
It never contacts TP-Link. Passwords come from files (sops), never arguments or output.

Login attempts are limited (the C320WS said max_time 10), so before every real login the tool
checks the password offline against the camera's handshake (`device_confirm`), and stops if
neither the factory nor our password matches. A state file per camera makes reruns no-ops.

Protocol: the documented v3 flow, as in kennedn/tapo-onboarding (public domain, read 2026-12-23)
and PyTapo. Not copied: written here, tested against a fake camera (`--self-test`).

Usage:
  tapo_local.py probe  --host 192.0.2.10
  tapo_local.py ensure --host … --name c320ws --state-dir /var/lib/tapo-onboard \
      --admin-password-file F --stream-user frigate --stream-password-file F \
      --wifi-ssid cameras --wifi-password-file F
  tapo_local.py settings --host … --name c320ws --admin-password-file F [--apply-file F] \
      [--onvif-user frigate --onvif-password-file F --onvif-encoder-file F]
  tapo_local.py --self-test
Exit codes: 0 done (or already done), 2 usage, 3 not a v3 camera (use the app once),
4 no known password matches (don't retry: attempts are limited), 5 camera refused a step,
6 camera not reachable.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import ssl
import sys
import urllib.request
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

FACTORY_PASSWORD = "TPL075526460603"  # every v3 camera, until changed (kennedn/tapo-onboarding)
USER_AGENT = "Tapo CameraClient Android"
# The key the Tapo app encrypts the camera-account password with (from the app; public).
THIRD_ACCOUNT_KEY = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC4D6i0oD/Ga5qb//RfSe8MrPVI
rMIGecCxkcGWGj9kxxk74qQNq8XUuXoy2PczQ30BpiRHrlkbtBEPeWLpq85tfubT
UjhBz1NPNvWrC88uaYVGvzNpgzZOqDC35961uPTuvdUa8vztcUQjEZy16WbmetRj
URFIiWJgFCmemyYVbQIDAQAB
-----END PUBLIC KEY-----
"""

Post = Callable[[str, str, dict], dict]  # (url, body, headers) -> parsed JSON


class Stop(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


# ---- crypto helpers (uppercase hex, as the camera expects) ----

def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest().upper()


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest().upper()


def session_key(name: str, cnonce: str, nonce: str, hashed_key: str) -> bytes:
    return bytes.fromhex(hashlib.sha256(f"{name}{cnonce}{nonce}{hashed_key}".encode()).hexdigest()[:32])


def aes_encrypt(key: bytes, iv: bytes, text: str) -> str:
    p = padding.PKCS7(128).padder()
    data = p.update(text.encode()) + p.finalize()
    e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(e.update(data) + e.finalize()).decode()


def aes_decrypt(key: bytes, iv: bytes, b64: str) -> str:
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    data = d.update(base64.b64decode(b64)) + d.finalize()
    u = padding.PKCS7(128).unpadder()
    return (u.update(data) + u.finalize()).decode()


def load_key(pem_or_b64: str | bytes):
    raw = pem_or_b64.encode() if isinstance(pem_or_b64, str) else pem_or_b64
    if b"BEGIN" not in raw:  # the camera may send bare base64 DER
        raw = b"-----BEGIN PUBLIC KEY-----\n" + raw.strip() + b"\n-----END PUBLIC KEY-----\n"
    return serialization.load_pem_public_key(raw)


def rsa_encrypt(pem: str | bytes, text: str) -> str:
    return base64.b64encode(load_key(pem).encrypt(text.encode(), rsa_padding.PKCS1v15())).decode()


def confirms(password: str, cnonce: str, nonce: str, device_confirm: str) -> bool:
    """Offline: does `password` match the camera's handshake? Costs no login attempt."""
    return sha256(cnonce + sha256(password) + nonce) + nonce + cnonce == device_confirm


# ---- the camera session ----

def https_post(url: str, body: str, headers: dict) -> dict:
    # why: the camera's certificate is self-signed, and it sits on the private IoT network
    # (see README: a private camera network). There is no CA to check against.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # why: the C320WS offers only TLS 1.2 with RSA key exchange (AES256-GCM-SHA384), which
    # Python leaves out by default (handshake failure, 2026-12-23). Camera connections only.
    ctx.set_ciphers("DEFAULT:AES256-GCM-SHA384:AES128-GCM-SHA256:@SECLEVEL=0")
    req = urllib.request.Request(url, body.encode(), {"Content-Type": "application/json",
                                                      "User-Agent": USER_AGENT, **headers})
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        return json.loads(r.read())


class Camera:
    def __init__(self, host: str, post: Post = https_post):
        self.url = f"https://{host}"
        self.post = post

    def handshake(self) -> dict:
        """Login phase 1. Returns nonce, device_confirm, encrypt_type, attempts info."""
        self.cnonce = secrets.token_hex(8).upper()
        r = self.post(self.url, json.dumps({"method": "login", "params": {
            "cnonce": self.cnonce, "encrypt_type": "3", "username": "admin"}}), {})
        return (r.get("result") or {}).get("data") or {}

    def login(self, password: str, hs: dict) -> None:
        """Login phase 2, only after `confirms` said the password is right."""
        nonce = hs["nonce"]
        self.hashed_password = sha256(password)
        hashed_key = sha256(self.cnonce + self.hashed_password + nonce)
        digest = sha256(self.hashed_password + self.cnonce + nonce) + self.cnonce + nonce
        r = self.post(self.url, json.dumps({"method": "login", "params": {
            "cnonce": self.cnonce, "encrypt_type": "3", "digest_passwd": digest,
            "username": "admin"}}), {})
        res = r.get("result") or {}
        if r.get("error_code", 0) != 0 or "stok" not in res:
            raise Stop(5, f"login refused (error {r.get('error_code')})")
        self.stok, self.seq = res["stok"], int(res["start_seq"])
        self.lsk = session_key("lsk", self.cnonce, nonce, hashed_key)
        self.ivb = session_key("ivb", self.cnonce, nonce, hashed_key)

    def request(self, *requests: dict, check: bool = True) -> list[dict]:
        """Encrypted multipleRequest; returns each response. Raises on a refused step."""
        inner = json.dumps({"method": "multipleRequest", "params": {"requests": list(requests)}})
        body = json.dumps({"method": "securePassthrough",
                           "params": {"request": aes_encrypt(self.lsk, self.ivb, inner)}})
        tag = sha256(sha256(self.hashed_password + self.cnonce) + body + str(self.seq))
        r = self.post(f"{self.url}/stok={self.stok}/ds", body, {"Tapo_tag": tag, "Seq": str(self.seq)})
        self.seq += 1
        if r.get("error_code", 0) != 0:
            raise Stop(5, f"request refused (error {r.get('error_code')})")
        out = json.loads(aes_decrypt(self.lsk, self.ivb, r["result"]["response"]))
        responses = out["result"]["responses"]
        if check:
            for q, a in zip(requests, responses):
                if a.get("error_code", 0) != 0:
                    raise Stop(5, f"{q['method']} refused (error {a.get('error_code')})")
        return responses

    def legacy(self, method: str, params: dict) -> dict:
        return self.post(self.url, json.dumps({"method": method, "params": params}), {})


# ---- the steps ----

def scan(cam: Camera) -> tuple[list[dict], str | bytes]:
    """Wi-Fi networks the camera sees, and the key to encrypt passwords for it."""
    a = cam.request({"method": "scanApList", "params": {"onboarding": {"scan": {}}}}, check=False)[0]
    if a.get("error_code", 0) == 0:
        ob = a["result"]["onboarding"]
        return ob["ap_list"], ob["public_key"]
    # older firmware: unauthenticated scan, and the app's fixed key
    r = cam.legacy("scanApList", {"onboarding": {"scan": {}}})
    return r["result"]["onboarding"]["scan"]["ap_list"], THIRD_ACCOUNT_KEY


def ensure(cam: Camera, *, name: str, state_dir: Path, admin_pw: str, stream_user: str,
           stream_pw: str, ssid: str, wifi_pw: str, log=print) -> dict:
    state_file = state_dir / f"{name}.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if state.get("wifi_sent"):
        log(f"{name}: already set up ({state_file}); nothing to do")
        return state

    hs = cam.handshake()
    if "3" not in (hs.get("encrypt_type") or []):
        raise Stop(3, f"{name}: login type {hs.get('encrypt_type')} is not v3: set it up once in the Tapo app")
    if confirms(FACTORY_PASSWORD, cam.cnonce, hs["nonce"], hs["device_confirm"]):
        current = FACTORY_PASSWORD
    elif confirms(admin_pw, cam.cnonce, hs["nonce"], hs["device_confirm"]):
        current = admin_pw
    else:
        raise Stop(4, f"{name}: neither the factory nor our admin password matches; stopping "
                      "before a login attempt (reset the camera, or find its password)")
    cam.login(current, hs)
    log(f"{name}: logged in ({'factory' if current == FACTORY_PASSWORD else 'our'} password)")

    aps, key = scan(cam)
    ap = next((a for a in aps if a.get("ssid") == ssid), None)
    if ap is None:
        raise Stop(5, f"{name}: the camera can't see Wi-Fi {ssid!r} (sees {len(aps)} networks)")

    if current == FACTORY_PASSWORD:
        cam.request({"method": "setOsd", "params": {"OSD": {"logo": {
            "enabled": "off", "x_coor": "0", "y_coor": "9150"}}}})
        log(f"{name}: logo overlay off")
        cam.request(
            {"method": "setAccountEnabled", "params": {"user_management": {
                "set_account_enabled": {"enabled": "on", "secname": "third_account"}}}},
            {"method": "changeThirdAccount", "params": {"user_management": {"change_third_account": {
                "secname": "third_account", "passwd": md5(stream_pw), "old_passwd": "",
                "ciphertext": rsa_encrypt(THIRD_ACCOUNT_KEY, stream_pw), "username": stream_user}}}})
        log(f"{name}: camera account {stream_user!r} set")
        cam.request({"method": "changeAdminPassword", "params": {"user_management": {
            "change_admin_password": {
                "encrypt_type": "3", "secname": "root", "passwd": sha256(admin_pw),
                "old_passwd": cam.hashed_password, "ciphertext": rsa_encrypt(key, admin_pw),
                "username": "admin"}}}})
        log(f"{name}: admin password changed")
        state.update(account=stream_user, admin_changed=True)
        save(state_file, state)
        # new password, new session
        hs = cam.handshake()
        if not confirms(admin_pw, cam.cnonce, hs["nonce"], hs["device_confirm"]):
            raise Stop(5, f"{name}: the new admin password didn't take")
        cam.login(admin_pw, hs)

    connect = dict(ap, unique_key=1, password=rsa_encrypt(key, wifi_pw))
    try:
        cam.request({"method": "connectAp", "params": {"onboarding": {"connect": connect}}})
    except Stop:
        cam.legacy("connectAp", {"onboarding": {"connect": connect}})
    except OSError as e:  # the camera may drop the session as it switches networks
        log(f"{name}: no answer to connectAp ({e.__class__.__name__}); it is probably switching")
    log(f"{name}: told to join {ssid!r}")
    state.update(wifi_sent=True, ssid=ssid)
    save(state_file, state)
    return state


# ---- settings: read everything we care about; apply requests listed in a file ----

# What `settings` reads. Payloads as PyTapo sends them (MIT, read 2026-12-23). A camera that
# doesn't know a method answers -40210; that's reported, not fatal, so we learn what each model has.
READS = {
    "device": {"method": "getDeviceInfo", "params": {"device_info": {"name": ["basic_info"]}}},
    "video": {"method": "getVideoQualities", "params": {"video": {"name": ["main"]}}},
    "video_capability": {"method": "getVideoCapability",
                         "params": {"video_capability": {"name": ["main", "minor"]}}},
    "day_night": {"method": "getDayNightModeConfig", "params": {"image": {"name": "common"}}},
    "night_vision": {"method": "getNightVisionModeConfig", "params": {"image": {"name": ["switch"]}}},
    "timezone": {"method": "getTimezone", "params": {"system": {"name": ["basic"]}}},
    "osd": {"method": "getOsd", "params": {"OSD": {"name": ["logo", "date", "week", "font"],
                                                   "table": ["label_info"]}}},
}


def read_all(cam: Camera) -> dict:
    out = {}
    for key, req in READS.items():
        a = cam.request(req, check=False)[0]
        out[key] = a.get("result") if a.get("error_code", 0) == 0 else {"error_code": a.get("error_code")}
    return out


def settings(cam: Camera, *, name: str, admin_pw: str, apply: list[dict], log=print) -> dict:
    """Log the camera's settings; send each request in `apply`; log them again. Requests are
    plain Tapo API requests ({"method": …, "params": …}) kept in your config, so every
    change is reviewed and reapplied if the camera is reset and set up again."""
    hs = cam.handshake()
    if confirms(FACTORY_PASSWORD, cam.cnonce, hs.get("nonce", ""), hs.get("device_confirm", "")):
        raise Stop(4, f"{name}: still on the factory password; run `ensure` first")
    if not confirms(admin_pw, cam.cnonce, hs.get("nonce", ""), hs.get("device_confirm", "")):
        raise Stop(4, f"{name}: our admin password doesn't match; stopping before a login attempt")
    cam.login(admin_pw, hs)
    before = read_all(cam)
    for key, value in before.items():
        log(f"{name} {key}: {json.dumps(value, sort_keys=True)}")
    refused = []
    for req in apply:
        a = cam.request(req, check=False)[0]
        code = a.get("error_code", 0)
        log(f"{name} apply {req['method']} {json.dumps(req.get('params'), sort_keys=True)}: "
            f"{'ok' if code == 0 else f'refused ({code})'}")
        if code != 0:
            refused.append(f"{req['method']} ({code})")
    after = read_all(cam) if apply else before
    if apply:
        for key, value in after.items():
            if value != before[key]:
                log(f"{name} {key} now: {json.dumps(value, sort_keys=True)}")
    if refused:
        raise Stop(5, f"{name}: the camera refused {', '.join(refused)}")
    return after


# ---- ONVIF (port 2020, the camera account): the standard way to change the encoder ----

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "tr2": "http://www.onvif.org/ver20/media/wsdl",
}


def onvif_header(user: str, password: str, nonce: bytes | None = None, created: str | None = None) -> str:
    """WS-Security UsernameToken with a password digest (ONVIF Core 5.12)."""
    import datetime
    nonce = nonce or secrets.token_bytes(16)
    created = created or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    wss = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
    return (f'<s:Header><Security s:mustUnderstand="1" xmlns="{wss}wssecurity-secext-1.0.xsd">'
            f"<UsernameToken><Username>{user}</Username>"
            f'<Password Type="{wss}username-token-profile-1.0#PasswordDigest">{digest}</Password>'
            f'<Nonce EncodingType="{wss}soap-message-security-1.0#Base64Binary">'
            f"{base64.b64encode(nonce).decode()}</Nonce>"
            f'<Created xmlns="{wss}wssecurity-utility-1.0.xsd">{created}</Created>'
            "</UsernameToken></Security></s:Header>")


def onvif_call(url: str, user: str, password: str, body: str):
    import urllib.error
    import xml.etree.ElementTree as ET
    env = (f'<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="{NS["s"]}" '
           f'xmlns:trt="{NS["trt"]}" xmlns:tt="{NS["tt"]}" xmlns:tds="{NS["tds"]}" xmlns:tr2="{NS["tr2"]}">'
           f"{onvif_header(user, password)}<s:Body>{body}</s:Body></s:Envelope>")
    req = urllib.request.Request(url, env.encode(), {"Content-Type": "application/soap+xml; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return ET.fromstring(r.read())
    except urllib.error.HTTPError as e:  # SOAP faults come back as HTTP 400/500
        text = e.read().decode(errors="replace")
        try:
            reason = " ".join(t.strip() for t in ET.fromstring(text).itertext() if t.strip())
        except ET.ParseError:
            reason = text
        raise Stop(5, f"ONVIF {body[1:].split('>')[0].split()[0]} refused (HTTP {e.code}): {reason[:300]}")


def encoder_summary(c) -> dict:
    def g(path):
        e = c.find(path, NS)
        return e.text if e is not None else None
    return {"token": c.get("token"), "encoding": g("tt:Encoding"),
            "width": g("tt:Resolution/tt:Width"), "height": g("tt:Resolution/tt:Height"),
            "quality": g("tt:Quality"), "fps": g("tt:RateControl/tt:FrameRateLimit"),
            "bitrate": g("tt:RateControl/tt:BitrateLimit")}


def onvif_set_body(config, want: dict, media: str = "trt") -> str:
    """SetVideoEncoderConfiguration: the camera's own configuration, our values changed.
    Media 1 (trt) has no H.265; Media 2 (tr2) does, and has no ForcePersistence."""
    import copy
    import xml.etree.ElementTree as ET
    c = copy.deepcopy(config)
    c.tag = f"{{{NS[media]}}}Configuration"
    for key, path in (("width", "tt:Resolution/tt:Width"), ("height", "tt:Resolution/tt:Height"),
                      ("quality", "tt:Quality"), ("bitrate", "tt:RateControl/tt:BitrateLimit"),
                      ("encoding", "tt:Encoding")):
        if key in want and c.find(path, NS) is not None:
            c.find(path, NS).text = str(want[key])
    for prefix, uri in NS.items():
        ET.register_namespace(prefix, uri)
    persist = "<trt:ForcePersistence>true</trt:ForcePersistence>" if media == "trt" else ""
    return (f"<{media}:SetVideoEncoderConfiguration>{ET.tostring(c, encoding='unicode')}"
            f"{persist}</{media}:SetVideoEncoderConfiguration>")


def onvif_encoder(host: str, user: str, password: str, *, name: str, want: dict | None,
                  log=print, call=onvif_call) -> list[dict]:
    """Log the encoder configurations (and the main one's options); set `want` on the largest."""
    url = f"http://{host}:2020/onvif/service"
    configs = call(url, user, password, "<trt:GetVideoEncoderConfigurations/>").findall(".//trt:Configurations", NS)
    for c in configs:
        log(f"{name} onvif encoder: {json.dumps(encoder_summary(c))}")
    if not configs:
        raise Stop(5, f"{name}: ONVIF lists no encoder configurations")
    area = lambda c: int(encoder_summary(c)["width"] or 0) * int(encoder_summary(c)["height"] or 0)
    main = max(configs, key=area)
    opts = call(url, user, password, "<trt:GetVideoEncoderConfigurationOptions><trt:ConfigurationToken>"
                f"{main.get('token')}</trt:ConfigurationToken></trt:GetVideoEncoderConfigurationOptions>")
    res = [f"{r.find('tt:Width', NS).text}x{r.find('tt:Height', NS).text}"
           for r in opts.findall(".//tt:H264/tt:ResolutionsAvailable", NS)]
    log(f"{name} onvif options ({main.get('token')}): H264 resolutions {res}")
    if want:
        call(url, user, password, onvif_set_body(main, want))
        log(f"{name} onvif set {main.get('token')} {json.dumps(want)}: ok")
        configs = call(url, user, password, "<trt:GetVideoEncoderConfigurations/>").findall(".//trt:Configurations", NS)
        for c in configs:
            log(f"{name} onvif encoder now: {json.dumps(encoder_summary(c))}")
    if want and want.get("encoding", "H264") != "H264":
        configs = onvif_media2(host, user, password, name=name, want=want, log=log, call=call) or configs
    return [encoder_summary(c) for c in configs]


def onvif_media2(host: str, user: str, password: str, *, name: str, want: dict, log=print, call=onvif_call):
    """H.265 needs ONVIF Media 2. Find its address (GetServices), set `want` on the largest."""
    svc = call(f"http://{host}:2020/onvif/device_service", user, password,
               "<tds:GetServices><tds:IncludeCapability>false</tds:IncludeCapability></tds:GetServices>")
    services = {s.findtext("tds:Namespace", "", NS): s.findtext("tds:XAddr", "", NS)
                for s in svc.findall(".//tds:Service", NS)}
    log(f"{name} onvif services: {json.dumps(services)}")
    url = services.get(NS["tr2"])
    if not url:
        raise Stop(5, f"{name}: the camera offers no ONVIF Media 2 service, so no H.265 over ONVIF")
    get = "<tr2:GetVideoEncoderConfigurations/>"
    configs = call(url, user, password, get).findall(".//tr2:Configurations", NS)
    for c in configs:
        log(f"{name} onvif2 encoder: {json.dumps(encoder_summary(c))}")
    if not configs:
        raise Stop(5, f"{name}: ONVIF Media 2 lists no encoder configurations")
    area = lambda c: int(encoder_summary(c)["width"] or 0) * int(encoder_summary(c)["height"] or 0)
    main = max(configs, key=area)
    call(url, user, password, onvif_set_body(main, want, media="tr2"))
    log(f"{name} onvif2 set {main.get('token')} {json.dumps(want)}: ok")
    configs = call(url, user, password, get).findall(".//tr2:Configurations", NS)
    for c in configs:
        log(f"{name} onvif2 encoder now: {json.dumps(encoder_summary(c))}")
    return configs


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)


def read_secret(path: str) -> str:
    return Path(path).read_text().strip()


def main(argv: list[str]) -> int:
    if argv[:1] == ["--self-test"]:
        return self_test()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("probe", help="login type and attempts left; sends no password")
    pr.add_argument("--host", required=True)
    en = sub.add_parser("ensure", help="set the camera up, once")
    en.add_argument("--host", required=True)
    en.add_argument("--name", required=True)
    en.add_argument("--state-dir", default="/var/lib/tapo-onboard")
    en.add_argument("--admin-password-file", required=True)
    en.add_argument("--stream-user", required=True)
    en.add_argument("--stream-password-file", required=True)
    en.add_argument("--wifi-ssid", required=True)
    en.add_argument("--wifi-password-file", required=True)
    se = sub.add_parser("settings", help="log the camera's settings; apply requests from a file")
    se.add_argument("--host", required=True)
    se.add_argument("--name", required=True)
    se.add_argument("--admin-password-file", required=True)
    se.add_argument("--apply-file", help='JSON list of {"method": …, "params": …} requests')
    se.add_argument("--onvif-user", help="camera account, for ONVIF (encoder settings)")
    se.add_argument("--onvif-password-file")
    se.add_argument("--onvif-encoder-file", help='JSON {"width":…, "height":…, "quality":…, "bitrate":…}')
    a = p.parse_args(argv)
    cam = Camera(a.host)
    try:
        if a.cmd == "settings":
            apply = json.loads(Path(a.apply_file).read_text()) if a.apply_file else []
            failed = None
            try:
                settings(cam, name=a.name, admin_pw=read_secret(a.admin_password_file), apply=apply)
            except Stop as e:  # still try ONVIF; report the failure at the end
                print(str(e), file=sys.stderr)
                failed = e
            if a.onvif_user:
                want = json.loads(Path(a.onvif_encoder_file).read_text()) if a.onvif_encoder_file else None
                onvif_encoder(a.host, a.onvif_user, read_secret(a.onvif_password_file), name=a.name,
                              want=want or None)
            return failed.code if failed else 0
        if a.cmd == "probe":
            hs = cam.handshake()
            print(json.dumps({"encrypt_type": hs.get("encrypt_type"), "attempts_left": hs.get("time"),
                              "max_attempts": hs.get("max_time"),
                              "factory_password": confirms(FACTORY_PASSWORD, cam.cnonce,
                                                           hs.get("nonce", ""), hs.get("device_confirm", ""))}))
            return 0
        ensure(cam, name=a.name, state_dir=Path(a.state_dir),
               admin_pw=read_secret(a.admin_password_file), stream_user=a.stream_user,
               stream_pw=read_secret(a.stream_password_file), ssid=a.wifi_ssid,
               wifi_pw=read_secret(a.wifi_password_file))
        return 0
    except Stop as e:
        print(str(e), file=sys.stderr)
        return e.code
    except OSError as e:
        print(f"camera at {a.host} not reachable: {e}", file=sys.stderr)
        return 6


# ---- self-test: a fake camera that speaks the same protocol ----

def self_test() -> int:
    import tempfile
    from cryptography.hazmat.primitives.asymmetric import rsa

    dev_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    dev_pub = dev_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def rsa_dec(b64: str) -> str:
        return dev_key.decrypt(base64.b64decode(b64), rsa_padding.PKCS1v15()).decode()

    class FakeCamera:
        def __init__(self, password=FACTORY_PASSWORD, encrypt_type=("3",)):
            self.password, self.encrypt_type = password, list(encrypt_type)
            self.logins = self.handshakes = 0
            self.calls: list[str] = []
            self.account = self.wifi = None
            self.logo = "on"
            self.video = {"resolution": "2560*1440", "bitrate": "512", "encode_type": "H264"}

        def __call__(self, url: str, body: str, headers: dict) -> dict:
            msg = json.loads(body)
            if url.endswith("/ds"):
                return self.secure(msg, headers)
            p = msg["params"]
            if msg["method"] == "login" and "digest_passwd" not in p:
                self.handshakes += 1
                self.cnonce, self.nonce = p["cnonce"], secrets.token_hex(8).upper()
                hk = sha256(self.cnonce + sha256(self.password) + self.nonce)
                return {"error_code": -40413, "result": {"data": {
                    "code": -40401, "encrypt_type": self.encrypt_type, "nonce": self.nonce,
                    "device_confirm": hk + self.nonce + self.cnonce, "time": 10, "max_time": 10}}}
            if msg["method"] == "login":
                self.logins += 1
                hp = sha256(self.password)
                if p["digest_passwd"] != sha256(hp + self.cnonce + self.nonce) + self.cnonce + self.nonce:
                    return {"error_code": -40401}
                hk = sha256(self.cnonce + hp + self.nonce)
                self.lsk = session_key("lsk", self.cnonce, self.nonce, hk)
                self.ivb = session_key("ivb", self.cnonce, self.nonce, hk)
                self.hp, self.seq = hp, 7
                return {"error_code": 0, "result": {"stok": "STOK", "start_seq": 7}}
            raise AssertionError(f"unexpected legacy call {msg['method']}")

        def secure(self, msg: dict, headers: dict) -> dict:
            body = json.dumps(msg)
            assert headers["Seq"] == str(self.seq), "seq out of step"
            assert headers["Tapo_tag"] == sha256(sha256(self.hp + self.cnonce) + body + str(self.seq)), "bad tag"
            self.seq += 1
            inner = json.loads(aes_decrypt(self.lsk, self.ivb, msg["params"]["request"]))
            out = []
            for q in inner["params"]["requests"]:
                self.calls.append(q["method"])
                out.append(self.handle(q["method"], q["params"]))
            resp = json.dumps({"result": {"responses": out}, "error_code": 0})
            return {"error_code": 0, "result": {"response": aes_encrypt(self.lsk, self.ivb, resp)}}

        def handle(self, method: str, p: dict) -> dict:
            if method == "scanApList":
                return {"method": method, "error_code": 0, "result": {"onboarding": {
                    "public_key": dev_pub, "ap_list": [
                        {"ssid": "neighbours", "bssid": "aa", "auth": 3, "encryption": 2, "rssi": 1},
                        {"ssid": "cameras", "bssid": "bb", "auth": 3, "encryption": 2, "rssi": 3}]}}}
            if method == "setOsd":
                self.logo = p["OSD"]["logo"]["enabled"]
            elif method == "changeThirdAccount":
                c = p["user_management"]["change_third_account"]
                self.account = (c["username"], c["passwd"])
            elif method == "changeAdminPassword":
                c = p["user_management"]["change_admin_password"]
                assert c["old_passwd"] == sha256(self.password)
                new = rsa_dec(c["ciphertext"])
                assert c["passwd"] == sha256(new)
                self.password = new
            elif method == "connectAp":
                c = p["onboarding"]["connect"]
                self.wifi = (c["ssid"], rsa_dec(c["password"]))
            elif method == "getVideoQualities":
                return {"method": method, "error_code": 0, "result": {"video": {"main": dict(self.video)}}}
            elif method == "setVideoQualities":
                self.video.update(p["video"]["main"])
            elif method.startswith("get"):
                return {"method": method, "error_code": 0, "result": {"sample": method}}
            elif method == "bogus":
                return {"method": method, "error_code": -40210}
            return {"method": method, "error_code": 0, "result": {}}

    opts = dict(name="cam", admin_pw="Admin123", stream_user="frigate", stream_pw="Stream456",
                ssid="cameras", wifi_pw="WifiPass789", log=lambda *_: None)
    with tempfile.TemporaryDirectory() as d:
        # 1. factory camera: everything set, in order, two logins
        fake = FakeCamera()
        ensure(Camera("x", fake), state_dir=Path(d), **opts)
        assert fake.password == "Admin123"
        assert fake.account == ("frigate", md5("Stream456"))
        assert fake.wifi == ("cameras", "WifiPass789")
        assert fake.logo == "off"
        assert fake.calls == ["scanApList", "setOsd", "setAccountEnabled", "changeThirdAccount",
                              "changeAdminPassword", "connectAp"], fake.calls
        assert fake.logins == 2
        # 2. rerun: the state file makes it a no-op, not even a handshake
        before = fake.handshakes
        ensure(Camera("x", fake), state_dir=Path(d), **opts)
        assert fake.handshakes == before

    with tempfile.TemporaryDirectory() as d:
        # 3. unknown password: stops after the handshake, no login attempt spent
        fake = FakeCamera(password="SomeoneElses")
        try:
            ensure(Camera("x", fake), state_dir=Path(d), **opts)
            raise AssertionError("should stop")
        except Stop as e:
            assert e.code == 4
        assert fake.logins == 0
        # 4. v4 firmware: stops with the app advice
        fake = FakeCamera(encrypt_type=("4",))
        try:
            ensure(Camera("x", fake), state_dir=Path(d), **opts)
            raise AssertionError("should stop")
        except Stop as e:
            assert e.code == 3
        assert fake.logins == 0
        # 5. admin already ours (a run stopped before Wi-Fi): only the Wi-Fi step
        fake = FakeCamera(password="Admin123")
        ensure(Camera("x", fake), state_dir=Path(d), **opts)
        assert fake.calls == ["scanApList", "connectAp"], fake.calls
        assert fake.wifi == ("cameras", "WifiPass789") and fake.logins == 1
        # 6. our Wi-Fi not visible: stops, nothing changed
        fake = FakeCamera()
        try:
            ensure(Camera("x", fake), state_dir=Path(d), **dict(opts, name="cam2", ssid="missing"))
            raise AssertionError("should stop")
        except Stop as e:
            assert e.code == 5
        assert fake.password == FACTORY_PASSWORD and fake.calls == ["scanApList"]
    with tempfile.TemporaryDirectory() as d:
        # 7. settings: reads, applies, reports the change; never on the factory password
        fake = FakeCamera(password="Admin123")
        lines: list[str] = []
        after = settings(Camera("x", fake), name="cam", admin_pw="Admin123", log=lines.append,
                         apply=[{"method": "setVideoQualities",
                                 "params": {"video": {"main": {"bitrate": "4096"}}}}])
        assert after["video"]["video"]["main"]["bitrate"] == "4096"
        assert any("video now:" in x for x in lines) and fake.logins == 1
        fake = FakeCamera()
        try:
            settings(Camera("x", fake), name="cam", admin_pw="Admin123", apply=[], log=lines.append)
            raise AssertionError("should stop")
        except Stop as e:
            assert e.code == 4 and fake.logins == 0
        # 8. a refused request: reported, the rest still runs, exit 5
        fake = FakeCamera(password="Admin123")
        try:
            settings(Camera("x", fake), name="cam", admin_pw="Admin123", log=lines.append,
                     apply=[{"method": "bogus", "params": {}},
                            {"method": "setVideoQualities", "params": {"video": {"main": {"bitrate": "2048"}}}}])
            raise AssertionError("should stop")
        except Stop as e:
            assert e.code == 5 and "bogus" in str(e)
        assert fake.video["bitrate"] == "2048"
    # 9. ONVIF: reads the configurations, sets the largest with our values, keeps the rest
    import xml.etree.ElementTree as ET
    def cfg(tok, w, h):
        return (f'<trt:Configurations token="{tok}"><tt:Name>{tok}</tt:Name><tt:Encoding>H264</tt:Encoding>'
                f"<tt:Resolution><tt:Width>{w}</tt:Width><tt:Height>{h}</tt:Height></tt:Resolution>"
                "<tt:Quality>3</tt:Quality><tt:RateControl><tt:FrameRateLimit>15</tt:FrameRateLimit>"
                "<tt:BitrateLimit>1536</tt:BitrateLimit></tt:RateControl></trt:Configurations>")
    sent: list[str] = []
    def fake_call(url, user, pw, body):
        sent.append(body)
        inner = (cfg("main", 1280, 720) + cfg("minor", 640, 360)) if "Configurations/" in body else (
            "<tt:H264><tt:ResolutionsAvailable><tt:Width>2560</tt:Width><tt:Height>1440</tt:Height>"
            "</tt:ResolutionsAvailable></tt:H264>")
        return ET.fromstring(f'<s:Envelope xmlns:s="{NS["s"]}" xmlns:trt="{NS["trt"]}" '
                             f'xmlns:tt="{NS["tt"]}"><s:Body><x>{inner}</x></s:Body></s:Envelope>')
    onvif_encoder("x", "u", "p", name="cam", want={"width": 2560, "height": 1440, "quality": 5},
                  log=lambda *_: None, call=fake_call)
    setb = next(b for b in sent if b.startswith("<trt:SetVideoEncoderConfiguration>"))
    assert 'token="main"' in setb and "Configuration " in setb and ">2560<" in setb and ">1440<" in setb
    assert ">5<" in setb and ">1536<" in setb and "ForcePersistence" in setb
    h = onvif_header("u", "pw", nonce=b"0123456789abcdef", created="2026-12-23T00:00:00Z")
    assert base64.b64encode(hashlib.sha1(b"0123456789abcdef2026-12-23T00:00:00Zpw").digest()).decode() in h
    print("tapo_local: self-test passed (9 cases)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
