# The device HTTP API: boards prove themselves with a certificate (step 1.8)

Before this step the camera sent a shared secret (`X-Device-Key`) that the owner created in the app.
Now a board connects over HTTPS the same way it connects to the broker: with its **certificate**. The
old key, its endpoint (`POST /api/device/key`) and its database columns are removed. Nothing is kept for
them.

## 1. In plain words

Think of a building with two entrances for staff.

* **Entrance A (port 8444)** is for staff with a **daily badge** (the operating certificate). It leads
  to the camera-upload counter and nowhere else.
* **Entrance B (port 8445)** is for brand-new staff with only their **hiring letter** (the birth
  certificate). It leads to one desk: "please issue me a daily badge" (`/api/device/enroll`). Nothing
  else.

Each entrance has its own guard (nginx) who knows only that entrance's authority. A hiring letter does
not open entrance A and a daily badge does not open entrance B. The guard checks the badge
cryptographically and tells the clerk inside (the backend) who is at the door. The clerk **checks the
badge again** and then looks the person up in the register: stolen? badge cancelled? If so, no service,
immediately.

## 2. The picture

```mermaid
flowchart LR
    BOARD["Board"] -- "8444: operating certificate" --> N1["nginx door A"]
    BOARD2["New board"] -- "8445: birth certificate" --> N2["nginx door B"]
    N1 -- "X-Device-Cert (set by nginx)" --> BE["Backend 127.0.0.1:8001"]
    N2 -- "X-Enroll-Cert (set by nginx)" --> BE
    BE --> REG[("Registry: board status, certificates")]
```

## 3. What each layer checks

| Layer | Checks |
|---|---|
| nginx (TLS handshake) | the board holds the private key; the certificate was signed by **this door's** authority (operating or enrollment) |
| backend, certificate | again: signed by an issuing CA under a root in this tree's trust file, the right kind of CA, inside its dates, a client certificate, not a CA, a valid serial name |
| backend, registry | this exact certificate (fingerprint) is registered **for this board**, not revoked, not expired in the registry |
| backend, board rule | operating door: the same rule as step 1.7 (status `unclaimed` or `active` and a live operating certificate). Enrollment door: status `unclaimed` or `active` only (an expired operating certificate is the very reason to enroll) |

Every identification failure gives the **same** answer `401 Invalid device credentials`, so nobody can
learn which boards or certificates exist. A known board that is blocked gets `403 This device is not
available`.

## 4. Why a header from nginx can be trusted

A certificate is public, so a header holding one proves nothing by itself. Three things make it safe:

1. nginx **sets** `X-Device-Cert` / `X-Enroll-Cert` itself and **erases** any copy sent by a visitor.
   The erasing is in the board doors **and** in the normal 443 site (`/ws` included). A test with a
   real nginx proves this.
2. The backend listens on `127.0.0.1` only. Only nginx can reach it. **Never** make it listen on a
   public address.
3. The handshake already proved the board holds the key; the backend re-checks the certificate chain
   against its own copy of the right trust file, so even a stray header cannot name a certificate from
   the wrong tree.

## 5. The enrollment endpoint

`POST /api/device/enroll` on port 8445 with body `{"csr_pem": "<PEM certificate request>"}`.

* The request must be what a vigilX board sends: ECDSA P-256, SHA-256, exactly one name `CN=<its own
  serial>`, no extensions. A board can ask only in its **own** name.
* We **record** it and answer `{"request_id", "status": "pending", "serial"}`. **Nothing is signed on
  the server.** The Operating CA key stays on the provisioning computer. (Online signing is decided
  in step 5.5.)
* Sending the same request again returns the same answer. A new request replaces the waiting one.
  At most 10 requests per board per day (`429` after that).
* The factory lists waiting requests with `GET /api/factory/enrollments` and signs them with the
  batch tool (`docs/RENEWAL.md`); the board then collects its certificate (step 1.10):
  `GET /api/device/enroll/<request_id>` on port 8445 (birth certificate) answers
  `{request_id, kind, status, certificate_pem}`; the certificate is there once `status` is `issued`.
  A board can read only its **own** requests (anything else is `404`).
* **Renewal:** `POST /api/device/renew` on port 8444 (operating certificate) with the same body, only
  in the last 60 days of the certificate presented (`409 Too early` before that). Collect with
  `GET /api/device/renew/<request_id>`. Every request needs a **new** key (`422` if a key was used
  before). Requests and renewals share the limit of 10 a day.

## 6. What changed for existing things

| Thing | Now |
|---|---|
| `POST /api/device/key`, `X-Device-Id`/`X-Device-Key` | removed |
| `vehicles.device_key_hash`, `device_key_created_at` | dropped by migration `f8b4d1e6a259` |
| `/api/device/...` on the normal site (443) | `404`; boards use 8444 / 8445 |
| camera upload endpoints | same paths and behaviour, authenticated by certificate; the board must be attached to a vehicle (`409` otherwise) |
| `backend/event_recorder.py` (prototype camera script) | uses its certificate on port 8444 since step 1.9 (`docs/SIMULATOR.md`) |

## 7. Settings and files

| What | Where |
|---|---|
| `OPERATING_TRUST_FILE` | backend env: the operating trust file (also used for revocation lists, 1.6b) |
| `ENROLLMENT_TRUST_FILE` | backend env: the enrollment trust file. Empty = enrollment off (`503`) |
| trust files on the server | `/etc/vigilx-staging/operating-trust.pem`, `/etc/vigilx-staging/enrollment-trust.pem` (public, root-owned, mode 644). Rebuild with `tools/pki/make_trust_bundle.py` whenever a CA changes |
| nginx | `deploy/staging/nginx-vigilx-staging-devices.conf` (8444 and 8445) and the edited `nginx-vigilx-staging.conf` |
| AWS security group | open TCP **8444** and **8445** |
| code | `app/core/device_auth.py`, `app/services/device_identity.py`, `app/services/enrollment.py`, `app/routes/device.py` |
| tests | `tests/test_device_api.py`, `tests/test_device_nginx.py` (real nginx), `tests/test_device_upload.py` |

The backend re-reads a trust file when it changes, so replacing the file needs no restart. nginx needs
`nginx -s reload` (or `systemctl reload nginx`).

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Board cannot connect at all (handshake error or `400 No required SSL certificate`) | certificate from the wrong tree, expired, or not signed by a CA in the door's trust file | check which door; rebuild and reload the trust file |
| `401 Invalid device credentials` | certificate not registered for that board, revoked, expired, or not valid for the tree | look at the backend log (`Device certificate refused ...`) and `GET /api/admin/devices/<serial>` |
| `403 This device is not available` | board is stolen, retired, or has no live operating certificate | release it or fix its certificate |
| `409 This device is not attached to a vehicle yet` | a good board that nobody attached to a vehicle | the owner registers the vehicle (claim flow comes in 2.5) |
| `503 Device access is not configured` | trust file setting empty | set `OPERATING_TRUST_FILE` / `ENROLLMENT_TRUST_FILE` and restart the backend |

## 9. Rolling back

Revert the pull request, run `deploy.sh` for the previous commit (the migration's downgrade puts the
two empty key columns back; the old keys cannot come back), put the old nginx site file back, remove
the symlink for `vigilx-staging-devices`, and `nginx -t && systemctl reload nginx`.
