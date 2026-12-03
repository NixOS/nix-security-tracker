_: {
  imports = [
    ../../roles/staging.nix
    (import ./guest.nix "staging")
  ];
}
