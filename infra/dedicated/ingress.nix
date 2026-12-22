# Public IPv4 ingress for the guests. The host has one IPv4 address, so it relays by hostname:
# - 443: TLS passthrough by SNI, with PROXY protocol so guests see the client address.
#   TLS terminates in the guests; the host holds no certificates.
# - 80: plain HTTP proxy by Host header (ACME challenges and redirects to HTTPS).
# IPv6 doesn't go through here: AAAA records point at the guests directly.
{ lib, topology, ... }:
let
  inherit (topology) host stagingRelay;
  inherit (topology.ingress) proxyProtocolPort;

  routes = lib.concatMap (guest: map (domain: { inherit domain guest; }) guest.domains) (
    builtins.filter (guest: guest.enable) (builtins.attrValues topology.guests)
  );
in
{
  services.nginx = {
    enable = true;
    recommendedProxySettings = true;
    defaultListenAddresses = [ host.ipv4 ];

    streamConfig = ''
      map $ssl_preread_server_name $guest_tls {
        ${lib.concatMapStrings (r: "${r.domain} ${r.guest.ipv4}:${toString proxyProtocolPort};\n") routes}
        # Nothing listens here, so unknown names get their connection refused.
        default 127.0.0.1:9;
      }

      server {
        listen ${host.ipv4}:443;
        ssl_preread on;
        proxy_pass $guest_tls;
        proxy_protocol on;
      }

      # Same, for the staging relay. Only its address gets through the firewall (below), and only
      # its PROXY header is trusted.
      server {
        listen ${host.ipv4}:${toString stagingRelay.port} proxy_protocol;
        set_real_ip_from ${stagingRelay.ipv4};
        ssl_preread on;
        proxy_pass $guest_tls;
        proxy_protocol on;
      }
    '';

    virtualHosts = {
      "_" = {
        default = true;
        locations."/".return = "444";
      };
    }
    // lib.listToAttrs (
      map (r: {
        name = r.domain;
        value.locations."/".proxyPass = "http://${r.guest.ipv4}:80";
      }) routes
    );
  };

  networking.firewall.allowedTCPPorts = [
    80
    443
  ];
  # The relay connects over IPv4 only.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s ${stagingRelay.ipv4} -d ${host.ipv4} --dport ${toString stagingRelay.port} -j nixos-fw-accept
  '';
}
