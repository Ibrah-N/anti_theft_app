# Private CA and device certificates (PKI)

How vigilX proves that a box is really *our* box, how that proof is renewed, replaced and
withdrawn, and how to run the tools in `tools/pki/`. Read section 1 first; the rest is reference.

## 1. The idea in plain words

A **certificate** is a device's ID card. A **certificate authority (CA)** is the stamp that makes
the card believable. The broker (Mosquitto) accepts a device only if its card carries a stamp
we made. The card never contains the device's secret: the device keeps its **private key** inside
its chip and proves it owns the card by signing a random challenge during the connection.

We use **two separate trees** of stamps, so the most precious stamps stay locked away and one
kind of card can never be mistaken for the other:

```
Operating tree                                   Enrollment tree
Operating Root CA   20 years  OFFLINE            Enrollment Root CA   20 years  OFFLINE
 └── Operating CA    5 years                      └── Enrollment CA   10 years
      signs OPERATING certificates                     signs BIRTH certificates
      (what the broker accepts)                        (what the enrollment endpoint accepts)
```

The broker trusts **only** the operating tree and the enrollment endpoint trusts **only** the
enrollment tree. A broker can only trust a whole chain down from a root, so with one shared root it
would also have accepted birth certificates (we proved this with a real Mosquitto in step 1.5). With
two roots a birth certificate simply leads to a root the broker has never heard of.

| Certificate | Lifetime | What it may do | Who accepts it |
|---|---|---|---|
| **Birth** (factory) | 5 years, renewed online | Talk **only** to the enrollment endpoint, to ask for an operating certificate | Enrollment endpoint only |
| **Operating** (daily) | 1 year, renewed automatically | Connect to MQTT and the device API | Broker and device API only |

**Why two kinds?** If there were one certificate, a device whose certificate expired or was
revoked could not connect, so it could not ask for a new one, and every such car would need a
physical recall. With a birth certificate the device can always reach the enrollment endpoint
and request a fresh operating certificate (with a new key pair made inside the chip).

## 2. Staging and production are separate worlds

| | Staging | Production |
|---|---|---|
| Two root CAs | their own, encrypted files on your Mac | their own, **offline**, created at the key ceremony (plan 5.5) |
| Issuing CAs | its own, on your Mac | its own, on the provisioning station (ideally a hardware token) |
| Broker trusts | only the staging operating tree | only the production operating tree |
| Serial names | `STG-000001` ... | `AGS-000001` ... |

- The environment name is written into every certificate (`OU=staging` or `OU=production`), and
  a CA **refuses to sign** for the other environment. A staging card fails the production broker
  mathematically, not by promise.
- **No CA private key ever lives on the server.** The server holds only public certificates and the
  revocation list.
- Staging is the rehearsal: do everything on staging first, so the production ceremony is the second
  time, not the first.

## 3. Running the tools (staging)

Use the same Python environment as `check.sh` (it already contains `cryptography`). From the repo
folder:

```bash
python tools/pki/create_root_ca.py --env staging --tree operating
python tools/pki/create_issuing_ca.py --env staging --purpose operating
python tools/pki/create_root_ca.py --env staging --tree enrollment
python tools/pki/create_issuing_ca.py --env staging --purpose enrollment
python tools/pki/verify_chain.py --root ~/vigilx-pki/staging/root-operating-ca.crt \
                                 --issuing ~/vigilx-pki/staging/operating-ca-g1.crt
python tools/pki/make_trust_bundle.py --env staging --tree operating
```

What each does:
- `create_root_ca.py` asks for a new passphrase **twice** (at least 16 characters; use a few random
  words, a **different one for every root and every CA**, and keep them in your password manager)
  and creates the root of one tree.
- `create_issuing_ca.py` asks for the passphrase of **its own tree's root**, then a new one for the new CA.
  An enrollment CA cannot be signed by the operating root, or the reverse: the tool refuses.
