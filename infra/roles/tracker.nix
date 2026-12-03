# What production and staging have in common, independent of where they run.
{ lib, pkgs, ... }:
let
  sectracker = import ../../. { inherit pkgs; };
in
{
  imports = [
    sectracker.module
    ../common.nix
  ];

  nixpkgs.overlays = sectracker.overlays;
  services = {
    nginx = {
      enable = true;
      recommendedTlsSettings = true;
      recommendedProxySettings = true;
      recommendedGzipSettings = true;
      recommendedOptimisation = true;
    };
    postgresql = {
      enableJIT = true;
      # Defaults, so hosts with more memory can override them.
      settings = lib.mapAttrs (_: lib.mkDefault) {
        # Derived using PGTune for an 8 core, 16GB RAM host
        max_connections = 200;
        shared_buffers = "4GB";
        effective_cache_size = "12GB";
        maintenance_work_mem = "1GB";
        checkpoint_completion_target = "0.9";
        wal_buffers = "16MB";
        default_statistics_target = 100;
        random_page_cost = "1.1";
        effective_io_concurrency = 200;
        work_mem = "5242kB";
        huge_pages = "off";
        min_wal_size = "1GB";
        max_wal_size = "4GB";
        max_worker_processes = 8;
        max_parallel_workers_per_gather = 4;
        max_parallel_workers = 8;
        max_parallel_maintenance_workers = 4;
        max_locks_per_transaction = 256;
      };
      authentication = ''
        local all all trust
      '';
    };
    postgresqlBackup = {
      enable = true;
      databases = [ "nix-security-tracker" ];
    };
  };
  security.acme.acceptTerms = true;
  security.acme.defaults.email = "infra@nixos.org";

  nix.optimise.automatic = true;

  # Postgres 15 and the rest of the state predate later releases' defaults.
  system.stateVersion = "24.05";
}
