# Host-side metrics and logs, shipped to VictoriaMetrics and VictoriaLogs on the support guest.
# Both agents buffer on disk, so nothing is lost while the support guest is down or rebooting.
{ config, ... }:
let
  topology = import ./topology.nix;
  nodeExporter = config.services.prometheus.exporters.node;
  vlagentListen = "127.0.0.1:9429";
  vmagentListen = "127.0.0.1:8429";
  instance = config.networking.hostName;
in
{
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
        "-httpListenAddr=${vmagentListen}"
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
                target = vmagentListen;
              }
              {
                job = "vlagent";
                target = vlagentListen;
              }
            ];
      };
    };

    vlagent = {
      enable = true;
      remoteWrite = {
        url = "${topology.monitoring.logsInsert}/internal/insert";
        maxDiskUsagePerUrl = "1GB";
      };
      extraArgs = [ "-httpListenAddr=${vlagentListen}" ];
    };

    journald.upload = {
      enable = true;
      settings.Upload.URL = "http://${vlagentListen}/insert/journald";
    };
  };
}
