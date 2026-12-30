# The signed revocation list: the second lock (step 1.6b)

Step 1.6a keeps stolen or retired boards off the broker with a **guest list** that the server
builds from the registry. This step adds a second, independent lock: a **signed revocation list**
(CRL). The broker reads it and turns a revoked certificate away *at the door*, before the board
even gets to say who it is.

Why two locks? The guest list is built by software on the server. The signed list is made with the
Operating CA key, which **never leaves the provisioning computer**. If the guest list were ever
wrong (a bug, a bad database row), the signed list still stops a revoked certificate.

---

## 1. In plain words

* **Guest list (1.6a)**: the doorman's clipboard. Updated every 15 seconds. Also cuts a board that is
  *already inside*.
* **Cancelled-cards list (1.6b)**: a printed notice from the card office saying "these card numbers
  are cancelled". The doorman checks every card against it at the door. The office signs it, so
  nobody can forge or alter it. It does not throw out someone already inside.

A notice has a **use-by date** (60 days). If the notice runs out, a careful doorman refuses
**everyone** (he can no longer be sure who is cancelled). So the card office must re-sign a fresh
notice **at least once a week**, even when nothing changed.

```
 provisioning computer                 server                            broker
 ─────────────────────                 ──────                            ──────
 publish_crl.py                        stores the signed list            reads crl.pem
   asks server: what is revoked? ───►  (checks it, never signs)          refuses revoked
   signs with Operating CA key         vigilx-acl-sync (every 15 s):     certificates at
   uploads the signed list      ───►   re-checks it, copies it to  ───►  the handshake
                                       crl.pem, signals the broker
```

---

## 2. Your weekly habit

Run this on the provisioning computer (the Mac, for staging) **once a week**, and **right after**
you revoke or retire anything that must be refused at the door:

```bash
python3 tools/provision/publish_crl.py --env staging --api https://vigilx-staging.duckdns.org --email FACTORY_EMAIL
```

It asks for the factory password, then the Operating CA passphrase (both hidden). Add `--dry-run` to
see what would be signed without signing anything. It keeps a public copy in `~/vigilx-pki/<env>/crl/`.

How to see the state any time (factory or admin login): `GET /api/crl/status` shows, per issuing CA,
the list number, days left and how many revocations are **not yet** on the list (`pending_revocations`).

| Days left | Meaning | Action |
|---|---|---|
| 60 → 45 | Healthy | Normal weekly run |
| under 45 | The weekly run was missed for 2+ weeks. The sync program logs a WARNING (once) | Run `publish_crl.py` |
| under 14 | The sync program logs an ERROR. Boards will start being refused at 0 | Run `publish_crl.py` **now** |
| 0 | The broker refuses **every** certificate board | Run `publish_crl.py`; no restart is needed |

The sync run exits with an error whenever the list is missing or unusable, so a systemd failure on
`vigilx-acl-sync.service` is also your alarm. (A proper alert is plan item 5.6.)

---

## 3. What is checked, and where

The same checker (`tools/pki/crl.py`, `verify_crl`) runs in three places: the signing tool, the
server on upload, and the sync program before it installs a file. A list is accepted only if:

* it is exactly one plain full CRL (no delta or scoped lists), not oversized;
* it was signed by one of **our** issuing CAs (the ones in `operating-trust.pem`) and the signature is valid;
* that CA certificate is valid now;
* it is not dated in the future, **not expired**, and not valid for more than 90 days;
* it has a CRL number, and the number is **higher** than the one before (an old list with fewer
  cancellations can never replace a newer one: the number is the signing time in seconds);
* **every** issuing CA in the trust file has a valid list, or nothing is switched (old file stays).

The server also refuses a different list that re-uses a stored number (409) and keeps the newest 10 per CA.
The signing tool refuses to sign if its clock differs from the server's by more than 60 seconds,
if the server is the wrong environment, or if any revoked certificate cannot be expressed on a list.

