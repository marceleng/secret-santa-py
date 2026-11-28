# Backlog

Open items from the external review of `web-interface` (commit c5bef27, 2026-11-28). The four P1 findings are fixed in the PR; everything below is still open. Line numbers refer to c5bef27.

## P2 — correctness and security

- [ ] **A later draw renames people in earlier draws.** `store.py:205,497`, `main.py:61`. Saving a returning participant updates the shared `person.name`; resending an older draw with its original input then fails on the new name (Bob → Robert). *Fix:* snapshot display names per draw (participant row) and resolve resends by person id.
- [ ] **Whitespace in an email creates an unreachable account.** `main.py:29`, `store.py:208`, `auth.py:38`. Duplicate detection and login trim the address, persistence stores it raw. *Fix:* normalize (strip, casefold the domain at least) at ingestion and persist the lookup value; check existing rows for collisions before migrating.
- [ ] **Zero-gift draw is saved and its page returns 500.** `main.py:104,143,215`, `templates/draw.html:9`. `giftNumber: 0` passes, saves participants without assignments, and the template indexes an empty recipient list. *Fix:* require a positive integer before drawing; render a usable page for an empty draw.
- [ ] **Legacy `draw.json` no longer git-ignored.** `.gitignore:139`, `README.md:32`. Existing installs may still have the file, full of assignments. *Fix:* keep the `draw.json` pattern next to the SQLite patterns.
- [ ] **Logout is exempt from CSRF and revokes every device.** `web/security.py:100`, `web/routes.py:222`. SameSite=Lax still allows same-site requests from sibling origins, so a sibling subdomain can force an account-wide sign-out. *Fix:* validate the token again (and handle the stale-tab case another way), or require an exact trusted `Origin`.
- [ ] **Access logs can record a live sign-in token.** `web/routes.py:163,195`, `README.md:41`. The raw token is in the GET path; the Flask dev server and default proxy logs record it. *Fix:* redact `/login/<token>` in app and proxy logs; document the proxy setting.
- [ ] **Delete races with claim and edit.** `wishlist.py:245,279`, `store.py:358,410`. Both read a live item, then write in a separate transaction; a deletion committed in between allows a claim on, or an edit of, a removed item. *Fix:* put the state predicate in the mutation (`... WHERE deleted_at IS NULL`), map "no row changed" to the existing gone-item response.
- [ ] **Concurrent login requests bypass the 60 s resend throttle.** `auth.py:41,46`, `tests/test_auth.py:60`. Lookup and insert are separate. *Fix:* reserve the slot atomically in SQLite before scheduling the email; add a two-connection regression test.
- [ ] **Config can produce unusable invitation links.** `config.py:14,119`, `templates/email/draw.html:12`, `README.md:40`. A CLI config without `[Web]` inherits `localhost`, and the HTML draw email always shows the web button. *Fix:* require an explicit public `base_url` for real runs that link to the web app; allow a CLI-only email; show a working loopback URL in the local setup docs.
- [ ] **Non-ASCII CSRF input raises a 500.** `web/security.py:107`. `hmac.compare_digest` on `str` requires ASCII. *Fix:* check encoding and expected shape before comparing (or compare bytes).
- [ ] **URL validation is too loose and too strict.** `wishlist.py:89,107`, `templates/_macros.html:37`. Case-sensitive prefix test: `https:` with no host passes, `HTTPS://…` fails. *Fix:* parse with `urllib.parse`, compare the lowercased scheme, require a host; apply the same rule when rendering stored items.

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
