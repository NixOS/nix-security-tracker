# Guest networking on the host: one bridge with a tap per guest.
# IPv4: private subnet, NAT to the host's single public address, SSH forwarded per guest.
# IPv6: routed, every guest gets a public address and does its own firewalling.
{ lib, topology, ... }:
let
  inherit (topology) bridge host network;
  guests = builtins.attrValues topology.guests;
  running = builtins.filter (guest: guest.enable) guests;
  inherit (topology.guests) production;
in
{
  networking = {
    useNetworkd = true;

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

  systemd.network = {
    # Unset by default, which leaves the sysctls alone; the NAT module only covers IPv4.
    config.networkConfig = {
      IPv4Forwarding = true;
      IPv6Forwarding = true;
    };

    netdevs = {
      "10-${bridge}".netdevConfig = {
        Kind = "bridge";
        Name = bridge;
      };
    }
    // lib.listToAttrs (
      map (guest: {
        name = "20-${guest.tap}";
        value = {
          netdevConfig = {
            Kind = "tap";
            Name = guest.tap;
          };
          # Lets the unprivileged hypervisor process attach to the tap.
          tapConfig = {
            User = guest.user;
            Group = guest.user;
          };
        };
      }) running
    );

    networks = {
      "10-uplink" = {
        matchConfig.Name = host.interface;
        address = [
          "${host.ipv4}/26"
          "${host.ipv6}/64"
        ];
        gateway = [
          "65.21.200.129"
          # Hetzner's IPv6 gateway is always this link-local address; there are no router
          # advertisements to learn it from.
          "fe80::1"
        ];
        networkConfig = {
          IPv6AcceptRA = false;
          # In case Hetzner treats the /64 as on-link rather than routed, answer neighbour
          # solicitations for guest addresses on the uplink. Harmless if it is routed.
          IPv6ProxyNDP = true;
          IPv6ProxyNDPAddress = map (guest: guest.ipv6) guests;
        };
        linkConfig.RequiredForOnline = "routable";
      };

      "20-${bridge}" = {
        matchConfig.Name = bridge;
        address = [
          "${network.ipv4.address}/${toString network.ipv4.prefixLength}"
          "${network.ipv6.address}/${toString network.ipv6.prefixLength}"
        ];
        networkConfig = {
          # The bridge has no carrier until a guest is running; keep its addresses regardless.
          ConfigureWithoutCarrier = true;
          IPv6AcceptRA = false;
        };
        linkConfig.RequiredForOnline = "no";
      };
    }
    // lib.listToAttrs (
      map (guest: {
        name = "30-${guest.tap}";
        value = {
          matchConfig.Name = guest.tap;
          networkConfig.Bridge = bridge;
          linkConfig.RequiredForOnline = "no";
        };
      }) running
    );
  };
}
