# Hetzner Cloud VM.
_: {
  imports = [
    ./roles/staging.nix
    ./hetzner-cloud.nix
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
}
