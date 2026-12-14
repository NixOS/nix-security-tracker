_:
let
  sources = import ../../npins;
in
{
  imports = [
    "${sources.disko}/module.nix"
    ./disko.nix
    ./hardware-configuration.nix
    ../common.nix
    ./network.nix
    ./vms.nix
    ./ingress.nix
    ./monitoring.nix
  ];
  networking = {
    hostId = "ee244c4b";
    hostName = "securitydedi";
    nameservers = [ "1.1.1.1" ];
    interfaces."enp8s0" = {
      ipv4.addresses = [
        {
          address = "65.21.200.158";
          prefixLength = 26;
        }
      ];
      ipv6.addresses = [
        {
          address = "2a01:4f9:3b:220e::2";
          prefixLength = 64;
        }
      ];
    };
    defaultGateway = "65.21.200.129";
  };

  services.zfs.autoScrub.enable = true;

  # Guest memory adds up to 46G (see ./topology.nix), so keep ARC from competing with it.
  # Guests cache their own data; ARC mostly holds metadata (primarycache=metadata on the zvols).
  boot.kernelParams = [ "zfs.zfs_arc_max=${toString (8 * 1024 * 1024 * 1024)}" ];

  system.stateVersion = "25.11";
}
