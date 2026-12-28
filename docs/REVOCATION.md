# Cutting off a stolen or retired board (step 1.6a)

How vigilX stops a board from using the broker within seconds, **without any secret key on the
server**. This is the first of two layers (the second, a signed revocation list, is step 1.6b).

**Status:** built in step 1.6a; the signed list that refuses new connections is `docs/REVOCATION-CRL.md` (1.6b). Staging first; production at its release (section 9).

---

## 1. In plain words

A certificate is an ID card that stays valid until its printed expiry date, even if the box it
belongs to is stolen tomorrow. Tearing up the card is not enough, because the board is already
holding it. So the broker does not only look at the card. It also checks a **guest list**:

> A board may use the broker only if the registry says it is *allowed*.

The registry (our database) is the single source of truth. A small program copies "who is allowed"
into a file the broker reads, every 15 seconds. Take a board off the registry's list and it is off
the broker's list within about half a minute. It can still hold its connection, but it can neither
send nor receive anything.

```mermaid
flowchart LR
    A["Administrator<br/>marks a board stolen,<br/>or revokes its certificate"] --> DB[("Registry<br/>(database)")]
    DB -- "read-only, every 15 s" --> SYNC["vigilx-acl-sync<br/>the small program"]
    SYNC -- "writes one file,<br/>then a reload signal" --> FILE["acl-devices<br/>the guest list"]
    FILE --> BRK["Broker"]
    BOARD["Board with a valid certificate"] -- "connects" --> BRK
    BRK -- "listed: its own topics only<br/>not listed: nothing" --> BOARD
```

**Why a guest list and not a blacklist?** A blacklist only knows about the bad ones we remembered
to write down. A guest list closes a bigger hole: a certificate that was signed but never recorded
in the registry (a mistake, or someone who got hold of a CA key) opens nothing, because the board
is not on the list.

---

## 2. Who is on the list

A board is listed when **all** of these are true, read straight from the registry:

| Condition | Why |
|---|---|
| status is `unclaimed` or `active` | `manufactured` boards are still on the factory bench; `stolen` and `retired` are blocked |
| it has an **operating** certificate | the birth certificate never opens the broker |
| that certificate is **not revoked** | revoking cuts the board off |
| that certificate has **not expired** | the broker also checks expiry itself |

Each listed board gets exactly one rule: read and write `sg/<its serial>/#`. There is no wildcard
rule. Everyone else, including the backend's own door and the old prototype door, is unaffected:
those two doors do not use this file.

---

## 3. What each action does

| Action (administrator) | Effect on the board | Reversible? |
|---|---|---|
| Mark **stolen** | Leaves the guest list. Certificates stay valid | **Yes**: set it back to `active` |
| Mark **active** again (recovered) | Back on the list | n/a |
| **Retire** | Leaves the list **and** every live certificate is revoked | **No** |
| **Revoke** the operating certificate | Leaves the list (no live operating certificate). Its birth certificate stays | No for that certificate |
| **Revoke** the birth certificate | No effect on the broker. The enrollment endpoint (step 1.8) will refuse it | No |

Every action needs a written reason and writes an audit entry (`device.status_changed`,
`device.certificate_revoked`). Repeating a call changes nothing and adds no second audit entry.

Allowed moves: `active` to `stolen`; `stolen` to `active`; anything not yet retired to `retired`.
A retired board can never change again.

---

## 4. Using it (administrator account only)

Log in as an **admin** (the factory account is refused). Replace the address for production later.

