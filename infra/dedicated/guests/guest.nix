# What every guest on the dedicated host has in common: virtual hardware, boot, root disk,
# network and log shipping.
{
  lib,
  topology,
  guest,
  ...
}:
let
  sources = import ../../../npins;
  inherit (topology) network;
  disk =
    serial:
    lib.findFirst (d: d.serial == serial) (throw "${guest.name} has no ${serial} disk") guest.disks;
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
    kernelParams = [ "console=ttyS0,115200" ];
    loader = {
      systemd-boot.enable = true;
      # cloud-hypervisor's firmware has no persistent variables; boot from the fallback path.
      efi.canTouchEfiVariables = false;
    };
  };

  # Disks show up by their serial.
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
  };

  system.stateVersion = lib.mkDefault "26.05";
}