- `verify_chain.py` checks signature, environment, tree, dates and CA limits and prints the SHA-256
  fingerprints. It ends with `CHAIN OK` or `CHAIN NOT VALID`.
- `make_trust_bundle.py` writes `operating-trust.pem` (or `enrollment-trust.pem`): the public file a
  server uses to decide whom to trust. It holds that tree's root and every issuing CA generation under
  it, after checking each one. **`operating-trust.pem` is what goes on the broker** (step 1.5).

Everything is written to `~/vigilx-pki/<env>/` (outside the repository; the tools refuse to write
inside a git folder and never overwrite an existing file):

| File | Secret? | Meaning |
|---|---|---|
| `root-operating-ca.key`, `root-enrollment-ca.key` | **YES** | Root private keys, each encrypted with its own passphrase. Back them up, then keep them offline. |
| `root-operating-ca.crt`, `root-enrollment-ca.crt` | no | Root certificates. Public. |
| `operating-trust.pem` | no | Operating root + operating CA(s). Public. **Goes to the broker.** |
| `enrollment-trust.pem` | no | Enrollment root + enrollment CA(s). Public. Goes to the enrollment endpoint (step 1.8). |
| `operating-ca-g1.key` | **YES** | Operating CA private key (encrypted). Lives where device certificates are signed. |
| `operating-ca-g1.crt` | no | Its certificate. |
| `operating-ca-g1-chain.pem` | no | The operating CA certificate followed by its root. |
| `enrollment-ca-g1.*` | same | The same three files for the enrollment CA. |

`g1` means "generation 1". The replacement of a CA is `g2` (section 5).

**Rules that never bend**
1. No passphrase on the command line, in an environment variable, in chat, in git or in email.
   The tools ask on the terminal, hidden.
2. `*.key` files are never committed (`.gitignore` blocks them) and never copied to the server.
3. Before you trust a certificate you were given, compare its SHA-256 fingerprint with the one
   printed at creation, in person or over a channel you trust.
4. Production keys are made only at the key ceremony: offline computer, two people, two encrypted
   backups in two places. The tool asks you to type `PRODUCTION` to make you stop and check.

## 4. The device lifecycle

| Moment | What happens |
|---|---|
| **Factory** (plan 5.1) | The device makes its own key pair inside the chip and sends a request (CSR). The enrollment CA signs a **birth** certificate; the operating CA signs the first **operating** certificate. The device is registered in the device registry (`devices`, `device_certificates`). |
| **Normal life** | The device connects to MQTT with its operating certificate. The broker reads the device name from it and allows only that device's own topics. |
| **Renewal** (about 60 days before expiry) | The device sends a new request over its still-valid operating certificate. The server signs a new certificate. The device switches over and confirms. Renewal times are randomised so the fleet never renews all at once. |
| **Birth certificate renewal** (starts about 12 months before its 5 years end) | The birth **key** never changes, it stays inside the chip. Only the **certificate** is replaced: the device sends a new request for the same key over its still-valid birth certificate and the enrollment endpoint signs a new one. **Not built yet** (step 1.10 renews the *operating* certificate only; the first birth certificates expire in 2031, so this is decided before then, see `docs/RENEWAL.md` section 8). A board whose birth certificate has expired gets no grace period and needs a service visit. |
| **Operating certificate lapsed** (car parked for months) | The device falls back to its birth certificate, asks the enrollment endpoint for a new operating certificate and carries on. No customer action. |
| **Operating certificate revoked** (suspected compromise) | The broker refuses it within about a minute. Re-enrollment through the birth certificate needs the **owner's approval in the app**; the owner is notified and the event is audited. |
| **Stolen** | The owner marks the device stolen. Its certificates are revoked, the backend drops its messages and re-enrollment is refused. |
| **Ownership transfer** | The device identity does not change, so no new keys. Only the ownership record changes. |
| **Failed factory test** | Both certificates are revoked before the board leaves the factory. |
| **Birth key compromised** | The birth certificate is revoked. The device needs a physical service visit. The chip lock-down (plan 5.4) makes this rare. |
| **Device clock wrong** | The firmware gets the time from the 4G modem before any TLS. The server always checks expiry with its own clock. |

