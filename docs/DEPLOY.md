# Deploying to the droplet (manual steps)

## Publish the static site to an existing web server

For a server that already hosts other sites and has its nginx vhost, certificate and web root set up.
The site is built on your own machine; only static files are copied. **Do not run `deploy/setup.sh`
there.**

1. `cp deploy/publish.env.example deploy/publish.env` and set `DEPLOY_HOST` (an SSH key login that
   can write to the web root).
2. `deploy/publish.sh --dry-run` to see what would change.
3. `deploy/publish.sh` (add `--refresh` for a new weather forecast).

Nothing refreshes by itself this way: the pages show the data as of the last publish.

## Full dedicated server (weekly and daily refresh)

1. Create an Ubuntu 24.04 droplet (about 4 GB RAM), add your SSH key, point a DNS A record at it.
   Use a **dedicated** droplet, separate from other sites.
2. Generate a deploy-only keypair: `ssh-keygen -t ed25519 -f deploy_key -N ""`.
   Public half goes to `setup.sh`; private half becomes the GitHub secret `DEPLOY_SSH_KEY`.
3. Clone the repo to `/srv/railmetry/repo` and run as root:
   `DOMAIN=... EMAIL=... DEPLOY_PUBKEY="$(cat deploy_key.pub)" bash deploy/setup.sh`
4. `setup.sh` installs Quarto and every R package the site needs; `render-site.sh` reinstalls the
   `railmetry` R package from the checkout on each render. Install Shiny Server (.deb from
   posit.co) yourself when you reach the Shiny phase.
5. GitHub repo secrets: `DEPLOY_SSH_KEY`, `DEPLOY_HOST`, `DEPLOY_KNOWN_HOSTS` (`ssh-keyscan -H host`).
6. Put `SOCRATA_APP_TOKEN` (and optional `ALERT_URL`, `RAILMETRY_BACKUP_REMOTE`) in `/etc/railmetry/env` (chmod 600).
7. First load: `sudo -u railmetry RAILMETRY_DSN=postgresql:///railmetry uv run --project python/railmetry railmetry refresh`.
   The first run also downloads about 2,500 STB weekly filings (20-30 minutes); later runs fetch only new ones.
   It also loads the rail network and about 670 weather forecasts (about 10 more minutes). The forecast then
   refreshes daily through `railmetry-weather.timer`.
   This also runs the FARS-FRA linkage study (it prints `SKIPPED  linkage` until FARS and FRA
   crossing data are loaded). Then render: `sudo -u railmetry RAILMETRY_DB=railmetry deploy/render-site.sh`.
8. Add an external uptime monitor (e.g. UptimeRobot) for the site URL.
9. Verify: `systemctl list-timers | grep railmetry`; `deploy/backup.sh` then `deploy/restore-test.sh`;
   `ufw status` shows only 22/80/443.
