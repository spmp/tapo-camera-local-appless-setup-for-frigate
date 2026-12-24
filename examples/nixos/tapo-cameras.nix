# Set Tapo cameras up and keep their settings, from the NixOS box (tested on NixOS 26.11).
#
# Per camera, two oneshot services:
#   tapo-setup-<name>     once: logo off, camera account, our admin password, join our Wi-Fi
#   tapo-settings-<name>  every boot/deploy: log the settings, apply ours (Tapo API + ONVIF)
# Results: `journalctl -u tapo-setup-<name> -u tapo-settings-<name>`.
#
# Add a camera: factory state, cable into the camera network's port, a fixed address in
# camera-network.nix, an entry below. After setup it has joined the Wi-Fi: unplug the cable and
# power-cycle it (it prefers the cable while one is plugged in).
{ lib, pkgs, ... }:
let
  python = pkgs.python3.withPackages (ps: [ ps.cryptography ]);
  tool = ./../../tapo_local.py;   # or fetch this repository at a pinned commit
  ssid = "cameras";
  # Secrets: files readable by root only (sops-nix, agenix, …). Letters and digits are safest:
  # these end up in RTSP URLs.
  secrets = name: {
    admin = "/run/secrets/tapo/${name}/admin-password";
    stream = "/run/secrets/tapo/${name}/stream-password";
    wifi = "/run/secrets/camera-wifi-password";
  };
  # Every camera: your time zone (factory: Europe/London, UTC). `timezone` is the standard offset.
  common = [
    { method = "setTimezone";
      params.system.basic = { timing_mode = "ntp"; timezone = "UTC-06:00"; zone_id = "America/Chicago"; }; }
  ];
  cameras = {
    # C320WS: factory main stream is 1280x720; ONVIF raises it to 2560x1440 (persists).
    c320ws = { host = "192.0.2.10"; encoder = { width = 2560; height = 1440; }; settings = common; };
    # C325WB: factory main is already 2560x1440 at 3072 kb/s; pinned so a reset comes back the same.
    c325wb = { host = "192.0.2.11"; encoder = { width = 2560; height = 1440; }; settings = common; };
  };
  hardening = {
    DynamicUser = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    NoNewPrivileges = true;
    IPAddressDeny = "any";
    IPAddressAllow = [ "192.0.2.0/24" ];   # the camera network only
  };
  run = args: lib.escapeShellArgs ([ "${python}/bin/python3" "-I" "${tool}" ] ++ args);
in {
  systemd.services = lib.mapAttrs' (name: c: lib.nameValuePair "tapo-setup-${name}" {
    after = [ "network-online.target" "hostapd.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = run [ "ensure" "--host" c.host "--name" name "--state-dir" "/var/lib/tapo-setup"
        "--admin-password-file" "%d/admin" "--stream-user" "frigate" "--stream-password-file" "%d/stream"
        "--wifi-ssid" ssid "--wifi-password-file" "%d/wifi" ];
      LoadCredential = with secrets name; [ "admin:${admin}" "stream:${stream}" "wifi:${wifi}" ];
      StateDirectory = "tapo-setup";
    } // hardening;
  }) cameras
  // lib.mapAttrs' (name: c: lib.nameValuePair "tapo-settings-${name}" {
    after = [ "tapo-setup-${name}.service" ];
    requires = [ "tapo-setup-${name}.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = run [ "settings" "--host" c.host "--name" name "--admin-password-file" "%d/admin"
        "--apply-file" (pkgs.writeText "tapo-${name}-settings.json" (builtins.toJSON c.settings))
        "--onvif-user" "frigate" "--onvif-password-file" "%d/stream"
        "--onvif-encoder-file" (pkgs.writeText "tapo-${name}-encoder.json" (builtins.toJSON c.encoder)) ];
      LoadCredential = with secrets name; [ "admin:${admin}" "stream:${stream}" ];
    } // hardening;
  }) cameras;
}
