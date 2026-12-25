# Migrations

`aid migrate` applies the files of `postgres/` in the order of their numbers, each once, and
records them in `schema_migrations`. The files of `sqlite/` make the same schema for the
tests; the service itself runs on PostgreSQL only. A change needs a file in both folders with
the same name.

## Numbers

`/readyz` answers 200 while the number of the newest applied migration is between
`SCHEMA_MIN` and `SCHEMA_MAX` in `app/web/readiness.py`, which are 2 and 99.

- **2 to 99**: a change the running release does not notice, such as a new table, a new
  column with a default, an index or a grant. The release before stays ready, so it can serve
  while the new one starts, and it can be put back.
- **From 100**: a change that removes or renames something, or makes a rule stricter. The
  release that used it is no longer ready once the migration is applied.

A column is therefore removed over two releases. The first stops using it and raises its
`SCHEMA_MAX` to 199, since it works with and without the column. The second has the
migration, with a number from 100. The first keeps serving while the second starts, and
releases before the first, which still need the column, stay unready.

## Rules

- Migrations only go forward. There is no file that undoes one.
- A released file is not edited. Version 4.0 is not released yet, so until then a change of
  the schema goes into the baseline.
- A new table needs its rights in the same change: `0002_grants.sql` gives each role what
  its commands use, and `tests/postgres/test_roles.py` checks the roles.
- `tests/integration/test_schema.py` compares the two engines.
