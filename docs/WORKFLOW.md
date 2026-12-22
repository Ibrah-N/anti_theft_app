# Everyday workflow: change, test on staging, then production

This is the routine to follow every time you change the backend. Staging is the practice copy of
vigilX (see `docs/STAGING.md` for how it was built). Production is only updated after staging passed.

## The quick card

```
1. Mac:     git checkout main && git pull
            git checkout -b feature/<name>
            (edit)  ./scripts/check.sh
            git add -A && git commit -m "..." && git push -u origin feature/<name>
2. GitHub:  open a PR, wait for the 2 green checks, Squash and merge
3. Server:  ssh -i agies_aws.pem ubuntu@vigilx.duckdns.org   then   sudo -i
            /opt/vigilx-staging/repo/deploy/deploy.sh main
4. Look for: ALL CHECKS PASSED  (if STOPPED: read the table in section 3)
5. Production: follow section 4 below (same server, same terminal), with the SAME commit staging ran
```

Everything below explains each step.

---

## 1. On your Mac: make and check the change

**Example:** you want `/health` to also show a version number.

```bash
git checkout main && git pull                  # start from the latest main
git checkout -b feature/health-version         # a new branch for this one change
```

Edit the code, then:

```bash
./scripts/check.sh                             # must end green (ruff, ruff format, mypy, tests)
git add -A
git commit -m "Add version to /health"
git push -u origin feature/health-version
```

If `check.sh` complains about "no newline at end of file" (W292), run
`ruff check --fix . && ruff format .` inside `backend/` and try again.

## 2. On GitHub: the pull request

1. Click **Compare & pull request**. Write a short title and a description in plain words
   (what changed, why, how it was tested).
2. Wait for the two required checks to turn green:
   `Lint, types, migrations, tests` and `Secret scan (gitleaks)`.
3. Click the small arrow on the green button, choose **Squash and merge**, then **Confirm**.
   Click **Delete branch** when GitHub offers it.
4. Back on the Mac: `git checkout main && git pull`.

(You can also test a branch on staging *before* merging. See section 3.)

## 3. On the server: deploy to staging

Connect and become root:

```bash
ssh -i agies_aws.pem ubuntu@vigilx.duckdns.org
sudo -i
```

Deploy a branch name, a tag or a commit. The script accepts all three:

```bash
/opt/vigilx-staging/repo/deploy/deploy.sh feature/health-version   # test BEFORE merging
/opt/vigilx-staging/repo/deploy/deploy.sh main                     # after merging
```

What the script does, in order: checks it is pointed at staging, fetches the code, installs the
locked packages, runs the startup checks, migrates the staging database, restarts the staging
service, waits for `/health`, and runs the smoke test. It takes about 2 to 4 minutes.

Then look at the result yourself, from your Mac:

```bash
curl -s https://vigilx-staging.duckdns.org/health
```

You should see your change. If you want, point the Flutter app at the staging address and try it.

### Reading the result

| What you see | What it means | What to do |
|---|---|---|
| `ALL CHECKS PASSED` then `DONE: staging is running ...` | Staging works with your change | Go on to production when ready |
| `STOPPED: '...' is not a tag, branch or commit` | You mistyped the name. Nothing changed. | Fix the name and rerun |
| `STOPPED: dependency install failed` | A package could not be installed | It already rolled back. Send the lines above it. |
| `STOPPED: startup checks failed` | A setting, the database or a folder is wrong | Read the `NOT READY:` list above it. It already rolled back. |
| `STOPPED: migration failed` | A database change broke | The *code* rolled back, not the database. Send the output. |
| `STOPPED: service did not become healthy` | The app does not start | It rolled back. Look at `journalctl -u vigilx-staging -n 50 --no-pager` |
| `STOPPED: smoke test failed` | The app runs but a customer journey step is broken | Staging stays on the new version so you can look. Find the `FAIL` line above. To go back: `deploy.sh <old commit shown in the message>` |
| `STOPPED: ... does not say ENVIRONMENT=staging` | The safety check refused | You are pointed at the wrong file. Stop and ask. |

In every case production was never touched.

### When the merged change includes a new `deploy.sh`

The script replaces its own file in the middle of a run, which can confuse bash. Update the
folder first, then deploy. These three lines are safe to use every time:

```bash
runuser -u vigilx-stg -- git -C /opt/vigilx-staging/repo fetch --tags --prune origin
runuser -u vigilx-stg -- git -C /opt/vigilx-staging/repo checkout --detach origin/main
/opt/vigilx-staging/repo/deploy/deploy.sh main
```

