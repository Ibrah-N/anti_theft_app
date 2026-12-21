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
5. Production: update it your usual way (SERVER-SETUP.md), with the SAME commit staging ran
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

## 4. Updating production

Only after staging passed. Update production the way you do now (`SERVER-SETUP.md`), and make
sure it gets the **same commit** that staging ran. Staging's commit:

```bash
runuser -u vigilx-stg -- git -C /opt/vigilx-staging/repo log --oneline -1
```

When this release is the one that adds `ENVIRONMENT`, also do the "Add ENVIRONMENT=production"
task in section 5, in the same maintenance window.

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

### Add `ENVIRONMENT=production` to production

Why the order matters: production still runs the older code. Old code may treat an unknown setting
as an error, so adding the line before the code update could stop production from starting at its
next restart. Do it together with the code update:

1. Update production's code, the usual way.
2. Add the line:

```bash
F=/root/anti_theft_app/backend/.env
grep -c '^ENVIRONMENT=' $F        # 0 means it is not there yet
tail -c1 $F | xxd                 # if the last byte is not 0a, run:  echo >> $F
echo 'ENVIRONMENT=production' >> $F
systemctl restart vigilx
```

3. Check: `curl -s https://vigilx.duckdns.org/health` now includes `"environment":"production"`.

If production does not come back, delete that last line from the file and restart again. The
backup tarball in `/root` also holds the old `.env`.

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
