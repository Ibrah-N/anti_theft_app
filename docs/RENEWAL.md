# Renewal and re-enrollment of the operating certificate (step 1.10)

## 1. In plain words

A board's **operating certificate** lasts one year. Before it runs out the board must get a new one,
with no gap and without a technician. This step builds that, in three parts:

1. **The board asks** (with a *new* key, never the old one) and the server writes the request down.
2. **The factory signs** waiting requests in a batch, on the provisioning computer (the Operating CA
   key never goes near the server), and hands each signed certificate back to the server.
3. **The board collects** its certificate and installs it.

Nothing is signed on the server. The server only checks and stores.

## 2. Two ways in

| Situation | Board shows | Door | Request |
|---|---|---|---|
| Operating certificate has **60 days or less** left | operating certificate | port 8444 | `POST /api/device/renew` |
| Operating certificate **expired** (switched off for a long time) | birth certificate | port 8445 | `POST /api/device/enroll` |

Renewal is refused as *too early* before the last 60 days (`409`), and after a newer certificate has
already been issued. The old certificate is **not** revoked: it keeps working until it expires, so the
board never has a gap. A board may hold at most **two** live operating certificates.

## 3. The rules the server enforces

* Every request needs a **new key**. A key the board has used before (in any certificate or earlier
  request) is refused with `422`.
* A request can only be in the board's own name, and the board must be `unclaimed` or `active`.
  A `stolen`, `retired` or `manufactured` board gets nothing, even if a request is already waiting.
* When the factory hands a certificate back, the server checks **all** of this before storing it:
  signed by our Operating CA and valid now, a client certificate, the right board name, made for
  **the key the board sent** (not another), lifetime at most one year plus 35 days, not already
  registered, and fewer than two live operating certificates.
* Everything is in the audit log (`device.renewal_requested`, `device.enrollment_requested`,
  `device.certificate_issued`).
* A board can read only its own requests; everything else is `404`.

## 4. The factory's weekly job

On the provisioning computer (the Mac), about once a week, together with the revocation list
(`docs/REVOCATION-CRL.md`):

```bash
python3 tools/provision/issue_pending.py --env staging --api https://vigilx-staging.duckdns.org --email FACTORY_EMAIL
```

It asks for the factory password, shows a table of waiting requests (board, kind, board status, when
it asked, verdict), asks `yes`, then asks for the Operating CA passphrase **once**, signs, and hands each
certificate to the server. Use `--dry-run` to only look. A certificate the server refuses is thrown away
(never written to disk). Accepted ones are saved as public copies in `~/vigilx-pki/<env>/issued/` and
logged in `issued.log`. Exit code is 1 if any failed.

## 5. On the board (or the simulator)

```bash
python3 board_credentials.py renew   --board ~/vigilx-test-board5   # new key + request
python3 board_credentials.py collect --board ~/vigilx-test-board5    # later: install it
```

`renew` chooses the right door itself and keeps the new key in `<board>/next/`. Running it again keeps the
same new key. `collect` says `pending` until the factory has signed. When it is there, the board checks it
is for **its new key**, its own name and the Operating CA, copies the old files to `<board>/previous/`,
writes the new files and swaps them in (key first, then certificate), and checks the pair. After that
the simulator uses the new certificate at its next start.

## 6. What a real board does

Exactly the same, automatically: start `renew` at a random time in the 60-day window (so the fleet
never asks all at once), poll `collect` now and then, install, reconnect. The factory's weekly batch means
a renewal can take up to about a week, so 60 days leaves plenty of room.

## 7. Files and changes

* Server: `app/services/enrollment.py`, `app/routes/device.py`, `app/routes/factory.py`, migration
  `a3c5e7f91b24` (adds `enrollment_requests.kind`, `certificate_pem`, `issued_at` and
  `device_certificates.public_key_sha256`; reversible).
* nginx (`deploy/staging/nginx-vigilx-staging-devices.conf`): port 8445 now also lets a board read
  `/api/device/enroll/<number>`. **Reload nginx after updating** (see the rollout steps).
* Tools: `tools/provision/issue_pending.py`, `backend/board_credentials.py` (`renew`, `collect`).
* Tests: `test_renewal.py`, `test_issue_pending.py`, `test_board_credentials.py`, `test_device_nginx.py`.

## 8. Not built yet (on purpose)

* **Birth certificate renewal.** Birth certificates last 5 years (first expiry 2031). To be decided well
  before then; an expired birth certificate gets no grace period and needs a service visit.
* **Online signing.** Signing is offline, in batches. Whether an automatic signer is worth having is
  decided with the key ceremony (5.5).
* **Alert for requests waiting more than 7 days, and for a certificate close to expiry on a board that
  has not asked:** production monitoring (5.6).
* A renewal request made by a board with a `stolen` status is refused; nothing else needs to be done.

## 9. Troubleshooting

| You see | Meaning |
|---|---|
| `Too early to renew` | More than 60 days left. Try later. |
| `A new key is required` | The board reused a key. Delete `<board>/next/` and run `renew` again. |
| `A newer certificate has already been issued` | Collect it. |
| `collect` says `pending` for days | The weekly batch has not run: run `issue_pending.py`. |
| `The certificate is not for the key the board sent` | The tool signed a different request than the board's; run `renew` again. |
| `board is stolen: refused` (tool table) | By design. |
