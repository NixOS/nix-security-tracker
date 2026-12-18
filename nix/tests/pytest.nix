{
  lib,
  runCommand,
  makeFontsConf,
  linkFarm,
  dejavu_fonts,
  package,
  postgresql,
  settings,
  secrets,
  database-url,
  migrated-db,
}:
let
  python = package.pythonModule.withPackages (_: [ package ] ++ package.passthru.nativeCheckInputs);
  # The browser tests take most of the time, so spread them over workers.
  # The other suites mostly spend their time creating the test database, which every worker repeats.
  pytest-args.webview = "--numprocesses 4";
in
lib.genAttrs
  [
    "shared"
    "api"
    "webview"
    "feeds"
  ]
  (
    module-name:
    runCommand "nix-security-tracker-tests-${module-name}"
      {
        nativeBuildInputs = [ python ] ++ package.passthru.nativeCheckInputs;
        inherit (package.passthru) PLAYWRIGHT_BROWSERS_PATH;
        # Chromium crashes without fonts
        FONTCONFIG_FILE = makeFontsConf { fontDirectories = [ dejavu_fonts ]; };
        DATABASE_URL = database-url;
        MIGRATED_DB = migrated-db;
        PYTEST_ADDOPTS = pytest-args.${module-name} or "";
        DJANGO_SETTINGS_MODULE = "project.settings";
        DJANGO_SETTINGS = builtins.toJSON (
          settings
          // {
            LOCAL_NIXPKGS_CHECKOUT = "nixpkgs";
            METRICS_TEXTFILE_DIR = "metrics";
            EVALUATION_LOGS_DIRECTORY = "evaluation-logs";
          }
        );
        CREDENTIALS_DIRECTORY = linkFarm "nix-security-tracker-test-credentials" secrets;
      }
      ''
        mkdir nixpkgs metrics
        pytest -c ${package.src}/pyproject.toml --rootdir . -p no:cacheprovider --postgresql-exec=${postgresql}/bin/pg_ctl --pyargs ${module-name} -v
        touch $out
      ''
  )
