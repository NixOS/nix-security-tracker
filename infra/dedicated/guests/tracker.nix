# The tracker on a dedicated guest, behind the host's ingress (../ingress.nix).
{
  config,
  lib,
  topology,
  guest,
  ...
}:
let
  tracker = config.services.nix-security-tracker;
  pgdata = lib.findFirst (d: d.serial == "pgdata") null guest.disks;
in
{
  # Separate disk for the database, so it can be snapshotted and grown on its own.
  # Keeps WAL and data together, so a snapshot of it is crash-consistent.
  disko.devices.disk.${pgdata.name} = {
    type = "disk";
    device = "/dev/disk/by-id/virtio-pgdata";
    content = {
      type = "filesystem";
      format = "ext4";
      mountpoint = "/var/lib/postgresql";
      mountOptions = [ "noatime" ];
    };
  };

  networking.firewall.allowedTCPPorts = [ topology.ingress.proxyProtocolPort ];

  # IPv4 clients reach the tracker through the host's TLS relay, which prepends a PROXY protocol
  # header so the guest sees the real client address. IPv6 clients connect directly.
  services.nginx.virtualHosts.${tracker.domain} = {
    listen = [
      {
        addr = "0.0.0.0";
        port = 80;
      }
      {
        addr = "[::]";
        port = 80;
      }
      {
        addr = "[::]";
        port = 443;
        ssl = true;
      }
      {
        addr = guest.ipv4;
        port = topology.ingress.proxyProtocolPort;
        ssl = true;
        proxyProtocol = true;
      }
    ];
    extraConfig = ''
      set_real_ip_from ${topology.network.ipv4.address};
      real_ip_header proxy_protocol;
    '';
  };
}
