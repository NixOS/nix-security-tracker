# Support services for the tracker guests: metrics and logs storage, and dashboards.
# Grafana only listens locally: ssh -L 3000:localhost:3000 -p 2212 root@<host>
{
  config,
  lib,
  pkgs,
  topology,
  ...
}:
let
  sources = import ../../../npins;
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
  imports = [ ./guest.nix ];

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
          (job "vlagent" (self "127.0.0.1:9429"))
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
        # The dashboards are written for Prometheus. Point them at the VictoriaMetrics datasource,
        # which runs the same queries: datasource references are either {type, uid} objects, names,
        # or import placeholders, and datasource variables pick from a plugin type.
        victoriametrics = {
          type = "victoriametrics-metrics-datasource";
          uid = "victoriametrics";
        };
        isPrometheus =
          ds:
          if lib.isString ds then
            lib.elem ds [
              "prometheus"
              "Prometheus"
              "\${DS_PROMETHEUS}"
              "\${ds_prometheus}"
            ]
          else
            lib.isAttrs ds && ds.type or null == "prometheus";
        use-victoriametrics =
          v:
          if lib.isAttrs v then
            lib.mapAttrs (
              name: x: if name == "datasource" && isPrometheus x then victoriametrics else use-victoriametrics x
            ) v
            // lib.optionalAttrs (v.type or null == "datasource" && v.query or null == "prometheus") {
              query = victoriametrics.type;
              current = { };
            }
          else if lib.isList v then
            map use-victoriametrics v
          else
            v;

        pin-dashboard =
          name: source:
          with builtins;
          toFile name (toJSON (use-victoriametrics (fromJSON (readFile source))));

        node-dashboard = pin-dashboard "node-dashboard.json" sources.grafana-dashboard-node;
        postgres-dashboard = pin-dashboard "postgres-dashboard.json" sources.grafana-dashboard-postgres;
        local-dashboard = pin-dashboard "grafana-dashboard.json" ../../../contrib/grafana-dashboard.json;
      in
      {
        enable = true;
        declarativePlugins = with pkgs.grafanaPlugins; [
          victoriametrics-metrics-datasource
          victoriametrics-logs-datasource
        ];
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
          datasources.settings = {
            # Grafana keeps datasources that disappear from here; this one was provisioned before.
            deleteDatasources = [
              {
                name = "Prometheus";
                orgId = 1;
              }
            ];
            datasources = [
              {
                name = "VictoriaMetrics";
                type = "victoriametrics-metrics-datasource";
                uid = "victoriametrics";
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
          };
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