(Do not use `git pull` in that folder. It sits on an exact commit, not on a branch, on purpose.)

## 4. Releasing to production

**When:** staging printed `ALL CHECKS PASSED` for this change, you had a look at it, and it is a quiet
hour. The restart takes about 10 seconds. You do not have to release every merge: batching a few
is fine, as long as staging ran the same commit.

**The rule that keeps it safe:** production gets *exactly* the commit staging ran, never "whatever
main is now". Database changes are always *additive* (new tables or columns, nothing renamed or
deleted), so the old code keeps working after the migration. That is why we can migrate first and
restart after, and why going back never needs a database rollback.

Do all of this as root on the server (`sudo -i`), **in one terminal window** (the `$OLD` and `$NEW`
shortcuts live only in that window). Paste one block at a time and read the check before the next.

### Step 1. Look first (changes nothing)

```bash
cd /root/anti_theft_app
git fetch -q origin
NEW=$(runuser -u vigilx-stg -- git -C /opt/vigilx-staging/repo rev-parse HEAD)
OLD=$(git rev-parse HEAD)
echo "staging ran:   $NEW"
echo "production on: $OLD"
git log --oneline $OLD..$NEW | cat
systemctl is-active vigilx
curl -s https://vigilx.duckdns.org/health; echo
```

- `NEW` asks the staging copy which commit it runs. `OLD` is what production runs now.
- `git log OLD..NEW` lists exactly what this release brings. Read it: it should be the changes you expect.
- **Check:** `NEW` and `OLD` differ, the list shows your changes, `active`, and health shows `"status":"online"` and `"mqtt_connected":true`.
  If `NEW` equals `OLD` there is nothing to release.

### Step 2. Safety net (before touching anything)

```bash
( umask 077
  echo "$OLD" > /root/prod-update-old-commit.txt
  sudo -u postgres pg_dump -Fc smartguard > /root/smartguard-before-$(date +%F-%H%M).dump )
cat /root/prod-update-old-commit.txt
ls -lh /root/smartguard-before-*.dump | tail -1
```

- Saves the old commit (the way back) and a copy of the database. The parentheses keep the private
  `umask 077` from staying active in your window.
- **Check:** the old commit is printed and the newest dump has a size above zero.
- If this release changes `backend/.env` settings, also run `cp -a /root/anti_theft_app/backend/.env /root/backend.env.before-release`.

### Step 3. Bring in the code, then run the checks (the old version is still serving customers)

```bash
cd /root/anti_theft_app
git merge --ff-only $NEW
git log --oneline -1
cd backend
git diff --stat $OLD $NEW -- requirements.txt | tail -1
```

- `--ff-only` moves production to exactly `NEW` and refuses anything unusual. The running app is
  unaffected: it keeps running the old code from memory until the restart.
- The last line tells you whether the packages changed. **Empty means no change; skip the next block.**

Only if packages changed:

```bash
systemd-run --scope -p MemoryMax=700M -p MemorySwapMax=0 \
  /root/vigilx-venv-next/bin/pip install --require-hashes -r requirements.txt
```

The memory limit stops a big install from starving the live app on this 2 GiB server.
`--require-hashes` refuses any package that does not match the lock file.

Then the preflight, which tests the real settings, database and files **without starting the app**:

```bash
/root/vigilx-venv-next/bin/python -m app.core.startup_checks
echo "preflight exit code: $?"
```

- **Check:** `All startup checks passed` and `0`. **If not, stop** and use "Going back" below (just the
  code part). The old version is still serving customers.

### Step 4. Database changes

```bash
/root/vigilx-venv-next/bin/alembic upgrade head 2>&1 | tail -3
/root/vigilx-venv-next/bin/alembic current 2>&1 | tail -1
```

- Applies the new migrations (for example, 1.1 adds three tables). Safe before the restart because
  they only add things.
- **Check:** `current` shows `(head)`. If nothing needed migrating, nothing is printed above it, which is fine.

### Step 5. Restart and verify

```bash
systemctl restart vigilx && sleep 5
systemctl is-active vigilx
journalctl -u vigilx -n 30 --no-pager
curl -s https://vigilx.duckdns.org/health; echo
```

- **Check:** `active`; the log shows `Error tracking is on (environment=production)`, MQTT connected
  and no `Traceback` or `ERROR`; health shows `"mqtt_connected":true` and `"environment":"production"`.

