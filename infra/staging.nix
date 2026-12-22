# Hetzner Cloud VM, retired: staging runs on the dedicated host now (./dedicated/guests/staging.nix).
# Until DNS points at the host, this relays traffic there: TLS to the host's ingress, with PROXY
# protocol to keep the client address, and HTTP (ACME challenges, redirects) by Host header.
# The old state stays on disk, untouched.
_:
let
  inherit (import ./dedicated/topology.nix) host stagingRelay;
in
{
  imports = [
    ./common.nix
    ./hetzner-cloud.nix
  ];

  networking.hostName = "sectracker-staging";

  services.nginx = {
    enable = true;
    recommendedProxySettings = true;
    streamConfig = ''
      server {
        listen 443;
        listen [::]:443;
        proxy_pass ${host.ipv4}:${toString stagingRelay.port};
        proxy_protocol on;
      }
    '';
    virtualHosts."_" = {
      default = true;
      locations."/".proxyPass = "http://${host.ipv4}";
    };
  };
  networking.firewall.allowedTCPPorts = [
    80
    443
  ];

  fileSystems."/" = {
    device = "/dev/disk/by-label/nixos";
    fsType = "ext4";
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-label/boot";
    fsType = "ext4";
  };
  swapDevices = [ { device = "/dev/disk/by-label/swap"; } ];

  systemd.network.networks."10-wan" = {
    address = [
      "2a01:4f8:1c1b:b87b::1/64"
    ];
  };

  system.stateVersion = "24.05";
}
