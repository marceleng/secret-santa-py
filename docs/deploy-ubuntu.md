# Deploying on Ubuntu 24.04 LTS

Target: one Ubuntu 24.04.5 server with nginx already installed. The app runs under
gunicorn, managed by systemd, behind nginx. Let's Encrypt provides the certificate.
The site is HTTPS only.

"Up at all times" on a single server means: every process restarts on its own after a
crash, everything comes back after a reboot, the certificate renews itself, and an
external checker tells you when the server itself is down. It does not survive the
loss of the server; that would take a second host.

Replace `santa.example.com` with your domain everywhere below. Commands assume a
non-root admin with sudo.

## Docker or local install?

| | Local (uv + systemd) | Docker |
|---|---|---|
| Restart on crash or reboot | `Restart=always` + `enable` | `restart: unless-stopped` + the Docker daemon |
| Draw CLI (interactive SMTP password prompt) | runs on the host as the service user | `docker compose exec -it` |
| Python security patches | Ubuntu's Python, patched by unattended-upgrades | rebuild the image yourself |
| Updates | `git pull`, `uv sync`, restart | rebuild the image, recreate the container |
| Extra pieces | none (Python 3.12 ships with Ubuntu, sqlite is in the stdlib) | Docker Engine, a Dockerfile (the repo has none), a compose file |
| Firewall | gunicorn listens on 127.0.0.1 only | `-p 8000:8000` bypasses ufw: publish `127.0.0.1:8000:8000` |

**Recommendation: local install.** The app has no system dependencies, nginx and
certbot are on the host anyway, and a local install gets Python security fixes from
Ubuntu without rebuilding anything. Docker becomes worth it if this host runs several
apps with conflicting runtimes, or if you already run everything in containers.

The rest of this guide is the local install.

## 1. Prerequisites

- A DNS `A` record (and `AAAA` if the server has IPv6) for `santa.example.com`
  pointing to the server.
- Ports 80 and 443 reachable from the internet. Let's Encrypt validates over port 80,
  so keep it open; nginx redirects it to HTTPS.
- An SMTP account that supports implicit TLS on port 465 (STARTTLS/587 is not
  supported).

```sh
sudo apt update
sudo apt install -y git certbot python3-certbot-nginx sqlite3
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
```

Firewall: if ufw is already your firewall, just allow the web ports:

```sh
sudo ufw allow 'Nginx Full'
```

If ufw is not enabled yet, check first what else listens on this server
(`sudo ss -tlnp`) and allow it, SSH in particular if it is not on port 22. Enabling
ufw blocks everything not allowed.

```sh
sudo ufw allow OpenSSH          # or: sudo ufw allow <your ssh port>/tcp
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

## 2. Service user and directories

The web app and the draw CLI must run as the **same** user: the database is created
`0600` and the mode is reapplied on every connection.

```sh
sudo useradd --system --home-dir /opt/secret-santa --create-home \
    --shell /usr/sbin/nologin santa
sudo chmod 755 /opt/secret-santa                                 # code only, no secrets
sudo install -d -o santa -g santa -m 700 /var/lib/secret-santa   # database
sudo install -d -o root  -g santa -m 750 /etc/secret-santa       # config + secrets
```

## 3. Code and virtualenv

```sh
sudo -H -u santa git clone <repository-url> /opt/secret-santa/app
sudo -H -u santa uv sync --directory /opt/secret-santa/app --locked --no-dev --compile-bytecode
```

If the repository is private, `santa` needs its own read-only credentials: a deploy
key in `/opt/secret-santa/.ssh/` or an HTTPS access token.

`--locked` installs exactly what `uv.lock` pins and fails if the lock file is stale.
`--compile-bytecode` saves recompiling on every start (the service cannot write
`.pyc` files). The venv uses Ubuntu's Python 3.12.

Custom email header image: the `private/` image directory is git-ignored, so copy the
PNG yourself (it survives `git pull`). Static files are public, so give it an unguessable
name (`python -c "import secrets; print(secrets.token_urlsafe(16))"`) and set
`header image=private/<random-name>.png` in the config:

```sh
sudo install -D -o santa -g santa -m 644 header.png \
    /opt/secret-santa/app/secret_santa/web/static/img/private/<random-name>.png
```

The app does not need the image to start. Instead, `main.py` checks over HTTP that the
image is served by the web app before it sends a draw, and refuses to send otherwise.
A resend reuses the image saved with the draw.

## 4. Configuration

```sh
sudo install -o root -g santa -m 640 /opt/secret-santa/app/config.example.ini \
    /etc/secret-santa/config.ini
