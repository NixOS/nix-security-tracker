# Support services for the tracker guests: metrics and logs storage, and dashboards.
# Grafana only listens locally: ssh -L 3000:localhost:3000 -p 2212 root@<host>
{
  config,
  lib,
  pkgs,
  ...
}:
let
  sources = import ../../../npins;
  topology = import ../topology.nix;
  guests = with topology.guests; [
    production
    staging
  ];
  nodeExporter = config.services.prometheus.exporters.node;

  # Instance labels are the public names, matching the dashboards and prometheus.nixos.org.
  job = name: targets: {
    job_name = name;
    static_configs = map (t: {
      targets = [ t.target ];
      labels.instance = t.instance;
    }) targets;
  };
  # Guests that still run in Hetzner Cloud are scraped over the internet, as prometheus.nixos.org does.
  # Enabling a guest in ../topology.nix needs a redeploy of this one to switch over.
  onPort =
    port:
    map (guest: {
      target = "${if guest.enable then guest.ipv4 else builtins.head guest.domains}:${toString port}";
      instance = builtins.head guest.domains;
    }) guests;
  self = target: [
    {
      inherit target;
      instance = config.networking.hostName;
    }
  ];
in
{
  imports = [ (import ./guest.nix "support") ];

  services = {
    victoriametrics = {
      enable = true;
      retentionPeriod = "1y";
      prometheusConfig = {
        global.scrape_interval = "30s";
        scrape_configs = [
          (job "node" (onPort 9100 ++ self "127.0.0.1:${toString nodeExporter.port}"))
          (job "postgresql" (onPort 9187))
          (job "sql" (onPort 9237))
          (
            job "django" (
              map (guest: {
                target = "${builtins.head guest.domains}:443";
                instance = builtins.head guest.domains;
              }) guests
            )
            // {
              scheme = "https";
            }
          )
          (job "victoriametrics" (self "127.0.0.1:8428"))
          (job "victorialogs" (self "127.0.0.1:9428"))
        ];
      };
    };

    victorialogs = {
      enable = true;
      extraOptions = [ "-retentionPeriod=12w" ];
    };

    prometheus.exporters.node = {
      enable = true;
      listenAddress = "127.0.0.1";
      enabledCollectors = [ "systemd" ];
    };

    # TODO(@erethon): Dedup with the dashboards in nix/vm.nix
    grafana =
      let
        replace-uid =
          with lib;
          v:
          if isAttrs v then
            mapAttrs (_: replace-uid) v
          else if isList v then
            map replace-uid v
          else if v == "\${DS_PROMETHEUS}" || v == "\${ds_prometheus}" then
            "prometheus"
          else
            v;

        pin-dashboard =
          name: source: with builtins; toFile name (toJSON (replace-uid (fromJSON (readFile source))));

        node-dashboard = pin-dashboard "node-dashboard.json" sources.grafana-dashboard-node;
        postgres-dashboard = pin-dashboard "postgres-dashboard.json" sources.grafana-dashboard-postgres;
        local-dashboard = pin-dashboard "grafana-dashboard.json" ../../../contrib/grafana-dashboard.json;
      in
      {
        enable = true;
        declarativePlugins = with pkgs.grafanaPlugins; [ victoriametrics-logs-datasource ];
        settings = {
          server.http_addr = "127.0.0.1";
          security.secret_key = "$__file{/var/lib/grafana/secret_key}";
          "auth.anonymous" = {
            enabled = true;
            org_role = "Viewer";
          };
          dashboards.default_home_dashboard_path = local-dashboard;
        };
        provision = {
          enable = true;
          datasources.settings.datasources = [
            {
              # VictoriaMetrics speaks the Prometheus query API; the dashboards expect this uid.
              name = "Prometheus";
              type = "prometheus";
              uid = "prometheus";
              url = "http://127.0.0.1:8428";
              isDefault = true;
              jsonData.timeInterval = "30s";
            }
            {
              name = "VictoriaLogs";
              type = "victoriametrics-logs-datasource";
              uid = "victorialogs";
              url = "http://127.0.0.1:9428";
            }
          ];
          dashboards.settings.providers =
            lib.mapAttrsToList
              (name: path: {
                inherit name;
                options.path = path;
              })
              {
                sectracker = local-dashboard;
                node = node-dashboard;
                postgres = postgres-dashboard;
              };
        };
      };
  };

  systemd.services.grafana-secret-key = {
    description = "Generate Grafana's secret key";
    wantedBy = [ "grafana.service" ];
    before = [ "grafana.service" ];
    unitConfig.ConditionPathExists = "!/var/lib/grafana/secret_key";
    serviceConfig.Type = "oneshot";
    script = ''
      install -d -o grafana -g grafana -m 0700 /var/lib/grafana
      (umask 077; ${lib.getExe pkgs.openssl} rand -hex 32 > /var/lib/grafana/secret_key)
      chown grafana:grafana /var/lib/grafana/secret_key
    '';
  };

  # Metrics and logs ingestion is for the host and the other guests only, not the public IPv6.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s ${topology.network.ipv4.address}/${toString topology.network.ipv4.prefixLength} \
      -m multiport --dports 8428,9428 -j nixos-fw-accept
  '';
}
