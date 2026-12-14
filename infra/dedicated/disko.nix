let
  topology = import ./topology.nix;
  zvols = builtins.concatMap (guest: guest.disks) (builtins.attrValues topology.guests);
  layout = id: {
    type = "gpt";
    partitions = {
      esp = {
        type = "EF00";
        size = "2G";
        content = {
          type = "filesystem";
          format = "vfat";
          mountpoint = "/efi/${id}";
        };
      };
      zfs = {
        size = "100%";
        content = {
          type = "zfs";
          pool = "zroot";
        };
      };
    };
  };
in
{
  disko.devices = {
    disk = {
      nvme0n1 = {
        type = "disk";
        device = "/dev/disk/by-id/nvme-Micron_3500_MTFDKBA512TGD-1BK1AABYY_2402510D4488";
        content = layout "a";
      };
      nvme1n1 = {
        type = "disk";
        device = "/dev/disk/by-id/nvme-Micron_3500_MTFDKBA512TGD-1BK1AABYY_2402510D4596";
        content = layout "b";
      };
    };
    zpool.zroot = {
      type = "zpool";
      mode = "mirror";
      options.ashift = "12";

      rootFsOptions = {
        acltype = "posixacl";
        atime = "off";
        compression = "on";
        mountpoint = "none";
        xattr = "sa";
      };
      datasets = {
        "root" = {
          type = "zfs_fs";
          mountpoint = "/";
        };
        "nix/store" = {
          type = "zfs_fs";
          mountpoint = "/nix";
        };
        "nix/db" = {
          type = "zfs_fs";
          mountpoint = "/nix/var/nix/db";
        };
        # Guest disks, sized in ./topology.nix. Not sparse: the full size is reserved up front, so a
        # guest fills up its own disk instead of the pool running out under every guest at once.
        # 16K blocks compress better than 8K on ashift=12.
        # Data caching happens in the guests; ARC only keeps metadata.
        "vms" = {
          type = "zfs_fs";
          options = {
            canmount = "off";
            mountpoint = "none";
            primarycache = "metadata";
          };
        };
      }
      // builtins.listToAttrs (
        map (zvol: {
          name = "vms/${zvol.zvol}";
          value = {
            type = "zfs_volume";
            inherit (zvol) size;
            options.volblocksize = "16K";
          };
        }) zvols
      )
      // {
        "reserved" = {
          type = "zfs_fs";
          options = {
            canmount = "off";
            refreservation = "16G";
          };
        };
      };
    };
  };
}
