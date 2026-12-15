# Environment for running the application outside its NixOS service: the pytest
# derivations and the dev shell. Settings, dummy secrets and PostgreSQL come from the
# server in the VM test, so all three run the same configuration.
# The NixOS service sets its own environment in `configuration.nix`.
{
  linkFarm,
  makeFontsConf,
  dejavu_fonts,
  package,
  postgresql,
  settings,
  secrets,
}:
{
  database-url,
  # Merged into `settings`, mostly paths for state.
  overrides ? { },
}:
{
  DATABASE_URL = database-url;
  DJANGO_SETTINGS_MODULE = "project.settings";
  DJANGO_SETTINGS = builtins.toJSON (settings // overrides);
  CREDENTIALS_DIRECTORY = linkFarm "nix-security-tracker-dummy-credentials" secrets;
  # Tests start their own PostgreSQL; use the same version as the VM test.
  PYTEST_ADDOPTS = "--postgresql-exec=${postgresql}/bin/pg_ctl";
  inherit (package.passthru) PLAYWRIGHT_BROWSERS_PATH;
  # Chromium crashes without fonts
  FONTCONFIG_FILE = makeFontsConf { fontDirectories = [ dejavu_fonts ]; };
}
