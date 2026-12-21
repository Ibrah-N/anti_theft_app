# Error tracking with Sentry

Sentry tells us when something breaks for a customer: an alert with the exact error and the
line of code, before anyone writes to us. The code is in `backend/app/core/error_tracking.py`.

| | Staging | Production |
|---|---|---|
| Sentry project | `vigilx-staging` | `vigilx-production` |
| Where the DSN lives | `/etc/vigilx-staging/backend.env` | production `.env` (see `SERVER-SETUP.md`) |
| Backup of the DSN | password manager | password manager |
| Tag on every error | `environment: staging` | `environment: production` |

Free plan: 5,000 errors per month, shared by both projects, 30 days of history, one user.
When the quota is used up Sentry stops accepting events (it does not charge a card).
Restarting or deploying does not use quota. Only errors do.

---

## 1. What is sent, and what is never sent

**Sent:** the error type and message, the stack trace (file, function, line number), the
environment name, the commit that is deployed (as the "release"), the request ID that also
appears in our JSON logs, and the server's hostname.

**Never sent** (customers trust us with their vehicle's location):
- who the customer is (no user, no email, no IP address)
- request headers, cookies, request bodies, query strings (tokens often travel there)
- values of local variables
- lines of our source code
- logs and breadcrumbs (only `logger.error` / `logger.exception` become issues)

Two layers enforce this, and `backend/tests/test_error_tracking.py` inspects the real payload:
1. `data_collection` switches every automatic category off (Sentry SDK 3.x collects most of
   them by default, so each one is set explicitly).
2. `scrub_event` cleans every event right before it leaves the server, including emails,
   tokens and passwords that ended up inside an error message.

**Never loosen this to "see more" while debugging.** If an error is hard to understand, find the
request ID in Sentry (tag `request_id`) and search our own logs for it:

```bash
journalctl -u vigilx-staging -o cat | grep '<request id>'
```

## 2. The DSN is a secret

The DSN is the project's address. It can only send events, not read them, but anyone who has
it can fill the monthly quota with fake errors.

- Never put it in git, chat, email or logs.
- Staging and production use different DSNs.
- **Do not paste event JSON into chat.** It contains the key and project numbers, which are
  enough to rebuild the DSN. Share only the visible fields.
- If one is ever exposed: Sentry, the project, **Settings, Client Keys (DSN), Generate New Key**,
  disable the old key, then put the new DSN on the server (section 3) and restart.

## 3. Putting a DSN on a server

Use **nano**. It is the most reliable way, because you can see what you paste.

```bash
nano /etc/vigilx-staging/backend.env      # production: its own .env file
```

Go to the line `SENTRY_DSN=`, put the cursor after the `=`, paste the DSN. Save with
`Ctrl+O`, `Enter`, leave with `Ctrl+X`, then run `clear`. Then:

```bash
F=/etc/vigilx-staging/backend.env
grep -c '^SENTRY_DSN=' $F                  # must print 1 (exactly one such line)
grep '^SENTRY_DSN=' $F | cut -c1-19        # must print SENTRY_DSN=https://  (nothing more)
ls -l $F                                   # must be -rw-r----- root vigilx-stg
systemctl restart vigilx-staging
sleep 4
journalctl -u vigilx-staging -n 30 --no-pager | grep -i "error tracking"
```

Expected log line: `Error tracking is on (environment=staging)`. The DSN is never logged.

**Pitfall:** do not use a `read -rs` prompt as the first line of a multi-line paste. The
terminal feeds the next pasted line into it, so the DSN is never read and junk is saved
instead. A prompt must always be pasted **on its own**. (The settings check refuses a
`SENTRY_DSN` that is not empty or `https://...`, so a junk value makes the service refuse to
start instead of silently running without tracking.)

## 4. Sending a test error

Proves the whole chain: settings, network, DSN, Sentry project, alert email.

```bash
cd /opt/vigilx-staging/repo/backend
runuser -u vigilx-stg -- env VIGILX_ENV_FILE=/etc/vigilx-staging/backend.env PYTHONDONTWRITEBYTECODE=1 \
  /opt/vigilx-staging/venv/bin/python -m app.core.error_tracking
```

It prints `Test error sent`. In Sentry, open the project's Issues: there should be a new
`RuntimeError: Sentry test error from staging (safe to ignore)` within a minute, tagged with the
right environment, and an alert email. For production, run the same command from the
production `backend/` folder with the production environment file and Python (see
`SERVER-SETUP.md`). It then says "from production".

If the command prints `SENTRY_DSN is not set`, the setting is empty in that environment.

## 5. Reading an issue

- **Title** is the error type and message. **Culprit** is where it happened.
- **Events** is how often, **Users** stays 0 on purpose (we do not send users).
- **Tags**: `environment`, `release` (the commit that was deployed, so you can tell which
  change introduced it), and `request_id` (to find the matching lines in our logs).
- Mark an issue **Resolved** when fixed. If it comes back, Sentry reopens it and alerts again.
- A noisy, harmless issue: **Archive** it (ignore) so it stops using quota and email.

## 6. Settings to keep on in each Sentry project (Settings, Security & Privacy)

- **Prevent Storing of IP Addresses**: on
- **Data Scrubber**: on (default)

They are a second safety net on Sentry's side, in case anything ever sends an IP address.

## 7. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Log says `Error tracking is off` | `SENTRY_DSN` is empty or missing in that environment's file. Section 3. |
| Service refuses to start, log mentions `SENTRY_DSN: must be empty ... or start with https://` | The value is malformed (junk or a stray quote). Fix the line in section 3. |
| Test command prints `Test error sent` but nothing arrives | Wrong or disabled key (for example after a rotation), or the server cannot reach the internet. Re-enter the DSN, restart, send again. |
| Issues from staging show up in the production project | The DSNs are mixed up. Each server must hold its own project's DSN. |
| Sentry says the quota is exhausted | Archive the noisy issue, or wait for the monthly reset. Error alerts pause until then, so check the logs directly: `journalctl -u vigilx -p err`. |

## 8. Turning it on in production (do together with the production code update)

1. Update production's code, the usual way (`SERVER-SETUP.md`).
2. In production's `.env`, add `ENVIRONMENT=production` and `SENTRY_DSN=<production DSN>`
   (section 3, same method, production file).
3. Restart the service, confirm the log line `Error tracking is on (environment=production)`
   and that `/health` shows `"environment":"production"`.
4. Send a test error (section 4) and see it in `vigilx-production`, tagged `production`.

If production does not come back, remove those two lines and restart again. The backup tarball
in `/root` also holds the previous `.env`.
