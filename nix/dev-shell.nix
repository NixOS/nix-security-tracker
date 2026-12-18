# Run tests and the development server on the host, without the VM.
# State (database, static files, ...) goes to `.dev/` in the checkout.
{
  lib,
  mkShellNoCC,
  writeShellApplication,
  linkFarm,
  makeFontsConf,
  dejavu_fonts,
  shell,
  package,
  postgresql,
  settings,
  secrets,
  root,
}:
let
  state = "${root}/.dev";
  pgdata = "${state}/postgresql";
  # Unix socket paths are limited to 107 bytes, too short for deep checkouts.
  socket = "/tmp/nix-security-tracker-${builtins.substring 0 8 (builtins.hashString "sha256" root)}";
  database = "nix-security-tracker";

  pg-up = writeShellApplication {
    name = "pg-up";
    runtimeInputs = [ postgresql ];
    text = ''
      pgdata=${lib.escapeShellArg pgdata}
      socket=${lib.escapeShellArg socket}
      [ -d "$socket" ] || mkdir -m 700 "$socket"
      if [ ! -O "$socket" ]; then
        echo "$socket belongs to another user" >&2
        exit 1
      fi
      if [ ! -e "$pgdata/PG_VERSION" ]; then
        initdb --auth=trust -D "$pgdata" >/dev/null
      elif [ "$(cat "$pgdata/PG_VERSION")" != ${lib.versions.major postgresql.version} ]; then
        echo "$pgdata is from PostgreSQL $(cat "$pgdata/PG_VERSION"), expected ${lib.versions.major postgresql.version}; remove it to start over" >&2
        exit 1
      fi
      if ! pg_ctl -D "$pgdata" status >/dev/null; then
        pg_ctl -D "$pgdata" -l "$pgdata/server.log" -w \
          -o "-k $socket -c listen_addresses=" start
      fi
      if ! psql -h "$socket" -d postgres -tAc "select 1 from pg_database where datname = '${database}'" | grep -q .; then
        createdb -h "$socket" ${database}
      fi
    '';
  };

  pg-down = writeShellApplication {
    name = "pg-down";
    runtimeInputs = [ postgresql ];
    text = ''
      pg_ctl -D ${lib.escapeShellArg pgdata} stop
    '';
  };

  manage = writeShellApplication {
    name = "manage";
    text = ''
      exec ${package.pythonEnv}/bin/python ${lib.escapeShellArg root}/src/manage.py "$@"
    '';
  };
in
mkShellNoCC {
  inputsFrom = [ shell ];
  packages = [
    pg-up
    pg-down
    manage
    postgresql
  ];

  DATABASE_URL = "postgres:///${database}?host=${socket}";
  DJANGO_SETTINGS_MODULE = "project.settings";
  # Tests start their own PostgreSQL; use the same version as production.
  PYTEST_ADDOPTS = "--postgresql-exec=${postgresql}/bin/pg_ctl";
  DJANGO_SETTINGS = builtins.toJSON (
    settings
    // rec {
      BASE_URL = "http://localhost:8000";
      CSRF_TRUSTED_ORIGINS = [ BASE_URL ];
      STATIC_ROOT = "${state}/static/";
      VITE_MANIFEST_PATH = "${root}/frontend/dist/.vite/manifest.json";
      LOCAL_NIXPKGS_CHECKOUT = "${state}/nixpkgs";
      CVE_CACHE_DIR = "${state}/cve-cache";
      METRICS_TEXTFILE_DIR = "${state}/metrics";
      EVALUATION_LOGS_DIRECTORY = "${state}/evaluation-logs";
    }
  );
  CREDENTIALS_DIRECTORY = linkFarm "nix-security-tracker-dev-credentials" secrets;
  inherit (package.passthru) PLAYWRIGHT_BROWSERS_PATH;
  # Chromium crashes without fonts
  FONTCONFIG_FILE = makeFontsConf { fontDirectories = [ dejavu_fonts ]; };

  shellHook = ''
    mkdir -p ${
      lib.escapeShellArgs [
        "${state}/nixpkgs"
        "${state}/metrics"
      ]
    }
  '';
}
