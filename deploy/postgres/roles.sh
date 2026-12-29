#!/bin/sh
# Makes the database and its roles, or sets the passwords of roles that exist:
#
#   aid_migrator   owns the schema; runs `aid migrate` and nothing else
#   aid_api        `aid serve`
#   aid_app        `aid deliver`
#   aid_operator   `aid admin` and `aid import-legacy`
#   aid_content    the content run; cannot read a subscriber
#   aid_maintain   the daily purge
#   aid_readonly   a person who looks for a fault with SQL; sees no address
#   aid_departures the daily export of who has left, for a restore (docs/privacy.md)
#
# The rights of all but the first are granted by a migration. The official image runs this
# file once, when its data directory is empty. On a managed server run it by hand, with
# the PG* variables of psql set, as a superuser or as an administrator with CREATEROLE
# and CREATEDB. It can be run again, and goes on where it stopped.
#
# The passwords come from the environment. psql turns each into its SCRAM verifier before
# it sends it, so none shows in a process list or in the log of the server.
set -eu

: "${AID_MIGRATOR_PASSWORD:?}" "${AID_API_PASSWORD:?}" "${AID_APP_PASSWORD:?}"
: "${AID_OPERATOR_PASSWORD:?}" "${AID_CONTENT_PASSWORD:?}"
: "${AID_MAINTAIN_PASSWORD:?}" "${AID_READONLY_PASSWORD:?}"
: "${AID_DEPARTURES_PASSWORD:?}"

run_psql() {
    psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 \
        --username "${POSTGRES_USER:-${PGUSER:-postgres}}" --dbname postgres
}

run_psql <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', wanted)
FROM unnest(ARRAY['aid_migrator', 'aid_api', 'aid_app', 'aid_operator',
  'aid_content', 'aid_maintain', 'aid_readonly', 'aid_departures']) AS wanted
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = wanted) \gexec
-- The migration makes a role that it misses, without a login. The change of a password
-- without a gap closes the first login.
SELECT format('ALTER ROLE %I LOGIN', rolname) FROM pg_roles
WHERE rolname IN ('aid_migrator', 'aid_api', 'aid_app', 'aid_operator',
  'aid_content', 'aid_maintain', 'aid_readonly', 'aid_departures')
  AND NOT rolcanlogin \gexec
ALTER ROLE aid_readonly SET default_transaction_read_only = on;
ALTER ROLE aid_readonly SET statement_timeout = '30s';
ALTER ROLE aid_departures SET default_transaction_read_only = on;
SQL

# Without a terminal psql reads the password from its input.
set_password() {
    printf '%s\n%s\n' "$2" "$2" | setsid psql --no-psqlrc --quiet \
        --set ON_ERROR_STOP=1 --username "${POSTGRES_USER:-${PGUSER:-postgres}}" \
        --dbname postgres --command "\\password $1" 2>/dev/null || {
        echo "the password of $1 could not be set" >&2
        exit 1
    }
}

set_password aid_migrator "$AID_MIGRATOR_PASSWORD"
set_password aid_api "$AID_API_PASSWORD"
set_password aid_app "$AID_APP_PASSWORD"
set_password aid_operator "$AID_OPERATOR_PASSWORD"
set_password aid_content "$AID_CONTENT_PASSWORD"
set_password aid_maintain "$AID_MAINTAIN_PASSWORD"
set_password aid_readonly "$AID_READONLY_PASSWORD"
set_password aid_departures "$AID_DEPARTURES_PASSWORD"

run_psql <<'SQL'
-- An administrator who is no superuser may give a database only to a role whose place it
-- can take.
SELECT format('GRANT aid_migrator TO %I WITH INHERIT TRUE, SET TRUE', current_user)
FROM pg_roles WHERE rolname = current_user AND NOT rolsuper \gexec
SELECT 'CREATE DATABASE aid OWNER aid_migrator TEMPLATE template0 '
  'ENCODING ''UTF8'' LC_COLLATE ''C'' LC_CTYPE ''C'''
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'aid') \gexec
SET ROLE aid_migrator;
REVOKE ALL ON DATABASE aid FROM PUBLIC;
GRANT CONNECT ON DATABASE aid TO aid_api, aid_app, aid_operator, aid_content,
  aid_maintain, aid_readonly, aid_departures;
RESET ROLE;
\connect aid
SET ROLE aid_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO aid_migrator;
SQL