```bash
BASE=https://vigilx-staging.duckdns.org
read -rsp "Admin password: " PW; echo          # bash (on a Mac with zsh: read -rs "PW?Admin password: ")
TOKEN=$(curl -s $BASE/api/auth/login -H 'Content-Type: application/json' \
  -d "{\"email\":\"YOUR-ADMIN-EMAIL\",\"password\":\"$PW\"}" | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
unset PW
H="Authorization: Bearer $TOKEN"; J='Content-Type: application/json'

curl -s $BASE/api/admin/devices/STG-900003 -H "$H"                                        # look
curl -s -X POST $BASE/api/admin/devices/STG-900003/status -H "$H" -H "$J" \
  -d '{"status":"stolen","reason":"owner reported theft"}'                                  # block
curl -s -X POST $BASE/api/admin/devices/STG-900003/status -H "$H" -H "$J" \
  -d '{"status":"active","reason":"recovered by police"}'                                   # restore
curl -s -X POST $BASE/api/admin/devices/STG-900003/certificates/operating/revoke -H "$H" -H "$J" \
  -d '{"reason":"key suspected"}'                                                           # revoke one certificate
curl -s -X POST $BASE/api/admin/devices/STG-900003/status -H "$H" -H "$J" \
  -d '{"status":"retired","reason":"scrapped"}'                                             # retire for good
unset TOKEN
```

Admin tokens last 15 minutes, there is no refresh token, and wrong passwords are throttled (see
`docs/LOGIN-THROTTLING.md`).

---

## 5. The safety rules (each one has a test)

| Rule | Why |
|---|---|
| Only exact serials (`STG-dddddd` / `AGS-dddddd`) are ever written | A bad database row cannot add a line to the file |
| The file is replaced atomically (temp file, then rename) | The broker sees the old or the new file, never half of one |
| If the database cannot be read, the old file stays | An outage must not lock out the whole fleet |
| If the new list is less than half of the old one (and the old one had 10 or more boards), it **refuses** | A wrong database or a bad deploy must not lock out everyone. A real recall uses `--allow-shrink` |
| If the broker could not be told about a new file, the next run tells it again | A failed reload must not leave an old list running silently |
| The program holds **no CA key** and has a **read-only** database login for two tables | A hacked helper cannot make certificates or change data |
| It runs from a root-owned copy in `/usr/local/sbin`, in Python isolated mode (`-I`) | The repository folder can be written by another user; root must not run code from it |
| The database address is in a root-only file and is never printed | It contains a password |
| Only one run at a time (a lock) | Two runs cannot trample each other |

**Honest limit:** whoever can change the registry can change the list. That is why database access
is tight, every change is audited, and admin logins are throttled, short-lived and role-checked.

---

## 6. Files

In the repository:

| File | What |
|---|---|
| `tools/revocation/acl_sync.py` | the program (one file, no dependencies on the app) |
| `deploy/staging/vigilx-acl-sync.service`, `.timer` | runs it every 15 seconds (staging) |
| `deploy/production/vigilx-acl-sync.service`, `.timer` | the same as a **template** (not applied) |
| `backend/app/routes/admin.py`, `services/device_registry.py` | the administrator endpoints and their rules |
| `backend/tests/test_acl_sync.py`, `test_admin_devices.py`, `test_mqtt_mtls.py` | the tests, including a real Mosquitto |

On the staging server:

| File | Secret? | What |
|---|---|---|
| `/usr/local/sbin/vigilx-acl-sync` | no | root-owned copy of the program |
| `/etc/vigilx-staging/acl-sync.env` | **yes** (database password) | `ACL_SYNC_DATABASE_URL=...` for the read-only login, root only, mode 600 |
| `/etc/mosquitto-staging/acl-devices` | no | the generated guest list (owner `mosquitto`, mode 640) |
| `/var/lib/vigilx-acl-sync/staging.json` | no | when the last good run happened and how many boards are listed |

There is **no `acl-devices` in the repository on purpose**: a hand-written file with a wildcard
would silently admit any board with a valid certificate (a test makes sure nobody adds one back).

---

## 7. Setting it up on staging

The commands are given one block at a time with a check after each. In short:

