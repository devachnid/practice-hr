# Practice HR

HR software for a GP practice: people, contracts, working patterns, absence
and leave, compliance (pre-employment checks, stored documents, policies to
sign, starter and leaver checklists, and the morning reminders),
professional registrations (looked up on the GMC, NMC and GPhC registers
and the Welsh performers list, with an email when one is not clear),
training compliance (courses by role, staff-recorded certificates verified
by HR or the manager, group sessions, and the matrix an inspector asks for),
and the sign-in for the practice's apps. Replaces BreatheHR. Leave can be
held in AMG Shift Central instead, which is the practice's plan; the leave
parts of this README then do not apply.

The design specs live in `docs/superpowers/specs/`, one per piece of work in
the order it was built. The first is the foundation and absence system. Two
apps read from here. The rota (`devachnid/rota`) reads people and patterns,
and absences while leave is held here. AMG Shift Central reads people with
their contracts and leave terms, and works leave allowances out from them.

## Develop

    source .venv/bin/activate
    DEBUG=1 python manage.py migrate
    DEBUG=1 python manage.py runserver
    pytest

`DEBUG=1` is what lets `manage.py` start on a box with no `SECRET_KEY` in
the environment. It then uses a key of this checkout's own, generated once
into the git-ignored `.dev_secret_key`. With debug off, the settings refuse
to run without a real key (see Deploy). The suite needs neither — it detects pytest and never
reaches a mail relay. With no `EMAIL_HOST` set, a dev box behaves as
production does without a relay: an admin is shown each invitation or
password link on screen instead of it being sent. With no OIDC signing key
set, the OIDC provider is off and `/o/` answers 404
— nothing else about the app changes.

CI (`.github/workflows/tests.yml`) runs `ruff check .` (pyflakes only — see
`ruff.toml`), `makemigrations --check`, the suite, and `collectstatic` +
`check --deploy` against a throwaway environment; the required ruleset
needs it green. Locally: `pip install ruff==0.16.6 && ruff check .`.

## Admin guide

Every admin setting is documented in [docs/admin/](docs/admin/README.md) —
one page per area, each field explained with what depends on it and what
goes wrong if it is set wrong. The sequence below gets a new practice
running; that guide is the reference for what the settings actually mean.

Plain-language guides: [for HR administrators](docs/guides/hr-administrator.md) and [for line managers](docs/guides/manager.md).

## First-time setup

1. `deploy/manage createsuperuser` on the server (`DEBUG=1 python
   manage.py createsuperuser` on a dev box).