sudo editor /etc/secret-santa/config.ini
```

Set the SMTP server and sender. **Set `login` explicitly** in `[SMTP Server]`:

```ini
[SMTP Server]
domain=smtp.example.com
port=465
login=santa@example.com
```

Without it, the draw CLI (which does not see `SMTP_PASSWORD`, see section 9) connects
without authenticating: it saves the draw, then every send is refused.

Then the `[Web]` section:

```ini
[Web]
base_url=https://santa.example.com
db=/var/lib/secret-santa/secret_santa.db
secure_cookies=true
```

`base_url` is what goes into the emails (draw email and login links). It must be the
public HTTPS address.

Secrets go in a separate file that only root (and so systemd) can read:

```sh
sudo install -o root -g root -m 600 /dev/null /etc/secret-santa/env
openssl rand -hex 32                     # copy the output for SECRET_KEY
sudoedit /etc/secret-santa/env
```

```sh
SECRET_KEY=<the 64 hex characters>
SMTP_PASSWORD='<the SMTP password>'
SECRET_SANTA_CONFIG=/etc/secret-santa/config.ini
```

- Keep the single quotes around the password: systemd interprets `"` and `\` in this
  file. A password that itself contains `'` needs `\'`.
- `SECRET_KEY` signs the session cookies: whoever has it can log in as anyone. Never
  use a short or guessable value. Changing it logs everybody out.
- Without `SMTP_PASSWORD` the app starts, but every login email fails (only logged).
  Section 8 checks it.

## 5. systemd service

`/etc/systemd/system/secret-santa.service`:

```ini
[Unit]
Description=Secret Santa web app
After=network-online.target
Wants=network-online.target
# Never give up restarting.
StartLimitIntervalSec=0

[Service]
User=santa
Group=santa
WorkingDirectory=/opt/secret-santa/app
EnvironmentFile=/etc/secret-santa/env
# No access log: login links carry their token in the URL. nginx logs requests.
ExecStart=/opt/secret-santa/app/.venv/bin/gunicorn \
    --bind 127.0.0.1:8000 --workers 2 --no-control-socket \
    "secret_santa.web:create_app()"
Restart=always
RestartSec=2

# Hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/secret-santa

[Install]
WantedBy=multi-user.target
```

nginx as packaged by Ubuntu does not restart after a crash. Add
`/etc/systemd/system/nginx.service.d/restart.conf`:

```ini
[Service]
Restart=on-failure
RestartSec=2
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now secret-santa
systemctl status secret-santa
curl -sI http://127.0.0.1:8000/login | head -1    # expect 200
```

Two workers are enough for a family-sized group. SQLite runs in WAL mode, so several
workers are safe.

## 6. nginx and the certificate

