# Backlog

Open items from the reviews of `web-interface` (external review of c5bef27 and Fable merge review of aa167d9, 2026-11-28). The four P1 findings, the legacy `draw.json` ignore rule and the localhost-link guard are fixed in the PR; everything below is still open. Line numbers refer to the reviewed commit.

## Before a second draw

- [ ] **A typo'd address for a returning participant cannot be fixed.** `main.py` (email corrections, ≈157-161), `store.py` `save_draw`. A person from an earlier draw entered with a mistyped address gets a second `person` row; fixing the input and running `--resend` then fails with `EmailConflictError` because the right address belongs to their older row. They can't receive the assignment or log in to the new draw without manual SQL (on main this was a plain `--resend --only`). Only possible once the DB holds an earlier draw. *Fix:* on resend, when the corrected address belongs to an existing person with no conflicting participation in this draw, re-point the participant to that person (merge) instead of refusing; tell the operator.

## P2 — correctness and security

- [ ] **A later draw renames people in earlier draws.** `store.py:205,497`, `main.py:61`. Saving a returning participant updates the shared `person.name`; resending an older draw with its original input then fails on the new name (Bob → Robert). *Fix:* snapshot display names per draw (participant row) and resolve resends by person id.
- [ ] **Whitespace in an email creates an unreachable account.** `main.py:29`, `store.py:208`, `auth.py:38`. Duplicate detection and login trim the address, persistence stores it raw. New draws are now protected (`validate_email_address` rejects any whitespace); only rows created before remain. *Fix:* normalize (strip, casefold the domain at least) at ingestion and persist the lookup value; check existing rows for collisions before migrating.
- [ ] **Zero-gift draw is saved and its page returns 500.** `main.py:104,143,215`, `templates/draw.html:9`. `giftNumber: 0` passes, saves participants without assignments, and the template indexes an empty recipient list. *Fix:* require a positive integer before drawing; render a usable page for an empty draw.
- [ ] **Logout is exempt from CSRF and revokes every device.** `web/security.py:100`, `web/routes.py:222`. SameSite=Lax still allows same-site requests from sibling origins, so a sibling subdomain can force an account-wide sign-out. *Fix:* validate the token again (and handle the stale-tab case another way), or require an exact trusted `Origin`.
- [ ] **Access logs can record a live sign-in token.** `web/routes.py:163,195`, `README.md:41`. The raw token is in the GET path; the Flask dev server and default proxy logs record it. *Fix:* redact `/login/<token>` in app and proxy logs; document the proxy setting.
- [ ] **Delete races with claim and edit.** `wishlist.py:245,279`, `store.py:358,410`. Both read a live item, then write in a separate transaction; a deletion committed in between allows a claim on, or an edit of, a removed item. *Fix:* put the state predicate in the mutation (`... WHERE deleted_at IS NULL`), map "no row changed" to the existing gone-item response.
- [ ] **Concurrent login requests bypass the 60 s resend throttle.** `auth.py:41,46`, `tests/test_auth.py:60`. Lookup and insert are separate. *Fix:* reserve the slot atomically in SQLite before scheduling the email; add a two-connection regression test.
- [ ] **Config can produce unusable invitation links (partly fixed).** `config.py:14,119`, `templates/email/draw.html` (button from `_style.html`), `README.md:40`. A real CLI run now refuses a loopback `base_url` (`main.check_public_base_url`). Still open: an optional CLI-only email without the web button, and a working loopback URL in the local setup docs.
- [ ] **Non-ASCII CSRF input raises a 500.** `web/security.py:107`. `hmac.compare_digest` on `str` requires ASCII. *Fix:* check encoding and expected shape before comparing (or compare bytes).
- [ ] **URL validation is too loose and too strict.** `wishlist.py:89,107`, `templates/_macros.html:37`. Case-sensitive prefix test: `https:` with no host passes, `HTTPS://…` fails. *Fix:* parse with `urllib.parse`, compare the lowercased scheme, require a host; apply the same rule when rendering stored items.

## From the Fable merge review (non-blocking)

- [ ] **Address corrections ignore `--only`.** `main.py:207,253-257`. Every participant whose input address differs is corrected and has sessions revoked, without confirmation; a resend with a stale input file can move a corrected login back to the wrong mailbox. *Fix:* restrict corrections to the `--only` selection, and ask for confirmation (or require a `--fix-addresses` flag).
- [ ] **No way to void a draw.** A botched draw redone under a new name stays visible in the web app with its old assignments. *Fix:* a CLI `--delete-draw NAME` (with confirmation) or an `archived` flag hidden from the web app.
- [ ] **10 s SMTP timeout also applies to the CLI.** `mailer.py:24`. A server slow to acknowledge DATA now fails mid-send ("may already have received"). Main had no timeout. *Fix:* 60 s (or none) for the CLI, keep 10 s for the web.
- [ ] **0600 is re-applied on every connect.** `store.py:155-158`. CLI and gunicorn must run as the same Unix user; a group-shared DB is tightened back by its owner. *Fix:* document it in the README (or only tighten at creation).
- [ ] **README has no production section.** gunicorn invocation, `SECRET_SANTA_CONFIG`, `SMTP_PASSWORD` in the service environment, a strong `SECRET_KEY` (`create_app` accepts any non-empty key, e.g. `dev`; with client-side sessions the key is the whole auth). A missing `SMTP_PASSWORD` makes every login silently send nothing (only logged). *Fix:* add the section; refuse short/known-weak keys outside debug; log loudly at startup when SMTP is not usable.
- [ ] **`join_names` hard-codes "et".** `emails.py`. English templates get "Alice et Bob" when `giftNumber ≥ 2` (`config.example.ini` is now French). *Fix:* a config option for the joining word, if English configs matter.
- [ ] **`--dry --resend` creates the DB file** when `--db` points to a missing path (`main.py:105` → `store.connect`), leaving a stray empty database after a typo. *Fix:* open read-only / refuse a missing file for dry and resend.

## P2 — UX

- [ ] **Restoring an item deleted in another tab loses the recovered draft.** `templates/partials/item_edit_gone.html:8`, `tests/e2e/test_fixes.py:110`. "Annuler la suppression" restores the stored version and drops the edit shown on screen. *Fix:* restore and apply the draft in one action, or reopen the editor with the draft; extend the e2e test through saving.
- [ ] **A long valid title breaks mobile reflow in "Mes réservations".** `static/app.css:336`, `templates/partials/my_claims.html:12`. A 60-char title makes a 320 px viewport 669 px wide. *Fix:* `min-width: 0` on the flex child + `overflow-wrap: anywhere`; e2e asserting document width at 320 px with a populated reservation.

## Product

- [ ] **Make "Mes réservations" actionable:** link each reservation to the item (and its URL) and offer "Annuler" there. `templates/partials/my_claims.html:12`.
- [ ] **Explain the resend cooldown:** the "Renvoyer" button stays enabled during the 60 s cooldown and pressing it shows the same success page. Give neutral timing feedback, identical for known and unknown addresses. `templates/login_sent.html:14`, `auth.py:42`.

## Code quality

- [ ] **Move schema creation/migration out of the per-request connection.** `web/deps.py:32`, `store.py:137`. Run a versioned migration once at startup (or via a CLI command) before workers serve traffic.

## Testing gaps

- [ ] The axe gate only fails on serious/critical violations; the reflow bug above slipped past it. Add a document-width check at 320 px on every screen.
- [ ] Not verified yet: production SMTP, reverse-proxy settings, Safari, screen readers (reveal, validation errors, claim updates).
