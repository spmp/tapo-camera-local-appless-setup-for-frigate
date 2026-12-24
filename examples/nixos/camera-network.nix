# A private camera network hosted by the NixOS box that runs Frigate. Tested on NixOS 26.11.
#
#   br-cam 192.0.2.1/24 = a spare Ethernet port + the box's Wi-Fi card as an access point
#
# Cameras get an address and the time from this box (DHCP, NTP) and reach nothing else: not the
# internet (no cloud, no silent firmware updates), not your LAN, not this box's other services.
# Frigate (and anything you list in `allowedSources`) can reach the cameras.
#
# Needs: networking.useNetworkd = true and networking.nftables.enable = true.
# Addresses: 192.0.2.0/24 and 198.51.100.0/24 are documentation addresses (RFC 5737); use a private range of your own (RFC 1918), e.g. one of the 192.168.x.0/24 kind.
{ config, lib, ... }:
let
  # ---- change these ----
  portMac = "aa:bb:cc:dd:ee:ff";   # the spare Ethernet port, matched by MAC (see below)
  wifi = "wlp4s0";                 # the Wi-Fi card; `iw list` must show "AP" in its modes
  country = "US";
  ssid = "cameras";
  wifiPasswordFile = "/run/secrets/camera-wifi-password";  # e.g. from sops-nix or agenix
  subnet = "192.0.2.0/24";
  hostAddr = "192.0.2.1";
  # Sources that may start connections to cameras. Podman/Docker masquerade only AFTER the
  # forward hook, so the firewall sees the container's own address. Gotcha: a container on two
  # networks leaves through one of them, maybe not the one you expect (our Frigate left through
  # its reverse-proxy network). Give Frigate a fixed address and list it here; the drop log
  # below tells you if you got it wrong.
  allowedSources = [ "198.51.100.0/24" ];   # e.g. Podman's or Docker's default container network
  # Fixed addresses by MAC (Tapo cameras used the same MAC on cable and Wi-Fi).
  cameras = [
    # { name = "c320ws"; mac = "58:d8:12:00:00:01"; address = "192.0.2.10"; }
  ];
in {
  # why: the radio must know its country before it may transmit as an access point
  hardware.wirelessRegulatoryDatabase = true;

  systemd.network.netdevs."40-br-cam".netdevConfig = { Name = "br-cam"; Kind = "bridge"; };
  systemd.network.networks."40-br-cam" = {
    matchConfig.Name = "br-cam";
    address = [ "${hostAddr}/24" ];
    networkConfig = {
      DHCPServer = true;
      LinkLocalAddressing = "no";
      IPv6AcceptRA = false;
      # why: serve DHCP as soon as the bridge exists, even with nothing plugged in yet
      ConfigureWithoutCarrier = true;
    };
    dhcpServerConfig = {
      PoolOffset = 100;
      PoolSize = 100;
      # why: some devices refuse a network without a router; the firewall drops what they send
      EmitRouter = true;
      EmitDNS = false;
      EmitNTP = true;
      NTP = [ hostAddr ];
    };
    dhcpServerStaticLeases = map (c: { MACAddress = c.mac; Address = c.address; }) cameras;
    linkConfig.RequiredForOnline = "no";
  };
  # why: match by MAC; "Type = ether" would also match container veths
  systemd.network.networks."40-cam-port" = {
    matchConfig.MACAddress = portMac;
    networkConfig = { Bridge = "br-cam"; LinkLocalAddressing = "no"; };
    linkConfig.RequiredForOnline = "no";
  };

  services.hostapd = {
    enable = true;
    radios.${wifi} = {
      # why: Tapo C320WS and C325WB are 2.4 GHz only
      band = "2g";
      channel = 1;
      countryCode = country;
      networks.${wifi} = {
        inherit ssid;
        # why: cheap IoT devices often can't join WPA3 or SHA256 networks
        authentication = { mode = "wpa2-sha1"; wpaPasswordFile = wifiPasswordFile; };
        apIsolate = true;
        # why: hostapd puts the radio in the bridge itself (networkd can't bridge an AP)
        settings.bridge = "br-cam";
      };
    };
  };

  # GOTCHA: an `accept` in your own nftables table is NOT final. The NixOS firewall's input chain
  # still sees the packet and drops it. DHCP and NTP must be opened here too; drops are final.
  networking.firewall.interfaces."br-cam".allowedUDPPorts = [ 67 123 ];

  networking.nftables.tables.cam-guard = {
    family = "inet";
    content = ''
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
        # cameras answer; they never start a connection anywhere
        iifname "br-cam" ct state established,related accept
        iifname "br-cam" limit rate 1/minute log prefix "cam-guard fwd-in drop: "
        iifname "br-cam" drop
        oifname "br-cam" ip saddr { ${lib.concatStringsSep ", " allowedSources} } accept
        oifname "br-cam" limit rate 1/minute log prefix "cam-guard fwd-out drop: "
        oifname "br-cam" drop
      }
    '';
  };

  # Time. Before this network offered the DHCP NTP option, our Tapo cameras asked built-in
  # internet servers by IP address (seen: 192.36.144.22, 128.138.140.44). Whether they use the
  # DHCP option isn't known, so answer every NTP request from the camera network here, whatever
  # address it was sent to.
  services.chrony = { enable = true; extraConfig = "allow ${subnet}"; };
  networking.nftables.tables.cam-ntp = {
    family = "ip";
    content = ''
      chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;
        iifname "br-cam" udp dport 123 redirect to :123
      }
    '';
  };
}
