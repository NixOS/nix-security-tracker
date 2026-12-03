# Single source of truth for the dedicated host and its guests.
# Plain data, imported by both the host configuration and the guest configurations.
let
  bridge = "br-vm";
  ipv4Prefix = "10.42.0";
  # Hetzner routes the /64 to the host; guests live in a /80 on the bridge.
  ipv6Prefix = "2a01:4f9:3b:220e:1::";

  mkGuest =
    name:
    {
      id,
      hostName,
      cpus,
      memory,
      disks,
      domains ? [ ],
      enable,
    }:
    {
      inherit
        name
        id
        hostName
        cpus
        memory
        domains
        enable
        ;
      tap = "vm-${name}";
      user = "vm-${name}";
      mac = "02:00:00:00:00:${toString id}";
      ipv4 = "${ipv4Prefix}.${toString id}";
      ipv6 = "${ipv6Prefix}${toString id}";
      # SSH over IPv4 is forwarded from this port on the host's public address.
      sshPort = 2200 + id;
      # `serial` shows up in the guest as /dev/disk/by-id/virtio-<serial>.
      # `name` is the disk's name in disko, which also names its partitions. It has to be unique
      # across guests: the host sees every zvol's partitions when installing a guest.
      disks = map (
        d:
        d
        // {
          name = "${name}-${d.serial}";
          device = "/dev/zvol/zroot/vms/${d.zvol}";
        }
      ) disks;
    };
in
rec {
  inherit bridge;

  host = {
    interface = "enp8s0";
    ipv4 = "65.21.200.158";
    ipv6 = "2a01:4f9:3b:220e::2";
    # The host's own SSH over IPv4, since port 22 goes to production. IPv6 port 22 stays the host's.
    sshPort = 2200;
  };

  network = {
    ipv4 = {
      address = "${ipv4Prefix}.1";
      prefixLength = 24;
    };
    ipv6 = {
      address = "${ipv6Prefix}1";
      prefixLength = 80;
    };
  };

  # `enable` starts the guest's VM and routes its traffic to it. Its disks and addresses exist
  # either way, so it can be installed before it's enabled.
  guests = builtins.mapAttrs mkGuest {
    production = {
      id = 10;
      enable = false;
      hostName = "sectracker";
      cpus = 8;
      memory = "24G";
      domains = [ "tracker.security.nixos.org" ];
      disks = [
        # Evaluation keeps the Nix store at ~50G.
        {
          serial = "root";
          zvol = "sectracker-root";
          size = "100G";
        }
        {
          serial = "pgdata";
          zvol = "sectracker-pgdata";
          size = "80G";
        }
      ];
    };
    staging = {
      id = 11;
      enable = false;
      hostName = "sectracker-staging";
      cpus = 4;
      # Postgres is tuned for 16G and two evaluations take ~12G at peak, same as the cloud VM.
      memory = "16G";
      domains = [ "tracker-staging.security.nixos.org" ];
      disks = [
        # Database (~16G) and Nix store (~50G) on one disk.
        {
          serial = "root";
          zvol = "sectracker-staging";
          size = "120G";
        }
      ];
    };
    support = {
      id = 12;
      enable = false;
      hostName = "support";
      cpus = 2;
      memory = "6G";
      disks = [
        {
          serial = "root";
          zvol = "support";
          size = "30G";
        }
      ];
    };
  };

  # The host relays IPv4 TLS here, prefixed with a PROXY protocol header.
  ingress.proxyProtocolPort = 8443;

  monitoring = {
    metricsWrite = "http://${guests.support.ipv4}:8428/api/v1/write";
    logsInsert = "http://${guests.support.ipv4}:9428";
  };
}
