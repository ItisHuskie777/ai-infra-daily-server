#!/bin/sh
# Makes the database and its roles on an empty server, as the superuser:
#
#   aid_migrator   owns the schema; runs `aid migrate` and nothing else
#   aid_app        serve, deliver and admin
#   aid_content    the content run; cannot read a subscriber
#   aid_maintain   the daily purge
#
# The rights of the last three are granted by a migration. The official image runs this
# file once, when its data directory is empty. On a managed server run it by hand, with
# the PG* variables of psql set. The passwords come from the environment, and psql reads
# them there too, so they show neither in a process list nor in the log of the server.
set -eu

: "${AID_MIGRATOR_PASSWORD:?}" "${AID_APP_PASSWORD:?}"
: "${AID_CONTENT_PASSWORD:?}" "${AID_MAINTAIN_PASSWORD:?}"

psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 \
    --username "${POSTGRES_USER:-${PGUSER:-postgres}}" --dbname postgres <<'SQL'
\getenv migrator AID_MIGRATOR_PASSWORD
\getenv app AID_APP_PASSWORD
\getenv content AID_CONTENT_PASSWORD
\getenv maintain AID_MAINTAIN_PASSWORD
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
CREATE ROLE aid_migrator LOGIN PASSWORD :'migrator';
CREATE ROLE aid_app LOGIN PASSWORD :'app';
CREATE ROLE aid_content LOGIN PASSWORD :'content';
CREATE ROLE aid_maintain LOGIN PASSWORD :'maintain';
CREATE DATABASE aid OWNER aid_migrator
    TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C';
REVOKE ALL ON DATABASE aid FROM PUBLIC;
GRANT CONNECT ON DATABASE aid TO aid_app, aid_content, aid_maintain;
\connect aid
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO aid_migrator;
SQL
