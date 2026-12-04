{ lib, ... }:
let
  topology = import ../topology.nix;
  pgdata = lib.findFirst (d: d.serial == "pgdata") null topology.guests.production.disks;
in
{
  imports = [
    ../../roles/production.nix
    (import ./guest.nix "production")
  ];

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

  # PGTune for 8 cores and 24G (see ../topology.nix), minus the ~12G that two evaluations take.
  services.postgresql.settings = {
    shared_buffers = "6GB";
    effective_cache_size = "16GB";
    maintenance_work_mem = "1536MB";
    work_mem = "7864kB";
  };
}
