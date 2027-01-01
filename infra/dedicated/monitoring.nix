# Host-side metrics and logs, shipped to VictoriaMetrics and VictoriaLogs on the support guest.
# Both agents buffer on disk, so nothing is lost while the support guest is down or rebooting.
{ config, topology, ... }:
let
  nodeExporter = config.services.prometheus.exporters.node;
  instance = config.networking.hostName;
in
{
  imports = [ ./log-shipping.nix ];

  services = {
    # The default collectors include zfs (ARC, pool state) and hwmon.
    prometheus.exporters.node = {
      enable = true;
      listenAddress = "127.0.0.1";
      enabledCollectors = [ "systemd" ];
    };

    vmagent = {
      enable = true;
      remoteWrite.url = topology.monitoring.metricsWrite;
      extraArgs = [
        "-httpListenAddr=127.0.0.1:8429"
        "-remoteWrite.maxDiskUsagePerURL=1GB"
      ];
      prometheusConfig = {
        global.scrape_interval = "30s";
        scrape_configs =
          map
            (
              { job, target }:
              {
                job_name = job;
                static_configs = [
                  {
                    targets = [ target ];
                    labels = { inherit instance; };
                  }
                ];
              }
            )
            [
              {
                job = "node";
                target = "127.0.0.1:${toString nodeExporter.port}";
              }
              {
                job = "vmagent";
                target = "127.0.0.1:8429";
              }
              {
                job = "vlagent";
                target = "127.0.0.1:9429";
              }
            ];
      };
    };
  };
}