Get the certificate before exposing the app, so it is never served over plain HTTP.
`/etc/nginx/sites-available/secret-santa`, first version:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name santa.example.com;
    return 404;
}
```

```sh
sudo ln -s /etc/nginx/sites-available/secret-santa /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d santa.example.com --redirect --hsts -m you@example.com --agree-tos
```

Certbot turns this block into the HTTPS block (`listen 443 ssl`, certificate paths,
HSTS header) and adds a new port-80 block that redirects to HTTPS.

Now edit the file again: in the block that has `listen 443 ssl`, replace
`return 404;` with:

```nginx
    client_max_body_size 1m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        # gunicorn trusts these from 127.0.0.1: never pass the client's own.
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Login links carry a live token (valid 30 minutes): keep them out of the logs.
    # A regex, not `location /login/`: that prefix form makes nginx 301 /login to
    # /login/, which the app does not serve.
    location ~ ^/login/. {
        access_log off;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
```

```sh
sudo nginx -t && sudo systemctl reload nginx
```

## 7. Staying up

| Risk | Covered by | Check |
|---|---|---|
| gunicorn crashes | `Restart=always` | `sudo systemctl kill secret-santa`, then `systemctl status secret-santa` shows it back |
| nginx crashes | the `restart.conf` drop-in | `systemctl show nginx -p Restart` |
| Server reboot | `systemctl enable` on both services | `systemctl is-enabled secret-santa nginx` |
| Certificate expiry | `certbot.timer`, renews 30 days ahead and reloads nginx | `systemctl list-timers certbot.timer` and `sudo certbot renew --dry-run` |
| Ubuntu security updates | unattended-upgrades (on by default) | `systemctl list-timers apt-daily-upgrade.timer` |
| Python dependency updates | not automatic: they are pinned in `uv.lock` | update the lock in the repo, then section 10 |
| Server down | external uptime checker | see below |
| Lost database | daily backup below | `ls /var/lib/secret-santa/backups` |

External monitoring: point any uptime checker at `https://santa.example.com/login`
(expect 200), with certificate-expiry alerts on. Let's Encrypt no longer emails about
expiring certificates.

Daily backup, keeping one copy per weekday. `/etc/cron.daily/secret-santa-backup`:

```sh
#!/bin/sh
set -e
install -d -o santa -g santa -m 700 /var/lib/secret-santa/backups
runuser -u santa -- sqlite3 /var/lib/secret-santa/secret_santa.db \
    ".backup '/var/lib/secret-santa/backups/secret_santa-$(date +%u).db'"
```

```sh
sudo chmod 755 /etc/cron.daily/secret-santa-backup
```

These backups sit on the same disk. Copy them elsewhere if losing the server must not
lose the wishlists.

Restoring a backup:

```sh
sudo systemctl stop secret-santa
sudo rm -f /var/lib/secret-santa/secret_santa.db-wal /var/lib/secret-santa/secret_santa.db-shm
sudo install -o santa -g santa -m 600 /var/lib/secret-santa/backups/secret_santa-3.db \
    /var/lib/secret-santa/secret_santa.db
sudo systemctl start secret-santa
```

## 8. Check the deployment

```sh
curl -sI http://santa.example.com/  | head -1                              # 301 to https
curl -sI https://santa.example.com/login | grep -iE '^HTTP|strict-transport' # 200 + HSTS
```

Then open the site, ask for a login link with an address of a participant and check
it arrives. If it does not:

```sh
journalctl -u secret-santa -n 50
```

## 9. Running the draw

Run the CLI as the service user so it writes to the same database. It cannot read
`/etc/secret-santa/env`, so it asks for the SMTP password of the `login` set in
section 4.

```sh
sudo install -o santa -g santa -m 600 input.json /var/lib/secret-santa/input.json
APP=/opt/secret-santa/app
sudo -H -u santa $APP/.venv/bin/python $APP/main.py -c /etc/secret-santa/config.ini \
    --dry /var/lib/secret-santa/input.json                                     # check first
sudo -H -u santa $APP/.venv/bin/python $APP/main.py -c /etc/secret-santa/config.ini \
    --draw-name noel-2026 /var/lib/secret-santa/input.json
```

To resend emails from a saved draw, add `--resend` (and `--only NAME` for one person)
with the same `--draw-name`.

The web app sees the draw immediately: no restart needed.

## 10. Updating

Read the migration plan of every pull request merged since the deployed commit first: it
lists manual steps and new `config.ini` keys, and says whether rolling back needs a restore.

Do not run the CLI (section 9) during an update: a draw or resend started before it keeps
running the old code against the database the new version may migrate.

Take a separate pre-update backup. The daily backup overwrites one file per weekday, so a
second run after a bad update on the same day would replace the good copy:

```sh
APP=/opt/secret-santa/app
STAMP=$(date +%Y%m%d-%H%M%S)
PRE=/var/lib/secret-santa/backups/pre-update-$STAMP
sudo install -d -o santa -g santa -m 700 $PRE
sudo -u santa sqlite3 /var/lib/secret-santa/secret_santa.db ".backup '$PRE/secret_santa.db'"
sudo cp -p /etc/secret-santa/config.ini $PRE/
sudo cp -a $APP/secret_santa/web/static/img/private $PRE/ 2>/dev/null || true
sudo -H -u santa git -C $APP rev-parse HEAD | sudo tee $PRE/commit
```

Then update:

```sh
sudo -H -u santa git -C $APP pull --ff-only &&
sudo -H -u santa uv sync --directory $APP --locked --no-dev --compile-bytecode &&
sudo systemctl restart secret-santa
```

The restart refuses connections for a second or two (nginx answers 502). A login
email being sent at that exact moment can be lost; the person only has to ask again.

Check the deployment (section 8) and `journalctl -u secret-santa -n 50`.

### Rolling back

In a new shell, set `APP` again and `PRE` to the `pre-update-*` directory of the update.
If the migration plans say the previous version runs on the migrated database, going back
to the previous commit is enough:

```sh
sudo -H -u santa git -C $APP checkout $(cat $PRE/commit) &&
sudo -H -u santa uv sync --directory $APP --locked --no-dev --compile-bytecode &&
sudo systemctl restart secret-santa
```

The database records its schema version, and the code refuses to start (web app and CLI)
on a database migrated by a newer version: then a code rollback is not enough.

Otherwise, also restore the pre-update database (everything written since the update is
lost), after stopping the service:

```sh
sudo systemctl stop secret-santa
sudo -H -u santa git -C $APP checkout $(cat $PRE/commit)
sudo -H -u santa uv sync --directory $APP --locked --no-dev --compile-bytecode
sudo rm -f /var/lib/secret-santa/secret_santa.db-wal /var/lib/secret-santa/secret_santa.db-shm
sudo install -o santa -g santa -m 600 $PRE/secret_santa.db /var/lib/secret-santa/secret_santa.db
sudo install -o root -g santa -m 640 $PRE/config.ini /etc/secret-santa/config.ini
sudo systemctl start secret-santa
```

The checkout leaves the clone on a detached HEAD: once the fix is merged, go back with
`sudo -H -u santa git -C $APP checkout main` before the next update. Delete old
`pre-update-*` directories once the update has proven itself.

## Logs

```sh
journalctl -u secret-santa -f          # app errors, failed emails
sudo tail -f /var/log/nginx/access.log /var/log/nginx/error.log
```
