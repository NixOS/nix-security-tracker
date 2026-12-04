# Guest networking on the host: one bridge with a tap per guest.
# IPv4: private subnet, NAT to the host's single public address, SSH forwarded per guest.
# IPv6: routed, every guest gets a public address and does its own firewalling.
{ lib, pkgs, ... }:
let
  topology = import ./topology.nix;
  inherit (topology) bridge host network;
  guests = builtins.attrValues topology.guests;
  running = builtins.filter (guest: guest.enable) guests;
  inherit (topology.guests) production;
in
{
  networking = {
    # Forwarding turns off router advertisements, so the gateway has to be static.
    defaultGateway6 = {
      address = "fe80::1";
      inherit (host) interface;
    };

    interfaces = {
      ${bridge} = {
        ipv4.addresses = [ network.ipv4 ];
        ipv6.addresses = [ network.ipv6 ];
      };
    }
    // lib.listToAttrs (
      map (guest: {
        name = guest.tap;
        value = {
          virtual = true;
          virtualType = "tap";
          # Lets the unprivileged hypervisor process attach to the tap.
          virtualOwner = guest.user;
        };
      }) running
    );

    bridges.${bridge}.interfaces = map (guest: guest.tap) running;

    # Forwarded traffic isn't filtered by the host firewall (`filterForward` is off),
    # so the forwarded SSH ports and the guests' IPv6 traffic need no extra rules here.
    nat = {
      enable = true;
      externalInterface = host.interface;
      internalInterfaces = [ bridge ];
      forwardPorts =
        map (guest: {
          proto = "tcp";
          sourcePort = guest.sshPort;
          destination = "${guest.ipv4}:22";
        }) running
        # So `ssh tracker.security.nixos.org` reaches production over IPv4 as well as IPv6.
        ++ lib.optional production.enable {
          proto = "tcp";
          sourcePort = 22;
          destination = "${production.ipv4}:22";
        };
    };
  };

  # Forwarding IPv4 port 22 to production takes it away from the host, so it listens on another
  # port too. Port 22 on its IPv6 address still reaches it.
  services.openssh.ports = [
    22
    host.sshPort
  ];

  boot.kernel.sysctl = {
    "net.ipv6.conf.all.forwarding" = true;
    # In case Hetzner treats the /64 as on-link rather than routed, answer neighbour solicitations
    # for guest addresses on the uplink. Harmless if it is routed.
    "net.ipv6.conf.${host.interface}.proxy_ndp" = true;
  };

  systemd.services.guest-proxy-ndp = {
    description = "Proxy NDP entries for guest IPv6 addresses";
    wantedBy = [ "network.target" ];
    after = [ "network-addresses-${host.interface}.service" ];
    bindsTo = [ "network-addresses-${host.interface}.service" ];
    path = [ pkgs.iproute2 ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = lib.concatMapStrings (guest: ''
      ip -6 neigh replace proxy ${guest.ipv6} dev ${host.interface}
    '') guests;
  };
}
