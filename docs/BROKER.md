# The MQTT broker and device certificates (step 1.5)

How the Mosquitto broker lets boards in with a certificate. There is no shared device password any more (removed in step 1.7). Picture
version: `docs/DEVICE-IDENTITY-EXPLAINED.md`. How certificates are made: `docs/PKI.md` and
`docs/PROVISIONING.md`.

## 1. What changed, in plain words

The broker has **two doors**. Each door has its own rules (`per_listener_settings true`).

| Door | Port (staging / production) | Who uses it | How they prove themselves |
|---|---|---|---|
| 1. Backend | 1884 / 1883, this machine only | the vigilX backend | its own username and password (`vigilx_backend`), allowed every `sg/` topic |
| 2. **Certificate** devices | 8894 / 8893 | boards with an operating certificate | their certificate. **No password exists for devices** |

```mermaid
flowchart LR
    BOARD["Board with certificate"] -- "8894 / 8893 (encrypted, certificate)" --> D2["Door 2"]
    BACK["vigilX backend"] -- "1884 / 1883 (this machine only)" --> D1["Door 1"]
    D1 --> B(("Mosquitto"))
    D2 --> B
```

**Step 1.7 removed the old third door** (port 8884 / 8883: prototype boards with one shared password). Nothing is kept for it. A board that is not in the device registry with a live operating certificate cannot connect, and the backend ignores it even if it could (`docs/REGISTRY-GATE.md`).

On door 2 (the certificate door):
* The broker trusts **only the operating tree** (`operating-trust.pem`). A **birth** certificate leads to the enrollment root, which the broker does not know, so it is refused. A certificate from another CA, another environment, or an expired one is refused too.
* The device's **name from its certificate** (for example `STG-000123`) becomes its MQTT username.
* The ACL `pattern readwrite sg/%u/#` lets `STG-000123` use `sg/STG-000123/...` and nothing else. It cannot read or command another board.

The backend now has **its own** login. Before, the backend and every device shared one password, so
any device could have impersonated the backend. The backend's password is on a door devices never see.

## 2. Files

In the repository:

| File | What |
|---|---|
| `deploy/staging/mosquitto-staging.conf` | the staging broker config (two doors) |
| `deploy/staging/acl-backend` | the backend may use every `sg/` topic |
| `tools/revocation/acl_sync.py` | **generates** `acl-devices` (the guest list) from the device registry: see `docs/REVOCATION.md` |
| `deploy/production/mosquitto-vigilx.conf` + ACL files | the **template** for production. Not applied yet |
| `backend/tests/test_mqtt_mtls.py` | starts a real Mosquitto with these exact files and tries to break in |

On the staging server (`/etc/mosquitto-staging/`):

| File | Secret? | What |
|---|---|---|
| `mosquitto.conf` | no | copy of the repo file |
| `passwd-backend` | **yes** | the backend's password (hashed) |
| `acl-backend` | no | copy of the repo file |
| `crl.pem` | no | **generated** by `vigilx-acl-sync` (step 1.6b) from lists signed on the provisioning computer. Do not edit by hand |
| `acl-devices` | no | **generated** every 15 seconds by `vigilx-acl-sync` (step 1.6a). Do not edit by hand |
| `operating-trust.pem` | no | public: operating root + operating CA(s). Made on your Mac with `make_trust_bundle.py` |
| `certs/*.pem` | privkey: **yes** | the Let's Encrypt server certificate, unchanged |

The server never holds a CA private key.

## 3. What this step does not do

* **Revocation is step 1.6.** Since **1.6a** a stolen, retired or revoked board is dropped from the broker's guest list within about half a minute and gets nothing (`docs/REVOCATION.md`). Since **1.6b** a signed revocation list (`crl.pem`, signed on the provisioning computer) also refuses a revoked certificate's *connection* at the handshake (`docs/REVOCATION-CRL.md`). Add `crlfile` only after `crl.pem` exists: the broker will not start without it.
* **The backend checks every board too** (step 1.7, `docs/REGISTRY-GATE.md`): it drops messages from, and refuses commands to, any board the registry does not allow.
* The topic names must equal the certificate name. Boards use `sg/<serial>/...` where `<serial>` is the registry serial.

## 4. The tests

