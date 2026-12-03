# What every guest on the dedicated host has in common: virtual hardware, boot, root disk,
# network and log shipping. Takes the guest's name in ../topology.nix.
name:
{ config, lib, ... }:
let
  sources = import ../../../npins;
  topology = import ../topology.nix;
  guest = topology.guests.${name};
  inherit (topology) network;
  disk =
    serial: lib.findFirst (d: d.serial == serial) (throw "${name} has no ${serial} disk") guest.disks;
  # Only defined in guests that import the tracker module.
  tracker = config.services.nix-security-tracker or { enable = false; };
in
{
  imports = [
    "${sources.disko}/module.nix"
    ../../common.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";

  boot = {
    initrd.availableKernelModules = [
      "virtio_pci"
      "virtio_blk"
      "virtio_net"
    ];
    # The serial console is a socket on the host, see ../vms.nix.
    kernelParams = [ "console=ttyS0,115200" ];
    loader = {
      systemd-boot.enable = true;
      # cloud-hypervisor's firmware has no persistent variables; boot from the fallback path.
      efi.canTouchEfiVariables = false;
    };
  };

  # Disks show up by the serial set in ../topology.nix.
  disko.devices.disk.${(disk "root").name} = {
    type = "disk";
    device = "/dev/disk/by-id/virtio-root";
    content = {
      type = "gpt";
      partitions = {
        ESP = {
          type = "EF00";
          size = "1G";
          content = {
            type = "filesystem";
            format = "vfat";
            mountpoint = "/boot";
            mountOptions = [ "umask=0077" ];
          };
        };
        root = {
          size = "100%";
          content = {
            type = "filesystem";
            format = "ext4";
            mountpoint = "/";
            mountOptions = [ "noatime" ];
          };
        };
      };
    };
  };
  networking = {
    inherit (guest) hostName;
    useNetworkd = true;
    nameservers = [
      "1.1.1.1"
      "2606:4700:4700::1111"
    ];
    firewall.allowedTCPPorts = lib.mkIf tracker.enable [ topology.ingress.proxyProtocolPort ];
  };
  systemd.network.networks."10-uplink" = {
    matchConfig.MACAddress = guest.mac;
    address = [
      "${guest.ipv4}/${toString network.ipv4.prefixLength}"
      "${guest.ipv6}/${toString network.ipv6.prefixLength}"
    ];
    gateway = [
      network.ipv4.address
      network.ipv6.address
    ];
    networkConfig.IPv6AcceptRA = false;
    linkConfig.RequiredForOnline = "routable";
  };

  services = {
    # The host forwards this port over IPv4; listening on it too makes it work over IPv6 as well.
    openssh.ports = [
      22
      guest.sshPort
    ];

    # Freed blocks keep counting towards the zvol's referenced size (which is what a snapshot of it
    # needs in free pool space) until the guest discards them.
    fstrim.enable = true;

    journald.upload = {
      enable = true;
      settings.Upload.URL = "${topology.monitoring.logsInsert}/insert/journald";
    };

    # IPv4 clients reach the tracker through the host's TLS relay, which prepends a PROXY protocol
    # header so the guest sees the real client address. IPv6 clients connect directly.
    nginx.virtualHosts = lib.mkIf tracker.enable {
      ${tracker.domain} = {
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
          set_real_ip_from ${network.ipv4.address};
          real_ip_header proxy_protocol;
        '';
      };
    };
  };

  # The tracker guests keep the cloud VMs' state, and with it their stateVersion.
  system.stateVersion = lib.mkDefault "26.05";
}