### Step 6. Prove it from outside

From your Mac, inside `backend/` with your venv:

```bash
python scripts/smoke_test.py https://vigilx.duckdns.org --expect-env production
```

It is read-only on production (it creates no accounts). Then, on your phone: open the app, check you
are still logged in, open a vehicle, and try one live action. For ten minutes watch for trouble:
`journalctl -u vigilx -f` (stop with Ctrl+C) and the `vigilx-production` project in Sentry.

### Going back (only if something is wrong; do not run it otherwise)

```bash
cd /root/anti_theft_app
git reset --hard $(cat /root/prod-update-old-commit.txt)
systemctl restart vigilx
sleep 5; systemctl is-active vigilx; curl -s https://vigilx.duckdns.org/health; echo
```

- Puts the old code back. The new tables stay; the old code ignores them, which is why no database
  rollback is needed.
- If this release changed packages, also run the `pip install --require-hashes -r requirements.txt`
  line from step 3 **after** the `git reset`, so the packages match the old code again.
- Restoring the database from the dump is the last resort for data damage, not for a bad
  release: follow the restore steps in `docs/server-setup.md`.

### After a successful release

Tell yourself what is now live: write the date and commit in your notes. The files in `/root`
(`prod-update-old-commit.txt`, the dump) can be deleted after a week of normal running.

---

## 5. Small tasks, explained

### Reboot the server (in a quiet hour)

Why: Ubuntu says "System restart required" after kernel updates, and a reboot proves that every
service starts by itself. Production is down for about 1 minute. Keep the AWS snapshot until the
reboot has worked.

Before:

```bash
systemctl is-active nginx vigilx coturn mosquitto postgresql mosquitto-staging vigilx-staging
uptime -p
```

Seven `active` lines mean you are ready. Then:

```bash
reboot
```

Your SSH session closes. Wait 2 minutes, reconnect, and check:

```bash
sudo -i
uptime -p                     # should say "up 2 minutes" or similar
systemctl is-active nginx vigilx coturn mosquitto postgresql mosquitto-staging vigilx-staging
curl -s https://vigilx.duckdns.org/health; echo
curl -s https://vigilx-staging.duckdns.org/health; echo
```

All seven should be `active` and both health checks should answer. If one service is not active,
run `systemctl status <name>` and `journalctl -u <name> -n 30 --no-pager`, and send me the output.

### Delete the AWS snapshot

When: after the reboot worked and staging has run fine for a few days.
How: AWS Console, region **Sydney (ap-southeast-2)**, **EC2, Snapshots**, tick
`before staging setup`, **Actions, Delete snapshot**, confirm. The backup files in `/root`
are tiny, so keep them.

### Clean the smoke accounts in staging

Every deploy registers a test user and vehicle in the staging database. They are harmless but
they pile up. Count them:

```bash
sudo -u postgres psql -d vigilx_staging -Atc "select count(*) from users where email like 'smoke-%@example.com'"
```

To delete them, use the `BEGIN ... COMMIT` block in `docs/STAGING.md`, section "Everyday use".
It deletes in the right order and only touches emails that start with `smoke-` and end with
`@example.com`.

### `ENVIRONMENT=production` and `SENTRY_DSN` in production (done 2026-12-22)

Both lines are in `/root/anti_theft_app/backend/.env`. To check them without printing the secret:

```bash
grep -E '^(ENVIRONMENT|DEBUG)=' /root/anti_theft_app/backend/.env
grep -c '^SENTRY_DSN=' /root/anti_theft_app/backend/.env       # must print 1
curl -s https://vigilx.duckdns.org/health                      # must include "environment":"production"
```

Enter the DSN with `nano`, never with a one-line command (see `docs/SENTRY.md`). Test error:
`cd /root/anti_theft_app/backend && /root/vigilx-venv-next/bin/python -m app.core.error_tracking`

---

## 6. Rules to remember

- Staging has its own database, MQTT broker, secrets and Linux user. Never copy production's
  secrets into staging.
- Secrets never go into git, chat, email or logs. When showing a config, hide the secrets
  (`sed -E 's/(PASSWORD|SECRET)=.*/\1=<hidden>/'`).
- `deploy.sh` only works on staging. It refuses anything else on purpose.
- Rollback restores the *code*, not the *database*. Write migrations that **add** things (new
  columns, new tables). Avoid renaming or deleting in the same release as the code that stops
  using them.
- If a command surprises you, stop and send me the output before running the next one.
