#!@shell@
# Usage: restore-migrated-db DATABASE [ROLE]
#
# Restores the migrated database into DATABASE, which must exist and be empty, with ROLE owning what it creates.
# Run it as a superuser: the database's settings can belong to extensions that this session hasn't loaded,
# and only a superuser may set those.
set -eu
@postgresql@/bin/pg_restore --no-owner --no-privileges --exit-on-error ${2:+--role="$2"} --dbname="$1" @out@/migrated.dump
@postgresql@/bin/psql --dbname="$1" --no-psqlrc --quiet --set=ON_ERROR_STOP=1 --set=db="$1" --file=@out@/database-settings.sql
