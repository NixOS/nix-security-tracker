_: {
  imports = [
    ../../roles/production.nix
    ./guest.nix
    ./tracker.nix
  ];

  # PGTune for 8 cores and 24G, minus the ~12G that two evaluations take.
  services.postgresql.settings = {
    shared_buffers = "6GB";
    effective_cache_size = "16GB";
    maintenance_work_mem = "1536MB";
    work_mem = "7864kB";
  };
}
