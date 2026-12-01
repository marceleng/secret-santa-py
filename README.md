# Secret Santa

Draw from the command line (`main.py`), then let everyone find their person and share wishlists
on a small web app (`secret_santa/web`).

## Tirage en ligne de commande

```sh
python main.py [options] input.json
```

Le tirage est enregistré dans la base SQLite (la même que celle de l'application web), jamais
dans un fichier : la base est l'unique trace d'un tirage.

- Tirage réel : `python main.py --draw-name Noel2026 input.json`. Le nom du tirage doit être
  inédit (un tirage existant n'est jamais écrasé, refusé avant la demande du mot de passe SMTP).
  Ordre : vérification de l'entrée, nom libre, mot de passe, tirage, rendu de tous les messages,
  connexion SMTP, enregistrement du tirage, envoi des emails.
- `--dry` : affiche les emails sans rien envoyer ni enregistrer.
- `--resend` : renvoie les emails depuis le tirage enregistré sous `--draw-name`, sans retirer.
  `--only NOM` (répétable) limite l'envoi à certains joueurs. Les adresses viennent du fichier
  d'entrée : on peut donc corriger une adresse refusée avant de renvoyer. Une adresse corrigée
  est aussi mise à jour dans la base (pour tous les tirages de la personne) : l'ancienne boîte perd
  l'accès web, les sessions et liens de connexion en cours sont invalidés. `--dry --resend`
  annonce ces corrections sans les appliquer. Les noms des joueurs doivent être uniques et
  chaque adresse doit être une adresse simple (sans nom, virgule ni chevrons).
- En cas d'échec ou de Ctrl-C pendant l'envoi, le script liste qui a reçu son email, qui a été
  refusé (adresse invalide, 5xx) ou était en cours d'envoi, et affiche la commande `--resend`
  exacte pour les autres. Une erreur temporaire (4xx) arrête l'envoi ; un 421 est retenté une fois
  sur une nouvelle connexion.

Options : `-d/--dry`, `-c/--config`, `--db` (défaut : `[Web] db` de la configuration),
`--draw-name`, `--resend`, `--only`, `--smtp-login` (défaut : `login` de `[SMTP Server]`).
Le mot de passe SMTP vient de `SMTP_PASSWORD` ou d'une invite.

La base contient les attributions et les adresses : elle est créée en mode `0600` ; placez-la dans
un répertoire non lisible par les autres utilisateurs (`chmod 700`).

Changement incompatible : `--draw-file` / `draw.json` (et l'ancien `--logfile`) sont remplacés par
`--db` / `--draw-name`. Un `draw.json` existant n'est pas importé.

## Développement

**The service is live**: every change must upgrade existing deployments safely and every feature
ships with a migration plan. Read [CONTRIBUTING.md](CONTRIBUTING.md) before starting.

Run the web app locally (plain http, so cookies must not be `Secure`):

```sh
cp config.example.ini config.ini     # set secure_cookies=false in [Web] for local http
SECRET_KEY=dev uv run flask --app "secret_santa.web:create_app" run
```

Tests:

```sh
uv run pytest            # unit and web tests (browser tests are deselected)
uv run pytest -m e2e     # browser tests (Playwright); also regenerates the screenshots
uv run ruff check . && uv run mypy
```

The browser tests need Chromium once: `uv run playwright install chromium`.
Screenshots are written to `tests/e2e/screenshots/` (git-ignored).
