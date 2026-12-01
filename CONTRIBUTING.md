# Contributing

## The service is live

A production instance runs real draws (see `docs/deploy-ubuntu.md`). Its database holds
assignments, wishlists and claims that cannot be recreated, and people hold emails whose links and
images point to it. **Every change must be safe to deploy on top of an existing installation**,
with the update procedure of `docs/deploy-ubuntu.md` § 10, and safe to roll back with the same
section.

### Every feature ships with a migration plan

Each pull request that changes behaviour includes a **Migration plan** section in its description
(write "None needed" with the reason if so; the pull request template has the headings). It
answers:

1. **What existing deployments have that this change touches**: database rows and schema,
   `config.ini`, environment variables (`SECRET_KEY`, `SMTP_PASSWORD`, `SECRET_SANTA_CONFIG`),
   CLI flags used in scripts, links and images in emails already sent, active sessions, Python
   dependencies.
2. **How they are upgraded**: automatic or a manual step. A manual step (including any new
   `config.ini` key the operator should set) goes into `docs/deploy-ubuntu.md` § 10 and the PR
   description.
3. **Risks and rollback**: what happens if the migration fails halfway, and whether the previous
   version still runs on the migrated data. If it does not, say so: rollback is then "restore the
   pre-update backup", which loses everything written since.
4. **How it was tested**: against a database that has real rows, created by the oldest version
   that may still be deployed (at least the current `main`; ideally a copy of production), not only
   a fresh one.

### Checklist of the usual traps

- **Database schema: when it runs.** Schema changes are new entries in the `MIGRATIONS` list of
  `secret_santa/store.py` (entry i upgrades version i to i + 1; `SCHEMA_VERSION` follows its
  length). `store.migrate` applies the pending entries under `BEGIN IMMEDIATE`, first from
  `create_app` at startup (a failing or too-new database stops the worker from booting), else
  from the first connection that finds the database behind. Every other connection, i.e. every
  web request and CLI call, only reads `PRAGMA user_version`: no write, no lock (once the
  database is in WAL mode, which the first connection sets for good). Never edit an
  entry once it has been released.
- **Database schema: how it runs.** Python's `sqlite3` does not open a transaction for DDL or
  `PRAGMA`, and `executescript` commits first: `with conn:` does **not** make a
  check-then-`ALTER TABLE` atomic, and two connections can both run the same `ALTER`. A migration must
  take the write lock explicitly (`BEGIN IMMEDIATE`, with `isolation_level=None`), re-check the
  schema version once it holds the lock, then apply all its steps and bump `PRAGMA user_version` in
  that same transaction. Code must refuse to start on a `user_version` higher than the one it
  knows, so a rollback fails loudly instead of misbehaving. `store.migrate` does all of this and
  raises `SchemaTooNewError`: add an entry to `MIGRATIONS` rather than writing a new mechanism.
- **SQLite `ALTER TABLE` limits.** `ADD COLUMN` cannot add a `PRIMARY KEY` or `UNIQUE` column, and
  a `NOT NULL` column needs a non-NULL constant default: it works on an empty table and fails on
  production's. Renaming, dropping or constraining a column means rebuilding the table (create,
  copy, drop, rename, in one transaction). Check existing data for values a new constraint would
  reject before migrating.
- **Old code on the new schema.** Prefer changes the previous version tolerates (new tables,
  nullable columns it never reads), so a code rollback alone works. When it cannot, the migration
  plan says rollback means restoring the pre-update backup.
- **Data fixes.** Normalising or merging existing rows (e.g. emails, people) must handle
  collisions with rows already there, and be previewable (a dry run) before being applied.
- **Configuration.** A new `config.ini` key needs a default that keeps the current behaviour:
  production copied `config.example.ini` once, at install, and never sees later additions. List new
  keys in § 10 so the operator can set them. Renaming or removing a key must keep accepting the old
  name, or fail at startup with a message saying what to change.
- **Links and images in sent emails.** Login links, draw pages and the images emails load from
  `/static/...` (logos, the header image whose path is stored with each draw and reused on resend)
  are permanent URLs. Changing a route or moving a static file breaks emails already in people's
  inboxes: keep the old path working or redirect it.
- **Sessions.** Changing the session format, cookie name or `SECRET_KEY` handling signs everyone
  out; say so in the migration plan.
- **CLI.** Flags are used in operators' notes and scripts: deprecate before removing, and document
  the change in the README. A CLI run started before an update keeps running the old code against
  the database the new version migrates: § 10 forbids running the CLI during an update.
- **Python and dependencies.** Production runs Ubuntu 24.04's Python 3.12 and installs with
  `uv sync --locked`. Run the tests on 3.12 when a change could depend on the version, and commit
  `uv.lock` with any dependency change (a stale lock makes the update fail halfway).
- **Permissions.** The database and its WAL sidecars stay `0600`, owned by the service user; the CLI
  runs as that same user.

### Before merging

Run the full test suite (`README.md` § Développement), and the upgrade path: copy a database with
real rows made by the current `main`, start the new version on it, and check that existing draws,
wishlists, logins and the images of a resent email still work. If the plan claims the previous
version can roll back without a restore, start `main` again on the migrated copy and check it too.
