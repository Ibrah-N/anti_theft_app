# Issuing device certificates (step 1.4)

`tools/provision/issue_cert.py` signs one device certificate from the board's certificate request (CSR), registers its fingerprint with the server, and writes the result. Background: `docs/PKI.md`. The server side: `docs/FACTORY-API.md`.

## What it does, in order

1. Checks the CSR. It accepts only ECDSA P-256, signed with SHA-256, with exactly one name field `CN=<serial>` in the right format for the environment, and no extensions. It copies **only the public key and the serial** into the certificate.
2. Opens the CA files and checks them: right environment, the right kind of CA (birth uses the Enrollment CA under the enrollment root, operating uses the Operating CA under the operating root), valid chain, not expired.
3. Asks the server: is it the same environment as the CA, is this a factory login, does the board exist, is it still `manufactured`, does it lack a live certificate of this kind.
4. Only then asks for the CA passphrase, signs **in memory**, writes `<serial>-<purpose>.pem.pending`.
5. Registers the fingerprint. If that succeeds the file is renamed to `<serial>-<purpose>.pem`. If it fails the pending file is deleted: **a signed certificate the server does not know about never survives**.

Why that matters: from step 1.5 the broker trusts anything our Operating CA signed unless it is revoked.

## What the certificate looks like

| | |
|---|---|
| Subject | `O=AGIES, OU=<env>, CN=<serial>` (set by the tool, never copied from the CSR) |
| Birth | signed by the Enrollment CA, valid 5 years |
| Operating | signed by the Operating CA, valid 1 year |
| Powers | not a CA, `digitalSignature` only, `clientAuth` only |
| Never | outlives its CA |

The output file holds the device certificate followed by its issuing CA certificate. That is what the board presents.

## Secrets

* The CA passphrase and the factory password are typed hidden on the terminal. They are never arguments, environment variables, logs or files.
* The factory token lives in memory for the run (15-minute token).
* The tool refuses `http://` addresses (except this computer), refuses to overwrite files and refuses to write into a git repository.
* `issued.log` (next to the output) gets one line per certificate: time, serial, purpose, fingerprint, operator. No secrets. The server's audit log is the real record.

## Try it on staging (on your Mac)

You need the staging CA folder from step 1.2 (`~/vigilx-pki/staging/`) and a staging factory account (`docs/FACTORY-API.md`).

Make a fake board: two key pairs and two requests (on a real board the chip does this and the private keys never leave it).

```bash
mkdir -p ~/vigilx-test-board && cd ~/vigilx-test-board
for kind in birth operating; do
  openssl ecparam -name prime256v1 -genkey -noout -out $kind.key
  openssl req -new -key $kind.key -subj "/CN=STG-900002" -sha256 -out $kind.csr
done
ls
```
Check: four files, `birth.key birth.csr operating.key operating.csr`. These test keys are worthless, but keep the folder outside the repo.

Register the board (see FACTORY-API.md, "Try it on staging", steps for `POST /api/factory/devices`) using serial `STG-900002`.

Issue both certificates. The tool asks for the factory password and then the CA passphrase. Paste each command **on its own**:

```bash
cd /path/to/anti_theft   # the repo folder on your Mac
python3 tools/provision/issue_cert.py --env staging --purpose birth --csr ~/vigilx-test-board/birth.csr --api https://vigilx-staging.duckdns.org --email factory-staging@example.com
```
```bash
python3 tools/provision/issue_cert.py --env staging --purpose operating --csr ~/vigilx-test-board/operating.csr --api https://vigilx-staging.duckdns.org --email factory-staging@example.com
```
Check: each prints "certificate issued for STG-900002 (staging)" with a fingerprint and a file under `~/vigilx-pki/staging/issued/`.

Verify with openssl:

```bash
cd ~/vigilx-pki/staging
openssl verify -purpose sslclient -CAfile root-operating-ca.crt -untrusted operating-ca-g1.crt issued/STG-900002-operating.pem
```
Check: `OK`.

Then release the board (`status: unclaimed`) as in FACTORY-API.md. It succeeds only because both certificates are registered.

## Errors you may see

| Message | Meaning |
|---|---|
| `the server at ... is 'X' but you asked for 'Y'` | Wrong `--api` for this `--env`. Nothing was signed. |
| `... is not registered yet` | Register the board first. |
| `has status ... certificates can only be issued to boards still being manufactured` | The board was released or retired. |
| `already has a live <kind> certificate` | Done before. Renewal is not a factory job (step 1.10). |
| `wrong passphrase` | CA key passphrase mistyped. Nothing was signed or registered. |
| `the CA chain is not valid ... EXPIRED` | Replace the CA first (docs/PKI.md section 5). |
| `login failed` / `needs the 'factory' role` | Wrong password, a non-factory account, or the 15-minute token ran out. Run again. |
| `the certificate IS registered ... could not be finalised` | Very rare. The signed file is kept as `.pending`. Do not delete it, ask for help. |

## Production

Not yet. The production issuing CAs do not exist until the key ceremony (plan 5.5), and production signing belongs on the provisioning station (plan 5.1). The tool already asks you to type `PRODUCTION` for that environment.

## Signing renewals in a batch (step 1.10)

Boards that need a new operating certificate leave a request on the server. Sign all of them with
`tools/provision/issue_pending.py`, see `docs/RENEWAL.md`. This is separate from issuing a board's first
certificates (`issue_cert.py` above).
