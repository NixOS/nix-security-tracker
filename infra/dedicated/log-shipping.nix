# Ships the journal to VictoriaLogs on the support guest
{ topology, ... }:
let
  vlagentListen = "127.0.0.1:9429";
in
{
  services = {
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

  systemd.services.systemd-journal-upload = {
    wants = [ "vlagent.service" ];
    after = [ "vlagent.service" ];
  };
}