1. **Merge and deploy** (`deploy/deploy.sh main`) so the server has the new admin endpoints and the program in the repo.
2. **Create the read-only database login** `vigilx_acl_sync` (password typed hidden; it can read only `devices` and `device_certificates`).
3. **Create** `/etc/vigilx-staging/acl-sync.env` (root only) with its address, and **install** the program: `install -o root -g root -m 755 .../acl_sync.py /usr/local/sbin/vigilx-acl-sync`.
4. **Dry run**: shows which boards would be listed. Nothing is written.
5. **First real run**, then check the file. Release the test board to `unclaimed` first, otherwise it is (correctly) not listed.
6. **Install the units** and enable the timer.
7. **Test**: the board works; block it; it is cut off within seconds; restore it; it works again.

Every time the program changes in the repo, copy it again (step 3). `deploy.sh` does not do this
for you, on purpose: it must stay a conscious step for a program that runs as root.

---

## 8. Watching it

```bash
cat /var/lib/vigilx-acl-sync/staging.json                      # last good run and board count
journalctl -u vigilx-acl-sync -n 20 --no-pager                  # only changes and errors are logged
systemctl list-timers vigilx-acl-sync.timer --no-pager          # next and last run
find /var/lib/vigilx-acl-sync/staging.json -mmin -2 | grep -q . && echo FRESH || echo STALE
```

The state file is rewritten on every successful run, even when nothing changed, so a file older than
a couple of minutes means the sync is not working. Alerting on that is part of plan item 5.6.

**What a failure means for security:** if the sync stops, the list stays as it was. Boards already
listed keep working; a board blocked after the stop keeps working until it is fixed. So a stale sync
is something to repair the same day, and it is why the second layer (the signed list, step 1.6b)
exists.

---

## 9. Production

Not part of this step. At the production release (`docs/WORKFLOW.md` section 4, with the broker
change in `docs/BROKER.md` section 6) use `deploy/production/vigilx-acl-sync.*` with a production
read-only login, `--env production`, and run the program once with `--no-reload` **before** the new
broker config is switched on, because the new config refuses to start without the file.

---

## 10. Rolling back

Undo is two small things, in this order:

```bash
systemctl disable --now vigilx-acl-sync.timer
printf 'pattern readwrite sg/%%u/#\n' > /etc/mosquitto-staging/acl-devices
chown mosquitto:mosquitto /etc/mosquitto-staging/acl-devices && chmod 640 /etc/mosquitto-staging/acl-devices
systemctl kill --signal=HUP mosquitto-staging
```

That puts back the rule from step 1.5 (every board with a valid operating certificate may use its
own topics). The registry and the admin endpoints are harmless to leave in place.

---

## 11. What this step does not do

* **A blocked board can still open a connection.** The broker cannot tell at connection time; it just gives it nothing. Step 1.6b (`docs/REVOCATION-CRL.md`) adds the signed revocation list that refuses new connections too.
* **No backend check.** The backend still trusts anything that arrives on a topic it listens to. Step 1.7 makes it ignore boards that are not allowed.
* **No device HTTP API or enrollment checks yet.** Steps 1.8 and 1.10 read the same registry.
* **No customer-facing "report stolen" button.** That is Phase 2: today only an administrator can block a board.
* **No automatic alert if the sync stops.** Plan item 5.6.

---

## 12. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `REFUSED: refusing to cut the list from N boards to M` | The mass-lockout guard | Check the database. If it is really intended, run once by hand with `--allow-shrink` |
| `could not read the registry ... old file kept` | The database login failed or the database is down | Check `ACL_SYNC_DATABASE_URL`, `systemctl status postgresql` |
| `ACL_SYNC_DATABASE_URL is not set` | The env file is missing or has no such line | See section 6 |
| `the file is updated but the broker could not be told` | `systemctl kill` failed | Check the unit name with `systemctl status mosquitto-staging`; the next run retries |
| A good board cannot talk | It is not on the list: still `manufactured`, certificate revoked or expired, or serial in the wrong format | Look at it with `GET /api/admin/devices/<serial>`, then wait for the next run (15 s) |
| `WARNING skipped N serial(s)` | A row in the registry has a serial in the wrong format | Fix the row; the program never writes a bad serial |
| Broker will not start: `acl_file ... No such file` | The file does not exist yet (fresh server) | Run the program once with `--no-reload` before starting the broker |