`./scripts/check.sh` (and CI) start a real Mosquitto 2.0.18 in Docker from the repo's own config and check:
a valid operating certificate connects; birth, expired, stranger-CA, other-environment and no certificate are refused;
a board cannot read or write another board's topics, or topics outside `sg/`;
the backend and boards exchange messages; a made-up password opens neither door; and the config file itself
has the required lines (every door refuses anonymous logins, nothing unencrypted faces the internet, the
certificate door is the only door open to devices and has no password file).

If neither Docker nor a local `mosquitto` exists, these tests are skipped.

## 5. Staging rollout

Do this once on staging, in order. Nothing here touches production.

1. **New staging CAs (your Mac).** The old single-root staging CAs are replaced by the two-tree layout (docs/PKI.md section 3). Move the old folder aside, do not delete it: `mv ~/vigilx-pki/staging ~/vigilx-pki/staging-old-single-root`. Create both roots and both issuing CAs, then `make_trust_bundle.py --env staging --tree operating`. Use a different passphrase for each of the four keys.
2. **Open the port.** AWS security group: add TCP **8894** from anywhere. (If port 8884, the old shared-password port, is still open, close it after step 1.7's rollout.)
3. **On the server**, as root, in this order, with a backup first:
   1. copy the current files: `cp -a /etc/mosquitto-staging /root/mosquitto-staging.before-1.5` and `cp -a /etc/vigilx-staging/backend.env /root/backend.env.before-1.5`;
   2. put `operating-trust.pem` (public) on the server, the two ACL files and the new `mosquitto.conf` from the repo into `/etc/mosquitto-staging/`;
   3. create `passwd-backend` with a **new** password typed at a hidden prompt (never reuse another secret);
   4. dry-run the new config on spare ports; it must start without errors;
   5. set `MQTT_USERNAME=vigilx_backend` and the new `MQTT_PASSWORD` in `/etc/vigilx-staging/backend.env`;
   6. restart `mosquitto-staging`, then `vigilx-staging` (staging's backend is offline for a few seconds in between).
4. **Test** from your Mac with a test board's certificates: operating certificate connects and sees only its own topics; the birth certificate is refused; the smoke test passes (`deploy.sh` prints it).

The exact commands, with a check after each, are given when you run this step.

> **Since step 1.6a** `acl-devices` is no longer copied from the repository: `vigilx-acl-sync` generates it from the registry, and a board that is not `unclaimed` or `active` with a live operating certificate gets no topics. For a staging that already runs 1.5, follow `docs/REVOCATION.md` section 7. For a brand-new broker, run the program once with `--no-reload` before the first start.

## 6. Production rollout (later, not part of this step)

Use the six-step release in `docs/WORKFLOW.md` section 4 plus the broker change:
backup of `/etc/mosquitto/` and `backend.env`; build the production trust file from the **production** operating tree (created at the key ceremony, plan 5.5); apply `deploy/production/mosquitto-vigilx.conf`; open TCP 8893.
Production's current broker still has the old shared-password door (8883) until this release. At the release, the backend moves to its own `vigilx_backend` login on door 1, the old door is removed, and any prototype board that still uses the shared password stops working. Plan for that: every board that must keep working needs a certificate first (steps 1.4 and 1.10).

## 7. Rolling back

Restore the copies from the backup (`mosquitto.conf`, the password file, `backend.env`) and restart `mosquitto-staging` and then `vigilx-staging`. To undo only step 1.6a, see `docs/REVOCATION.md` section 10.

## 8. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Broker will not start after the change | `per_listener_settings true` must be the first setting; every door must repeat its own `allow_anonymous`, `password_file`, certificates. Read `journalctl -u mosquitto-staging -n 30`. |
| Backend cannot connect (`Not authorised`) | `MQTT_USERNAME`/`MQTT_PASSWORD` in `backend.env` do not match `passwd-backend`; restart `vigilx-staging` after changing them. |
| A board is refused with a certificate | Wrong CA tree (birth certificate), expired, wrong environment, or the board's clock is wrong. The broker log shows `certificate verify failed`. |
| A board connects but receives nothing | Its topics do not start with `sg/<its certificate name>/`. The broker logs `Denied PUBLISH` / `Denied SUBSCRIBE`. A denied QoS 1 publish still gets an acknowledgement, so test with a second listening client. |
