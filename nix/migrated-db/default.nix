# A database with every migration applied, as a dump for test databases to start from.
#
# Applying the migrations to an empty database takes about 10 seconds of CPU, mostly spent by Django
# rebuilding the model state after each operation. Without the dump, every test suite, every pytest
# worker and the VM test would repeat that.
#
# The migrations run without the application: only the migration files are taken from the source,
# and the few application modules they import are replaced by stand-ins (`stubs`). So the dump only
# rebuilds when the migrations change.
#
# `bin/restore-migrated-db` restores it into an existing, empty database, with the database's settings,
# which a dump leaves out. Whoever restores it still runs the application's `migrate`,
# which applies whatever the dump misses and creates the content types and permissions.
{
  lib,
  runCommand,
  runtimeShell,
  package,
  postgresql,
}:
let
  # The application's dependencies, but not the application.
  python = package.pythonModule.withPackages (_: package.passthru.dependencies);
  migrations =
    with lib.fileset;
    toSource {
      root = ../../src;
      fileset = unions (
        map (fileFilter (file: file.hasExt "py")) [
          ../../src/shared/migrations
          ../../src/webview/migrations
        ]
      );
    };
in
runCommand "nix-security-tracker-migrated-db"
  {
    nativeBuildInputs = [
      postgresql
      python
    ];
  }
  ''
    cp -r ${./stubs} src
    chmod -R u+w src
    cp -r ${migrations}/. src/
    cp ${./settings.py} src/migrated_db_settings.py

    export PGHOST=$PWD/socket PGUSER=postgres
    mkdir "$PGHOST"
    initdb --pgdata=pgdata --username=postgres --auth=trust --no-sync > /dev/null
    pg_ctl --pgdata=pgdata --options="-c listen_addresses= -k $PGHOST -c fsync=off" --log=postgres.log --wait start
    createdb migrated

    PYTHONPATH=$PWD/src \
    DJANGO_SETTINGS_MODULE=migrated_db_settings \
    DATABASE_URL="postgres://postgres@/migrated?host=$PGHOST" \
      python ${./migrate.py}

    mkdir -p $out/bin
    pg_dump --format=custom --no-owner --no-privileges --dbname=migrated --file=$out/migrated.dump
    # Settings that migrations made with `ALTER DATABASE`, for psql to apply to the database named `db`.
    psql --dbname=migrated --no-psqlrc --tuples-only --no-align --command="
      SELECT format('ALTER DATABASE :\"db\" SET %s = %L;', split_part(setting, '=', 1), substr(setting, strpos(setting, '=') + 1))
      FROM pg_db_role_setting, unnest(setconfig) AS setting
      WHERE setrole = 0 AND setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
    " > $out/database-settings.sql
    pg_ctl --pgdata=pgdata --wait stop

    substitute ${./restore.sh} $out/bin/restore-migrated-db \
      --subst-var-by shell ${runtimeShell} \
      --subst-var-by postgresql ${postgresql} \
      --subst-var out
    chmod +x $out/bin/restore-migrated-db
  ''
