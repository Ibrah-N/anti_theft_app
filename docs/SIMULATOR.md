# The simulator is a real board now (step 1.9)

`backend/simulator.py` (with `backend/event_recorder.py`) pretends to be a vehicle's ESP32 board and
camera. Until step 1.9 it logged in with a shared password and a shared key. Both are gone. It now
behaves like the real firmware will: it proves who it is with its **certificate**, and it talks to
**staging only**.

## 1. In plain words

A real board has two things on its chip: a certificate (its ID card, public) and a private key (the
secret that proves the card is really its own, never leaves the chip). The simulator needs exactly
those two files in one folder. With them it:

* connects to the broker's certificate door (port 8894) with no username and no password;
* sends camera clips to nginx's board door (port 8444) with the same certificate;
* takes its name from the certificate. The board `STG-900005` cannot pretend to be another board.

Everything else the server checks about a real board (is it stolen, is the certificate revoked,
is it allowed) applies to the simulator too, because to the server it is a real board.

## 2. The board folder

| File | What |
|---|---|
| `operating.pem` | the operating certificate, followed by its CA (the file `issue_cert.py` wrote) |
| `operating.key` | the private key made with the request |
| `birth.pem`, `birth.key`, `operating.csr` | only for `--enroll` (asking for an operating certificate) |

Set the folder up (test boards only; real boards make their key on the chip):
```bash
B=~/vigilx-test-board5
cp ~/vigilx-pki/staging/issued/STG-900005-operating.pem $B/operating.pem
cp ~/vigilx-pki/staging/issued/STG-900005-birth.pem $B/birth.pem
chmod 600 $B/*.key
```
(`operating.key` and `birth.key` are already in the folder from when the requests were made.)

## 3. Check the folder, then run

```bash
cd backend
python3 board_credentials.py check --board ~/vigilx-test-board5
```
It prints `OK: board STG-900005, certificate valid until ...` or says exactly what is wrong (wrong
file, key does not match, expired ...).

Install the simulator's libraries once (they are separate from the backend's):
```bash
python3 -m venv ~/vigilx-sim-venv && source ~/vigilx-sim-venv/bin/activate
pip install -r simulator_requirements.txt
```
Run it:
```bash
python3 simulator.py --board ~/vigilx-test-board5
```
(or set `VIGILX_BOARD_DIR`). Type `e` + Enter in its terminal to start an event clip.

## 4. What the simulator refuses

| Situation | Result |
|---|---|
| no board folder / wrong files / key does not match / certificate expired | does not start, says why |
| `MQTT_HOST` or `BACKEND_URL` is anything but `vigilx-staging.duckdns.org` (or this computer) | does not start. Production is for real boards only |
| the board is stolen, retired, or its certificate revoked | the broker refuses it, the backend ignores it |
| the board is not attached to a vehicle | uploads answer `409 not attached`; attach it first (below) |

## 5. Attach the board to a vehicle and watch live data

A user attaches a vehicle to a released board with the app (or `POST /api/vehicle/register` with
`device_id: "STG-900005"`). Until the claim flow arrives (plan step 2.5) anybody who knows the serial of
a released board can do that, so only release test boards you control.

## 6. Asking for an operating certificate (`--enroll`)

```bash
python3 board_credentials.py enroll --board ~/vigilx-test-board5
```
It shows the **birth** certificate to port 8445 and sends `operating.csr`. Answer: `STATUS 200 ...
"status": "pending"`. The factory sees it with `GET /api/factory/enrollments`. Nothing is signed by
the server.

**Renewing (step 1.10).** `renew` makes a NEW key and asks for a new certificate (with the operating
certificate in its last 60 days, or with the birth certificate if it has expired); `collect` installs
the answer once the factory has signed it. The full walk-through is `docs/RENEWAL.md`.

```bash
python3 board_credentials.py renew   --board ~/vigilx-test-board5
python3 board_credentials.py collect --board ~/vigilx-test-board5
```

## 7. Settings (all optional)

| Setting | Default |
|---|---|
| `MQTT_HOST` | `vigilx-staging.duckdns.org` |
| `MQTT_PORT` | `8894` |
| `BACKEND_URL` | `https://<MQTT_HOST>:8444` |
| `VIGILX_BOARD_DIR` | the folder, if `--board` is not given |
| `VIGILX_SERVER_CA` | a file of trusted server certificates (only for a server without a public certificate) |
| `TURN_SECRET`, `TURN_HOST` | for video relay. **Staging's own** TURN secret only (see `docs/STAGING.md`). A real board will get relay credentials from the backend in a later step |
| `CAMERA_SOURCE`, `EVENT_*`, `SD_DIR` | as before |

The simulator's `.env` needs **no** MQTT password, no device key and no production secret. If an old
`.env` still holds any, delete those lines. Rotate any production secret that sat in a laptop `.env`
once the production rebuild happens.

## 8. Files and tests

| File | What |
|---|---|
| `backend/board_credentials.py` | loads and checks the folder, staging-only rule, MQTT/HTTPS setup, `enroll` |
| `backend/simulator.py`, `backend/event_recorder.py` | use it |
| `tests/test_board_credentials.py` | the folder checks and the staging-only rule |
| `tests/test_simulator_wiring.py` | the simulator starts as the certificate's board, with no password |
| `tests/test_mqtt_mtls.py`, `tests/test_device_nginx.py` | the same connection code against a real Mosquitto and a real nginx |

## 9. Troubleshooting

| Message | Meaning |
|---|---|
| `Cannot start: ... does not belong to ...` | the key is not the one made with this certificate's request |
| `... expired on ...` | the operating certificate ran out; renewal is step 1.10 |
| `not issued by the AGIES Operating CA` | the birth certificate was saved as `operating.pem` |
| `not our staging server` | a setting points somewhere other than staging |
| MQTT: connection refused | the board is not on the broker's list (not `unclaimed`/`active`, revoked, or the list has not refreshed yet, wait 15 s) |
| `REFUSED ... timed out` | ports 8444 / 8445 are not open in the AWS security group |