What is **on** a list: every certificate with purpose `operating`, revoked, and not yet expired
(expired ones are refused anyway and are dropped). Birth certificates are not on it: they are not
accepted at the broker at all, and step 1.8 checks the registry for them.

---

## 4. Files

| File | What |
|---|---|
| `tools/pki/crl.py` | Build (signer only) and verify (everyone) |
| `tools/provision/publish_crl.py`, `publisher.py` | The signing tool |
| `backend/app/routes/crl.py`, `services/crl_registry.py` | `GET /api/crl/revoked`, `GET /api/crl/status`, `POST /api/crl` (factory or admin) |
| table `crl_publications` | The stored signed lists (public data) |
| `tools/revocation/acl_sync.py --crl --trust` | Installs `crl.pem` for the broker |
| `/usr/local/sbin/vigilx_pki_crl.py` | Root-owned copy of `tools/pki/crl.py` next to the installed sync program |
| `/etc/mosquitto-staging/crl.pem` | What the broker reads (generated; do not edit) |
| setting `OPERATING_TRUST_FILE` | Backend env: path of `operating-trust.pem` (must be readable by the backend user) |

---

## 5. Setting it up on staging (order matters)

The broker **will not start** if `crlfile` points to a missing file, so the file must exist *before*
that line is added.

1. Merge and deploy (`deploy/deploy.sh main`). The migration creates `crl_publications`.
2. Add `OPERATING_TRUST_FILE=/etc/vigilx-staging/operating-trust.pem` to `/etc/vigilx-staging/backend.env` (a root-owned, mode 644 public copy of the trust file; the backend user cannot read the broker's own folder, so keep this second copy and refresh it whenever the CA trust file changes), then restart `vigilx-staging`.
3. Let the sync login read the new table: `GRANT SELECT ON crl_publications TO vigilx_acl_sync;`
4. From the Mac: run `publish_crl.py` (an empty list is fine).
5. Install the updated program **and** its checker: `acl_sync.py` → `/usr/local/sbin/vigilx-acl-sync`, `tools/pki/crl.py` → `/usr/local/sbin/vigilx_pki_crl.py` (both root-owned, mode 755/644). Install the new `vigilx-acl-sync.service`, `systemctl daemon-reload`.
6. Run the sync once by hand: `crl.pem` now exists.
7. **Only now** add `crlfile /etc/mosquitto-staging/crl.pem` to the certificate door in `mosquitto-staging.conf` and restart `mosquitto-staging`.
8. Test with a spare board: connects; revoke its operating certificate; run `publish_crl.py`; within ~15 s a **new** connection with that certificate is refused.

When a new CA generation (G2) is added, create **G2's list first** (`--generation 2`), before issuing
G2 certificates, or the installer will (correctly) refuse to switch.

---

## 6. Rolling back

Remove the `crlfile` line from the broker config, restart the broker, and remove `--crl/--trust`
from the sync unit (`daemon-reload`). The guest list (1.6a) keeps working on its own. The stored
lists and the table are harmless.

---

## 7. What this step does not do

* **It does not drop a board that is already connected.** That is the guest list's job (1.6a).
* **CA key compromise** is out of scope here: it needs a new CA (key ceremony, plan item 5.5).
* **No automatic weekly signing**: the key is on the provisioning computer on purpose. Plan item 5.6 adds an alert when it is overdue.
* The reason a certificate was revoked is not put on the list (kept in the audit log).

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `no valid revocation list for ...` in the sync log | None published yet, or the newest is expired/forged | Run `publish_crl.py` |
| `is OLDER than the installed one` | A stale list in the database | Publish a fresh list; investigate who wrote the old one |
| `clock differs from the server's` | The signing computer's clock is off | Fix the clock |
| Server answers 503 on `/api/crl` | `OPERATING_TRUST_FILE` unset or unreadable | See setup step 2 |
| All boards refused suddenly | The list expired | Run `publish_crl.py` |
| Broker will not start: `crl.pem ... No such file` | `crlfile` added before the file existed | Run the sync once, or remove the line |
