# Hetzner Cloud VM.
_: {
  imports = [
    ./roles/production.nix
    ./hetzner-cloud.nix
  ];

  fileSystems."/" = {
    device = "/dev/disk/by-partlabel/disk-main-root";
    fsType = "ext4";
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-partlabel/disk-main-ESP";
    fsType = "vfat";
  };

  systemd.network.networks."10-wan" = {
    address = [
      "2a01:4f8:1c1b:6921::1/64"
    ];
  };
}
