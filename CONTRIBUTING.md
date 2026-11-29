# Contributing

## The service is live

A production instance runs real draws (see `docs/deploy-ubuntu.md`). Its database holds
assignments, wishlists and claims that cannot be recreated, and people hold links from emails
already sent. **Every change must be safe to deploy on top of an existing installation**, with the
update procedure of `docs/deploy-ubuntu.md` § 10 (backup, `git pull`, `uv sync`, restart).

### Every feature ships with a migration plan

Each pull request that changes behaviour includes a **Migration plan** section in its description
(write "None needed" with the reason if so). It answers:

1. **What existing deployments have that this change touches**: database rows and schema,
   `config.ini`, environment variables (`SECRET_KEY`, `SMTP_PASSWORD`, `SECRET_SANTA_CONFIG`),
   CLI flags used in scripts, URLs present in emails already sent, active sessions.
2. **How they are upgraded**: automatic (on startup) or a manual step. A manual step goes into
   `docs/deploy-ubuntu.md` § 10 and the PR description.
3. **Risks and rollback**: what happens if the migration fails halfway, and whether the previous
   version still runs on the migrated data. If it does not, say so: rollback is then "restore the
   backup", which loses everything written since.
4. **How it was tested**: against a database created by the current `main`, not only a fresh one.

### Checklist of the usual traps

- **Database schema.** `store.connect` runs at every CLI start and every gunicorn worker start,
  possibly concurrently. Migrations there must be idempotent, run inside a transaction, and be
  additive (new tables, nullable or defaulted columns). See the existing `ALTER TABLE` checks.
  Anything else (renaming or dropping a column, changing a constraint, rewriting data) needs an
  explicit, versioned migration: introduce `PRAGMA user_version` at the first such change rather
  than piling up more `PRAGMA table_info` checks. Check existing data for values the new
  constraint would reject before migrating.
- **Data fixes.** Normalising or merging existing rows (e.g. emails, people) must handle
  collisions with rows already there, and be previewable (a dry run) before being applied.
- **Configuration.** A new `config.ini` key needs a default that keeps the current behaviour;
  existing `/etc/secret-santa/config.ini` files will not have it. Renaming or removing a key must
  keep accepting the old name, or fail at startup with a message saying what to change.
- **URLs and emails.** Links in emails already sent (login links, draw pages) must keep working, or
  redirect. Changing a route is a breaking change.
- **Sessions.** Changing the session format, cookie name or `SECRET_KEY` handling signs everyone
  out; say so in the migration plan.
- **CLI.** Flags are used in operators' notes and scripts: deprecate before removing, and document
  the change in the README.
- **Permissions.** The database and its WAL sidecars stay `0600`, owned by the service user; the CLI
  runs as that same user.

### Before merging

Run the full test suite (`README.md` § Développement), and the upgrade path: copy a database made
by the current `main`, start the new version on it, and check that existing draws, wishlists and
logins still work.
