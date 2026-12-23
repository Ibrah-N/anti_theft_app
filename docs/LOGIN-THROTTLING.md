# Login throttling (step 1.3b)

Limits password guessing on `POST /api/auth/login`. Failed attempts are stored in the `login_failures` table for the window only (old rows are deleted automatically).

## The three limits (per 15 minutes)

| Limit | Normal accounts | Admin / factory |
|---|---|---|
| same account **from the same IP** | 5 | 3 |
| same IP, any accounts | 30 | 30 |
| same account, any IP | 20 | 10 |

* Over a limit: `429` with `Retry-After` (seconds) and the message "Too many login attempts. Try again in N minutes." The password is not even tested.
* Blocked attempts are not counted, so waiting is always enough.
* A correct password clears that account + IP counter.
* Unknown emails are counted like real ones. Email letter case is ignored.
* The first time a limit is reached an `auth.login_throttled` audit entry is written (once per window per limit, not per attempt).
* Known small leak: admin/factory accounts hit their limit earlier, so an attacker who tries 4 times can tell an email is a privileged account. Accepted: it reveals no password, and those accounts are few and not public.

## Settings (environment variables, defaults shown)

`LOGIN_THROTTLE_WINDOW_MINUTES=15`, `LOGIN_LIMIT_PER_ACCOUNT_AND_IP=5`, `LOGIN_LIMIT_PER_IP=30`, `LOGIN_LIMIT_PER_ACCOUNT=20`, `LOGIN_LIMIT_PER_ACCOUNT_AND_IP_PRIVILEGED=3`, `LOGIN_LIMIT_PER_ACCOUNT_PRIVILEGED=10`.

## Requires the real client IP

The per-IP limits only work if the app sees each user's real address. The service must run uvicorn with `--proxy-headers` behind nginx (staging's does; the unit file lives on the server, not in the repo). If it were missing, every user would look like `127.0.0.1` and share one IP limit.

Check on the server:

```bash
systemctl cat vigilx-staging | grep ExecStart      # staging
systemctl cat vigilx | grep ExecStart              # production
```
The line must contain `--proxy-headers`. (If the server's nginx and app are on the same machine, uvicorn trusts `127.0.0.1` by default, which is what we want.)

## Look at it on the server

```bash
sudo -u postgres psql -d vigilx_staging -c "SELECT email, ip, occurred_at FROM login_failures ORDER BY id DESC LIMIT 10;"
```
To release a blocked person immediately: `DELETE FROM login_failures WHERE email = 'their@email';` (lower-case).
