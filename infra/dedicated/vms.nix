# One cloud-hypervisor unit per guest. Guests are ordinary NixOS machines that boot from their own
# disk through UEFI firmware, so they own their kernel and boot loader and are deployed directly
# with `nixos-rebuild --target-host`. The host only provides CPU, memory, disks and a tap.
#
# Serial console: socat -,raw,echo=0,escape=0x1d UNIX-CONNECT:/run/vm-<name>/serial.sock (Ctrl-] exits)
{
  lib,
  pkgs,
  utils,
  topology,
  ...
}:
let
  guests = builtins.filter (guest: guest.enable) (builtins.attrValues topology.guests);
  firmware = "${pkgs.OVMF-cloud-hypervisor.fd}/FV/CLOUDHV.fd";
  # networkd creates the taps, see ./network.nix.
  tapDevice = guest: "sys-subsystem-net-devices-${utils.escapeSystemdPath guest.tap}.device";

  unit = guest: {
    description = "Guest VM ${guest.name}";
    wantedBy = [ "multi-user.target" ];
    bindsTo = [ (tapDevice guest) ];
    after = [
      (tapDevice guest)
      "zfs.target"
    ];
    # Restarting a unit reboots the guest. Don't do that as a side effect of deploying the host;
    # changes to the hypervisor command line apply on the next `systemctl restart vm-<name>`.
    restartIfChanged = false;
    path = [
      pkgs.coreutils
      pkgs.iproute2
    ];
    serviceConfig = {
      User = guest.user;
      Group = guest.user;
      RuntimeDirectory = guest.user;
      ExecStartPre = [
        # cloud-hypervisor can't bring the tap up without CAP_NET_ADMIN. networkd does too, but
        # the tap's device unit can show up before networkd gets to it.
        "+${lib.getExe' pkgs.iproute2 "ip"} link set dev ${guest.tap} up"
      ]
      ++ map (disk: "+${lib.getExe' pkgs.coreutils "chown"} ${guest.user} ${disk.device}") guest.disks;
      ExecStart = lib.escapeShellArgs (
        [
          (lib.getExe pkgs.cloud-hypervisor)
          "--firmware"
          firmware
          "--cpus"
          "boot=${toString guest.cpus}"
          "--memory"
          "size=${guest.memory}"
          "--net"
          "tap=${guest.tap},mac=${guest.mac}"
          "--serial"
          "socket=/run/${guest.user}/serial.sock"
          "--console"
          "off"
          "--api-socket"
          "path=/run/${guest.user}/api.sock"
          "--disk"
        ]
        # O_DIRECT: don't cache guest data in the host's page cache as well.
        ++ map (disk: "path=${disk.device},image_type=raw,serial=${disk.serial},direct=on") guest.disks
      );
      # Ask the guest to shut down cleanly, then wait for it; systemd kills it after the timeout.
      ExecStop = pkgs.writeShellScript "vm-${guest.name}-stop" ''
        ${lib.getExe' pkgs.cloud-hypervisor "ch-remote"} --api-socket /run/${guest.user}/api.sock power-button || exit 0
        ${lib.getExe' pkgs.coreutils "timeout"} 110 ${lib.getExe' pkgs.coreutils "tail"} --pid="$MAINPID" -f /dev/null || true
      '';
      TimeoutStopSec = 120;
      Restart = "on-failure";
      RestartSec = 5;

      DevicePolicy = "closed";
      DeviceAllow = [
        "/dev/kvm rw"
        "/dev/net/tun rw"
        # The disks are chowned to this guest's user, so it can't open the other guests' zvols.
        "block-zvol rw"
      ];
      CapabilityBoundingSet = "";
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      ProtectClock = true;
      ProtectHostname = true;
      RestrictNamespaces = true;
      RestrictRealtime = true;
      RestrictSUIDSGID = true;
      LockPersonality = true;
      SystemCallArchitectures = "native";
      RestrictAddressFamilies = [
        "AF_UNIX"
        # Interface ioctls on the tap go through an inet socket.
        "AF_INET"
        "AF_INET6"
      ];
    };
  };
in
{
  users.users = lib.listToAttrs (
    map (guest: {
      name = guest.user;
      value = {
        isSystemUser = true;
        group = guest.user;
        extraGroups = [ "kvm" ];
      };
    }) guests
  );
  users.groups = lib.listToAttrs (
    map (guest: {
      name = guest.user;
      value = { };
    }) guests
  );

  systemd.services = lib.listToAttrs (
    map (guest: {
      name = "vm-${guest.name}";
      value = unit guest;
    }) guests
  );

  environment.systemPackages = [
    pkgs.cloud-hypervisor
    pkgs.socat
  ];
}
