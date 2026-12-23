# Factory API and privileged accounts (step 1.3)

Who may do what, and how to try it on staging. Device identity background: `docs/PKI.md`.

## Accounts

| Role | Can do | Cannot do |
|---|---|---|
| `user` | the app (vehicles, alerts, video) | anything under `/api/factory` or `/api/admin` |
| `factory` | register devices, record their certificates, release or retire boards | read the audit log, touch customers' devices |
| `admin` | read the audit log (`GET /api/admin/audit-events`) | create or change devices |

* A role can **never** be set over HTTP. Registration ignores any `role` field.
* Roles are changed only on the server with `python -m app.manage_users`. Every change is written to the audit log.
* The role is read from the database on **every** request, so demoting or deactivating an account stops it at once, even with a token that has not expired.
* Admin and factory logins get a **15-minute token and no refresh token** (`PRIVILEGED_TOKEN_MINUTES`). They log in again when it ends. Every such login, and every failed attempt on such an account, is audited.

## Manage accounts (on the server, as the service user)

Run from the backend folder with the environment's venv and env file. The password is typed twice, hidden, at least 14 characters.

```bash
python -m app.manage_users create --email factory@example.com --role factory   # or --role admin
python -m app.manage_users list-privileged
python -m app.manage_users set-role --email someone@example.com --role admin   # or user / factory
python -m app.manage_users deactivate --email factory@example.com
```

On staging: `cd /opt/vigilx-staging/repo/backend && sudo -u vigilx-stg env VIGILX_ENV_FILE=/etc/vigilx-staging/backend.env /opt/vigilx-staging/venv/bin/python -m app.manage_users list-privileged` (adjust the venv path to match your staging setup, see docs/STAGING.md).

## Factory endpoints

All need `Authorization: Bearer <token>` of a `factory` account.

| Call | Does | Repeat is safe? |
|---|---|---|
| `POST /api/factory/devices` `{serial, hardware_revision}` | register a board (status `manufactured`) | yes (200); different revision for the same serial gives 409 |
| `GET /api/factory/devices/{serial}` | show a board and its certificates | n/a |
| `POST /api/factory/devices/{serial}/certificates` | record a certificate's fingerprint (`purpose` = `birth` or `operating`) | yes if identical |
| `POST /api/factory/devices/{serial}/status` `{status: "unclaimed"}` | release a finished board; needs live birth **and** operating certificates | yes |
| same, `{status: "retired", reason}` | scrap a board; its certificates are marked revoked | yes |

Serial formats: production `AGS-123456`, staging `STG-123456`, development accepts either.

Certificate checks: fingerprint is 64 lowercase hex characters; dates carry a time zone; not already expired; not starting more than a day ahead; birth at most about 5 years, operating at most about 13 months; one live certificate per purpose per device.

## Try it on staging with a fake board

```bash
BASE=https://vigilx-staging.duckdns.org
read -rsp "Factory password: " PW; echo
TOKEN=$(curl -s $BASE/api/auth/login -H 'Content-Type: application/json' \
  -d "{\"email\":\"factory@example.com\",\"password\":\"$PW\"}" | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
unset PW
H="Authorization: Bearer $TOKEN"; J='Content-Type: application/json'

curl -s -X POST $BASE/api/factory/devices -H "$H" -H "$J" -d '{"serial":"STG-900001","hardware_revision":"A"}'
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
END_B=$(date -u -d '+4 years' +%Y-%m-%dT%H:%M:%SZ); END_O=$(date -u -d '+300 days' +%Y-%m-%dT%H:%M:%SZ)
curl -s -X POST $BASE/api/factory/devices/STG-900001/certificates -H "$H" -H "$J" \
  -d "{\"purpose\":\"birth\",\"cert_serial\":\"01\",\"fingerprint_sha256\":\"$(printf 'b1%.0s' {1..32})\",\"not_before\":\"$NOW\",\"not_after\":\"$END_B\"}"
curl -s -X POST $BASE/api/factory/devices/STG-900001/certificates -H "$H" -H "$J" \
  -d "{\"purpose\":\"operating\",\"cert_serial\":\"02\",\"fingerprint_sha256\":\"$(printf 'a1%.0s' {1..32})\",\"not_before\":\"$NOW\",\"not_after\":\"$END_O\"}"
curl -s -X POST $BASE/api/factory/devices/STG-900001/status -H "$H" -H "$J" -d '{"status":"unclaimed"}'
curl -s -X POST $BASE/api/factory/devices/STG-900001/status -H "$H" -H "$J" -d '{"status":"retired","reason":"staging test board"}'
```

(The `read -rsp` line must be pasted on its own.) Expect `manufactured`, two certificates, `unclaimed`, then `retired` with both certificates revoked. A normal user's token on any of these gives 403.

## Production hardening (do when production is built)

* nginx: allow `/api/factory/` only from the factory's fixed IP:

```nginx
location /api/factory/ {
    allow 203.0.113.10;   # the factory's IP (example)
    deny all;
    proxy_pass http://127.0.0.1:8000;
}
```

* Admin and factory accounts use strong unique passwords from the password manager; login throttling arrives in 1.3b.