## 5. CA expiry and replacement

The rule: **a certificate never outlives its issuer, and an issuer is replaced while it still has
at least as much life left as the longest certificate it signs.** The tool enforces the first half
(it refuses to create a certificate that would outlive its issuer).

| CA | Lifetime | Replace by | Calendar reminder |
|---|---|---|---|
| Operating and Enrollment roots | 20 years | year 15 (new root, five years of overlap) | year 14 |
| Enrollment CA | 10 years | year 5 (`--generation 2`) | year 4 |
| Operating CA | 5 years | year 3 (`--generation 2`); stop using g1 at year 4 | year 2 |

Replacing an issuing CA (its tree's root key is needed, so this is a mini ceremony):

```bash
python tools/pki/create_issuing_ca.py --env staging --purpose operating --generation 2
```

Then rebuild `operating-trust.pem` with `make_trust_bundle.py` and put it on the broker (both CAs are in it during the overlap), start signing new certificates with it, and let the
devices renew naturally onto it. `verify_chain.py` prints a warning when a CA has less than a year left.

If an **issuing CA key leaks**: revoke that CA (the root signs the revocation), create the next
generation, and every device re-enrolls through its birth certificate, spread out over time. If the
**root key leaks** there is no quick fix: this is why it is offline, encrypted, on two backups and
only ever used for ceremonies. If a CA key is **lost** (not leaked), existing certificates keep working
until they expire, which is what the two backups are for.

Also watch the server's own Let's Encrypt certificate (renewed automatically; an alert at 14 days
left is part of plan step 5.6) and the **dashboard alert** "certificates expiring within 60 days
with no renewal".

## 6. What exists today and what comes next

| Plan step | What | State |
|---|---|---|
| 1.1 | Device registry and audit log | done |
| 1.2 | The CAs and their tools | done |
| 1.3 | Admin and factory roles and API | done |
| 1.4 | Tool that issues certificates from a CSR (birth and operating), see `docs/PROVISIONING.md` | done |
| **1.5** | **Broker: one login per device, ACLs; two separate trees**, see `docs/BROKER.md` | done |
| 1.6a | Instant revocation: administrator block/revoke endpoints and the broker's guest list, see `docs/REVOCATION.md` | done |
| 1.6b | Signed revocation list (CRL) for new connections, see `docs/REVOCATION-CRL.md` | done |
| 1.7 | Backend only trusts registered boards; the shared-password device door is removed, see `docs/REGISTRY-GATE.md` | done |
| 1.8 | Device HTTP API with client certificates, and the enrollment endpoint, see `docs/DEVICE-API.md` | done |
| 1.9 | The simulator is a real board (certificate, staging only), see `docs/SIMULATOR.md` | done |
| **1.10** | **Renewal and re-enrollment** of the operating certificate, see `docs/RENEWAL.md` | **done in this change** |

## 7. Troubleshooting

| Message | Meaning and fix |
|---|---|
| `already exists. Refusing to overwrite it.` | The tool protects existing keys. Move the old folder away on purpose if you really want to start over (and only on staging). |
| `wrong passphrase, or not a private key` | Typed the wrong passphrase. There is no recovery: this is why the backups and the password manager matter. |
| `is inside a git repository` | Choose an `--out` folder outside the repo (the default `~/vigilx-pki/<env>` is). |
| `refusing to sign ... never be mixed` | You tried to sign with a root from the other environment. |
| `outlive its issuer` | The new certificate would last longer than its CA. Create the next CA generation first. |
| `CHAIN NOT VALID` | Read the `PROBLEM:` lines above it; each says exactly what is wrong. |