2. Sign in and open **Admin**. Eight [contract types](docs/admin/people.md#contract-type)
   are seeded already (Partner, Salaried GP, GP trainee, Practice nurse,
   HCA, Reception, Administration, Management); add or edit them to match
   the practice. Set each type's **Usual annual leave a year** and service
   steps ([Contract type](docs/admin/people.md#usual-annual-leave-a-year--service-steps))
   before you add staff. Leave them blank for GP trainee. Then create
   [teams](docs/admin/people.md#team).
3. Create everyone's records under **People › Employees › Add**, and each
   employee's first [Employment](docs/admin/people.md#employment) with its
   [Position](docs/admin/people.md#position),
   [Contract](docs/admin/people.md#contract) and
   [Working pattern](docs/admin/people.md#working-pattern). Saving a
   record makes the person's login account from their work email and
   sends the invitation; they choose their own password from its link and
   can then add a passkey. The superuser's from step 1 is the only
   password an admin ever types. **Login accounts › Add** remains for an
   admin with no employee record, and the **Admin status** tick lives
   there. See [Login accounts](docs/admin/sign-in.md#login-accounts).
4. Decide where leave is held. In AMG Shift Central (the practice's plan):
   set `SHIFT_CENTRAL_URL` (below) and skip the rest of this step; still set
   each person's line manager. In Practice HR: set up
   [absence and leave](docs/admin/absence.md): check each contract
   type's annual-leave [policy](docs/admin/absence.md#policies) (the seeded
   ones carry nothing over until you set a
   [carry cap](docs/admin/absence.md#carry-over-max-weeks-carry_over_max_weeks)),
   add a policy for study leave if you use it (TOIL needs none: it is
   [earned by claims](docs/admin/absence.md#accrues)), and set each
   person's line manager, who approves their leave and TOIL claims. If you enter balances by
   hand, run the [year end](docs/admin/year-end.md#running-it-by-hand) first.
5. If the rota (or another relying party) is signing in against this
   system, register it — see [Registering a relying
   party](docs/admin/sign-in.md#registering-a-relying-party); that needs
   `OIDC_RSA_PRIVATE_KEY_FILE` set first (below).

## Deploy (Cloudflare tunnel)

The app runs as its own `practice-hr` user, never as root, in two places:

| Where | Owner | What |
|---|---|---|
| `/srv/practice-hr` | root, read-only to the app | the code, its `.venv` and `staticfiles/` |
| `/var/lib/practice-hr` | `practice-hr`, closed to everyone else | the database and its nightly backups |
| `/etc/practice-hr.env` | root, mode 600 | the settings and secrets |

So a bug that let a request run code reaches the app's own data and
nothing else: not the app's own code, not a Cloudflare credential, not the
rest of the container. Every unit in `deploy/` also runs in a systemd
sandbox; `deploy/gunicorn.service` explains each part.

    useradd --system --home-dir /var/lib/practice-hr --no-create-home --shell /usr/sbin/nologin practice-hr
    install -d -o practice-hr -g practice-hr -m 700 /var/lib/practice-hr
    git clone https://github.com/devachnid/practice-hr /srv/practice-hr
    cd /srv/practice-hr
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    chown -R root:root /srv/practice-hr
    chmod -R u=rwX,go=rX /srv/practice-hr

Create the secrets file — root-only, never in the unit file. The subshell
keeps `umask 077` from leaking into later commands, where it would make
files the app has to read unreadable:

    (
    umask 077
    .venv/bin/python -c 'from django.core.management.utils import get_random_secret_key as k; print("SECRET_KEY=" + k())' > /etc/practice-hr.env
    cat >> /etc/practice-hr.env <<'EOF'
    DEBUG=0
    DB_PATH=/var/lib/practice-hr/db.sqlite3
    MEDIA_ROOT=/var/lib/practice-hr/media
    ALLOWED_HOSTS=hr.example.org
    CSRF_TRUSTED_ORIGINS=https://hr.example.org
    SITE_URL=https://hr.example.org
    EOF
    )

**Environment variables** (`/etc/practice-hr.env`, all read in
`config/settings.py`):

| Variable | Meaning |
|---|---|
| `SECRET_KEY` | Django's signing key. Required with `DEBUG` off. |
| `DEBUG` | `0` in production (the default); `1` only for development. |
| `DB_PATH` | Where the SQLite database lives. Unset, it sits beside `manage.py`, which is what development wants; production points it at `/var/lib/practice-hr/db.sqlite3`, out of the read-only code tree, because SQLite needs to write the directory its database is in. |
| `MEDIA_ROOT` | Where the app writes files: the payroll changes reports, in `payroll/` beneath it, and the documents HR and staff upload (checks' evidence, contracts, policies), in `documents/`, at most 10 MB each. Unset, it is `media/` beside `manage.py`, which is what development wants (git-ignored); production points it at `/var/lib/practice-hr/media`, because the code tree is read-only. Django never serves it; the payroll page streams a report to an HR admin. The nightly backup archives it. |
| `ALLOWED_HOSTS` | Comma-separated hostnames the app answers for. |
| `CSRF_TRUSTED_ORIGINS` | Comma-separated `https://` origins allowed to POST. |
| `SITE_URL` | The address the site is served at, `https://hr.example.org`. The links in emails (a request waiting for a decision) are built from it; unset they are relative and unusable, and `check --deploy` warns (`hr.W002`). |
| `HELP_URL` | Optional. The staff help site, linked as **Help** in the top menu, the phone's **More** sheet and the admin's sidebar. Defaults to `https://help.ashgrovemedicalgroup.app/`; set it empty to hide the links. |
| `SHIFT_CENTRAL_URL` | AMG Shift Central's address, `https://shiftcentral.example.org`, when **leave is held there** and not here. Set, it [switches this app's own leave off](docs/admin/absence.md#leave-held-in-amg-shift-central): the leave pages say where leave is and link there, the nightly leaves the pots alone, the payroll file keeps only Starters, Leavers, Contract changes and Pay changes, and `/api/v1/absences` is empty. Nothing is deleted, and removing the line brings it all back. Unset (the default), leave is here. Anything but an `https://` address draws a `check --deploy` warning (`hr.W003`). |
| `HR_API_TOKENS` | Comma-separated bearer tokens the read API accepts: one for the rota and one for AMG Shift Central. Every token reads everything the API sends, contracts and leave terms included (`openssl rand -hex 32` makes one). Unset, the API refuses everything and `check --deploy` warns (`hr.W001`). See [the read API](docs/admin/api.md). |
| `API_RATE_LIMIT_PER_MINUTE` | The most requests one client address may make to the read API in a minute, counted before the token is checked so a guessing client is slowed too. Default `600`; `0` turns the limit off. The rota's full poll costs 2 plus the number of people in `/people` requests, so keep the limit above that. Shift Central reads `/people` alone. See [the read API](docs/admin/api.md#the-rate-limit). |
| `CHASE_AFTER_WORKING_DAYS` | A leave request undecided after this many working days (weekends, England and Wales bank holidays and closed days excluded) is shown on the admin dashboard and the HR admins are emailed once. Default `3`. |
| `RETENTION_DAYS_PERSONAL`, `RETENTION_DAYS_PAY`, `RETENTION_DAYS_HEALTH`, `RETENTION_DAYS_AUDIT`, `RETENTION_DAYS_CHECKS`, `RETENTION_DAYS_FILES`, `RETENTION_DAYS_SIGNATURES` | Days after an employment ends that the [retention report](docs/admin/people.md#retention-report) starts listing that kind of record. Defaults 2190 for each (six years), except 2555 for the audit log (seven). It only lists; nothing is deleted. |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` | The outgoing mail relay. `EMAIL_HOST` blank means unset: invitations and password links are shown on screen instead of sent. |
| `DEFAULT_FROM_EMAIL` | The From address on every email the app sends. |
| `CSP_REPORT_ONLY` | `1` sends the Content-Security-Policy as report-only, blocking nothing — the way back if it blocks something after a deploy. Unset (the default), it is enforced. |
| `TRUSTED_PROXY_IPS` | Comma-separated addresses whose forwarded-IP header is believed for login rate-limiting. Defaults to loopback, which is right behind a Cloudflare tunnel; never set it to a wildcard. |
| `OIDC_RSA_PRIVATE_KEY_FILE` | The file holding the key that signs OpenID Connect tokens for relying parties like the rota. Unset switches the provider off. See below and [the OIDC provider](docs/admin/sign-in.md#the-openid-connect-provider). |
| `OIDC_RSA_PRIVATE_KEY` | The same key inline, one line with `\n` for each newline — for a dev box only. Ignored when `OIDC_RSA_PRIVATE_KEY_FILE` is set. |

The OIDC signing key lives in a file of its own, not in the environment
file: systemd's environment-file parser turns an unquoted `\n` into a plain
`n`, so a PEM key folded onto one line arrives broken. Generate it into a
directory only root and the app's group can read — the app reads the file
itself, as the `practice-hr` user:

    install -d -o root -g practice-hr -m 750 /etc/practice-hr
    openssl genrsa -out /etc/practice-hr/oidc.pem 2048
    chown root:practice-hr /etc/practice-hr/oidc.pem
    chmod 640 /etc/practice-hr/oidc.pem
    echo OIDC_RSA_PRIVATE_KEY_FILE=/etc/practice-hr/oidc.pem >> /etc/practice-hr.env

The `chmod` is not optional: `openssl genrsa` writes a private key readable
by its owner alone, whatever the umask, so without it the app cannot read
the file and refuses to start ("cannot be read (Permission denied)").

Leave it unset on a box with no relying party yet — the app runs exactly
the same either way, `/o/` just answers 404. A named file the app cannot
read stops it starting, and `deploy/manage check --deploy` fails
(`hr.E001`) on a key that is not a PEM RSA private key.

Then:

    deploy/manage collectstatic --noinput
    deploy/manage migrate
    cp deploy/gunicorn.service /etc/systemd/system/practice-hr.service
    cp deploy/hr-backup.* deploy/hr-clearsessions.* deploy/hr-nightly.* /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now practice-hr hr-backup.timer hr-clearsessions.timer hr-nightly.timer

**Run every `manage.py` command through `deploy/manage`**, as root:
`deploy/manage createsuperuser`, `deploy/manage check --deploy` and so on.
It runs the command as the `practice-hr` user with the settings from
`/etc/practice-hr.env`, exactly as the services do. Plain `python manage.py`
as root is the one way to break this layout: the database is in WAL mode,
so a root process that opens it can leave `db.sqlite3-wal`/`-shm` files
owned by root, which the app then cannot open. Sourcing the settings into a
shell (`. /etc/practice-hr.env`) also fails on a secret key holding `(` or
`$`, which Django's generated keys do.

Once `OIDC_RSA_PRIVATE_KEY_FILE` is set and the service restarted, register each
relying party:

    deploy/manage register_oidc_client --name rota --redirect-uri https://rota.example.org/oidc/callback/
    deploy/manage register_oidc_client --name shift-central --redirect-uri https://shifts.example.org/oidc/callback/

See [Registering a relying party](docs/admin/sign-in.md#registering-a-relying-party)
for `--rotate` and what the command prints.

Then, once, `deploy/manage import_logins --file … --app rota` moves the rota's logins and admins here — see [Migrating logins from the rota](docs/admin/sign-in.md#migrating-logins-from-the-rota).

Point the Cloudflare tunnel ingress at `http://127.0.0.1:8322` — gunicorn
binds to loopback only, on purpose; see `deploy/gunicorn.service`.

Backups land in `/var/lib/practice-hr/backups/`, kept 30 days, readable
only by the `practice-hr` user: a SQLite copy every night
(`hr-backup.timer`), and a `media/` archive alongside it once a `media/`
directory exists in the state directory (`MEDIA_ROOT` above: the payroll
reports; until it exists the backup skips it rather than failing). Expired sessions are
cleared nightly too (`hr-clearsessions.timer`), and `hr-nightly.timer`
runs `manage.py hr_nightly`, which disables the login of anyone whose
employment has ended, closes each leave year that has ended, opens this
year's and next year's leave pots, charges bank holidays, chases waiting leave requests (none of the leave steps run while leave is held in AMG Shift Central) and sends the
morning compliance reminders
— see [Nightly housekeeping](docs/admin/sign-in.md#nightly-housekeeping) and
[Year end](docs/admin/year-end.md). `deploy/manage absence_year_end` runs
the year-end part by hand, and `deploy/manage payroll_report --period
2026-06` builds a month's [payroll report](docs/admin/payroll.md).

### Off-site backup to a Proxmox Backup Server

The nightly copy sits on the same machine as the database, and this app
holds staff records and pay data. `hr-pbs.service` pushes
`/var/lib/practice-hr/backups` (the database copies and the payroll-report
archive) to a Proxmox Backup Server (PBS) with `proxmox-backup-client`,
straight after `hr-backup.service` succeeds. It sends the finished copies,
never the live WAL database, and encrypts them before they leave, so the PBS
holds no plaintext. It is optional: a host without it still backs up
locally.

1. **Install the client** (Debian 13; for 12 use `bookworm` and Proxmox's
   `proxmox-release-bookworm.gpg`, and check the key against the checksum on
   Proxmox's docs page):

       wget https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg -O /usr/share/keyrings/proxmox-archive-keyring.gpg
       printf 'Types: deb\nURIs: http://download.proxmox.com/debian/pbs-client\nSuites: trixie\nComponents: main\nSigned-By: /usr/share/keyrings/proxmox-archive-keyring.gpg\n' > /etc/apt/sources.list.d/pbs-client.sources
       apt update && apt install proxmox-backup-client

2. **Reach the PBS over a private link**, never over the internet: WireGuard
   on the PBS host, so it answers on an address like `10.88.0.1`, with its
   firewall allowing port 8007 only from this host's tunnel address. If the
   host has an outbound firewall, allow the tunnel's UDP port to the PBS's
   public address (and, if the handshake stalls, the replies back in).

3. **On the PBS**: one namespace, user and token for this app, allowed only
   to *back up* into that namespace. `DatastoreBackup` cannot prune or delete,
   so a compromised host cannot erase its own history. Grant the role to the
   user and to the token (a token never has more than its user), then add a
   prune job for the namespace in the web UI (Datastore, Prune & GC).

       proxmox-backup-client namespace create practice-hr --repository root@pam@localhost:<datastore>
       proxmox-backup-manager user create vps-hr@pbs
       proxmox-backup-manager user generate-token vps-hr@pbs backup
       proxmox-backup-manager acl update /datastore/<datastore>/practice-hr DatastoreBackup --auth-id vps-hr@pbs
       proxmox-backup-manager acl update /datastore/<datastore>/practice-hr DatastoreBackup --auth-id 'vps-hr@pbs!backup'

   Keep the token secret it prints, and the certificate fingerprint from the
   dashboard (Show Fingerprint). **Set the prune retention to match the
   practice's retention policy** (see the
   [retention report](docs/admin/people.md#retention-report)): a backup keeps
   a person's records for as long as it is kept, including after the app has
   stopped listing them, so do not keep snapshots indefinitely.

4. **On this host**: the key and the secrets, root-only.

       install -d -m 700 /etc/pbs-backup
       proxmox-backup-client key create /etc/pbs-backup/practice-hr.key --kdf none
       proxmox-backup-client key paperkey /etc/pbs-backup/practice-hr.key
       ( umask 077
       printf 'PBS_REPOSITORY=vps-hr@pbs!backup@10.88.0.1:8007:<datastore>\nPBS_FINGERPRINT=<fingerprint>\n' > /etc/pbs-backup/practice-hr.env
       printf '%s' '<token secret>' > /etc/pbs-backup/practice-hr.token )

   The token is a file, not a variable, so it is never in a process
   environment where the web service could read it. **Copy the key (or its paper print) somewhere off this host now.** Without
   it every pushed backup is unreadable. Then install the units; the drop-in
   makes the push follow each successful backup:

       cp deploy/hr-pbs.service /etc/systemd/system/
       install -D deploy/hr-backup-pbs.conf /etc/systemd/system/hr-backup.service.d/pbs.conf
       systemctl daemon-reload

5. **Test it, including a restore.** Run a backup and check the push worked,
   then restore it on another machine with only the key.

       systemctl start hr-backup.service && journalctl -u hr-pbs -n 20 --no-pager

   A failed push shows in `journalctl -u hr-pbs` and `systemctl status
   hr-pbs`; nothing else tells you, so look after the first night.

   The push finds the PBS through its unit's environment file and token
   file, so a client you start by hand knows neither. On the other machine,
   install the client (step 1), put the key you copied off the host in a
   private directory as `practice-hr.key`, and say where the PBS is:

       mkdir -p ~/pbs-restore-test && cd ~/pbs-restore-test
       chmod 600 practice-hr.key
       export PBS_REPOSITORY='<your PBS user>@<pbs address>:8007:<datastore>'
       export PBS_FINGERPRINT='<fingerprint>'

   Use an address of the PBS that this machine can reach: the WireGuard
   address in step 4 exists only on the tunnel between the host and the PBS.
   Log in as yourself (an admin, or a user with `DatastoreReader` on
   `/datastore/<datastore>/practice-hr`), not as the host's token, whose
   secret is lost with the host. That is the login a real restore would have.
   With `PBS_PASSWORD` unset the client asks for the password. The
   fingerprint is the one from step 3. Then list the snapshots (which needs
   no key), restore one (which does) and open the copy:

       proxmox-backup-client snapshot list --ns practice-hr
       proxmox-backup-client restore host/practice-hr/<timestamp> data.pxar ./restore-test --ns practice-hr --keyfile practice-hr.key --ignore-ownership true
       sqlite3 restore-test/db-<date>.sqlite3 'select count(*) from django_session'

   The files were saved owned by the host's `practice-hr` user. A restore
   run as anyone but root cannot give them to that user, and stops with
   `failed to set ownership`; `--ignore-ownership true` skips that step.
   The copy holds staff and pay data and the key opens every backup, so
   delete both when you have looked: `rm -rf ~/pbs-restore-test`.

`systemd-analyze security practice-hr` scores the sandbox.

**Logs** go to the journal: `journalctl -u practice-hr`. There is one line
per request (`hr.access`: the client's address from Cloudflare,
`user=<id>` or `anon`, method, path, status, time), with no query strings,
and with a password link's token replaced by `<redacted>`. Also logged:
server errors with tracebacks, CSRF failures and disallowed hosts
(`django.security`), and lockouts (`axes`).

**A Content-Security-Policy** is on every page the app renders (not the
admin, whose theme needs `eval`; `config/middleware.py`). No script runs on
those pages except the app's own files: no inline script, no event-handler
attributes and no `eval`. So a future escaping bug shows as text, not as
script running in a colleague's session. Styles may be inline.

The header also carries a fresh nonce on each response. The app itself uses
none: it's there for **Cloudflare**, which injects its own bot-detection
script and stamps it with the nonce it finds in the header. `form-action`
is `'self'` plus each registered relying party's origin: browsers hold the
redirect that follows a form post to it, and signing in to the rota ends
with one.

After a deploy, open the site with the browser's console showing. A
"Refused to…" line means the policy blocked something. To turn blocking off
without a code change, set `CSP_REPORT_ONLY=1` in `/etc/practice-hr.env`
and restart; the browser then only reports what it would have blocked.

**HTTPS.** With `DEBUG` off the app sends any plain-http request to https
itself (`SECURE_SSL_REDIRECT`), trusting cloudflared's `X-Forwarded-Proto`
— one more reason gunicorn binds to loopback only.

### Redeploying

One command does it all, as root:

    /srv/practice-hr/deploy/update

It runs these steps in order and **stops at the first that fails**, so a bad
setting never reaches the running app:

    cd /srv/practice-hr
    git status --short --untracked-files=no   # must print nothing
    git pull --ff-only
    .venv/bin/pip install -r requirements.txt
    # a copy of the database, as the practice-hr user (see below)
    deploy/manage migrate
    deploy/manage collectstatic --noinput
    deploy/manage check --deploy
    systemctl restart practice-hr

Before it migrates it takes a copy of the database, the way the nightly backup
does: `/var/lib/practice-hr/backups/db-before-update-<date>-<time>.sqlite3`,
kept 30 days with the rest. It has its own name, so it does not replace last
night's copy and a second update the same day does not replace it. If the copy
cannot be made the update stops there, with the database untouched. It is the
database only (an update does not change the media), and it goes off-site
with the next nightly push.

To go back to a copy (an update or a mistaken change went wrong):

    systemctl stop practice-hr hr-nightly.timer
    ls -l /var/lib/practice-hr/backups
    cp -p /var/lib/practice-hr/db.sqlite3 /root/db-before-restore.sqlite3
    install -o practice-hr -g practice-hr -m 600 /var/lib/practice-hr/backups/db-<name>.sqlite3 /var/lib/practice-hr/db.sqlite3
    rm -f /var/lib/practice-hr/db.sqlite3-wal /var/lib/practice-hr/db.sqlite3-shm
    deploy/manage migrate
    systemctl start practice-hr hr-nightly.timer

Anything entered since the copy was taken is lost, and Shift Central and the
rota pick the older details up at their next sync.

Between the check and the restart it puts the systemd units right: every
`deploy/*.service` and `*.timer` that is installed and differs from the copy in
`/etc/systemd/system/` is copied over (`gunicorn.service` is installed as
`practice-hr.service`), as is the PBS drop-in if you installed it; then
`systemctl daemon-reload`, and a changed timer is restarted. A unit that is not
installed is never installed by the script: if the pull added one, it says so.

- **It refused to start, listing files:** those tracked files were edited on
  the box. Put each back with `git checkout -- <file>` (or commit the change in
  the repository) and run it again. Untracked files are not looked at.
- **It stopped part-way:** fix what it names and run it again. A run with
  nothing new to pull still does every step after the pull.
