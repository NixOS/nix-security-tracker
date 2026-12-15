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
  };

  services.zfs.autoScrub.enable = true;

  # Guests take most of the memory, so keep ARC from competing with it.
  # Guests cache their own data; ARC mostly holds metadata (primarycache=metadata on the zvols).
  boot.kernelParams = [ "zfs.zfs_arc_max=${toString (8 * 1024 * 1024 * 1024)}" ];

  system.stateVersion = "25.11";
}
