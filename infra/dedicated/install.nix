# Installs a guest onto its zvols, from the host. See ../README.md for when and how.
{
  lib,
  writeShellApplication,
  coreutils,
  nixos-install-tools,
  systemd,
  util-linux,
  name,
  system,
  # Where the guest's disks are on the host. Overridable for testing.
  disks ? (import ./topology.nix).guests.${name}.disks,
}:
let
  mountPoint = "/mnt/vm-${name}";
  # The same disk layout, but on the host's view of the disks and mounted out of the way.
  installer = system.extendModules {
    modules = [
      {
        disko.rootMountPoint = mountPoint;
        disko.devices.disk = lib.listToAttrs (
          map (disk: lib.nameValuePair disk.name { device = lib.mkForce disk.device; }) disks
        );
      }
    ];
  };
  inherit (installer.config.system.build) formatScript mountScript;
in
writeShellApplication {
  name = "install-${name}";
  runtimeInputs = [
    coreutils
    nixos-install-tools
    systemd
    util-linux
  ];
  text = ''
    usage() {
      echo "usage: install-${name} [--ssh-host-keys DIR]" >&2
      echo "Formats and installs ${name} onto: ${toString (map (d: d.device) disks)}" >&2
      exit 1
    }
    host_keys=
    while [ $# -gt 0 ]; do
      case "$1" in
        --ssh-host-keys) host_keys=''${2:?}; shift 2 ;;
        *) usage ;;
      esac
    done

    if systemctl is-active --quiet vm-${name}.service; then
      echo "vm-${name} is running; stop it first." >&2
      exit 1
    fi
    disks=(${lib.escapeShellArgs (map (d: d.device) disks)})
    for dev in "''${disks[@]}"; do
      if [ ! -b "$dev" ]; then
        echo "$dev doesn't exist; create the zvol first." >&2
        exit 1
      fi
      # Exits 2 when it finds no partition table or filesystem.
      if blkid -p "$dev" >/dev/null; then
        echo "$dev isn't empty. Wipe it yourself if you mean to reinstall: wipefs -a $dev" >&2
        exit 1
      fi
    done

    ${formatScript}
    ${mountScript}

    if [ -n "$host_keys" ]; then
      # Agenix decrypts with these, so the secrets keep working on the new machine.
      install -d -m 0755 ${mountPoint}/etc/ssh
      for key in "$host_keys"/ssh_host_*_key; do
        install -m 0600 "$key" ${mountPoint}/etc/ssh/
        install -m 0644 "$key.pub" ${mountPoint}/etc/ssh/
      done
    fi

    nixos-install --root ${mountPoint} --system ${system.config.system.build.toplevel} \
      --no-root-passwd --no-channel-copy

    echo
    echo "${name} is installed and still mounted at ${mountPoint}."
    echo "Copy in any state it should start with, then: umount -R ${mountPoint}"
  '';
}
