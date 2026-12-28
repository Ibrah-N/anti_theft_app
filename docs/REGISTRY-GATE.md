# The backend only listens to registered boards (step 1.7)

The broker already keeps stolen, retired and revoked boards out (`docs/REVOCATION.md`,
`docs/REVOCATION-CRL.md`). Step 1.7 adds the third check, inside the backend, and removes the last
way in that skipped the certificate: the old shared-password door for prototype boards.

## 1. In plain words

Think of the nightclub again. The doorman (the broker) checks ID cards. This step adds a **manager
inside the club** who checks the guest register before he reads any note a guest hands him. Even if a
guest slipped past the doorman, or was thrown out a second ago, the manager ignores them.

Two things changed:

1. **The old side door is gone.** Before, prototype boards could come in with one shared password on
   port 8884 (staging) or 8883 (production). That door is removed from the broker files in the repo.
   Every board must now have a certificate. Nothing is kept for old prototypes.
2. **The backend checks every board** for each message it receives and each command it sends.

## 2. The rule

A board is **allowed** only if all three are true:

| # | Check | Where it comes from |
|---|---|---|
| 1 | The board is in the registry (`devices` table) | the factory registered it |
| 2 | Its status is `unclaimed` or `active` | not `manufactured`, `stolen` or `retired` |
| 3 | It has an operating certificate that is not revoked and not expired | the registry's `device_certificates` |

There is no exception. A board that is not in the registry gets nothing. The broker's guest list
(`tools/revocation/acl_sync.py`) uses the same rule written as SQL, and a test requires the two to
agree on every combination of status and certificate.

## 3. What the backend does with it

| Situation | Result |
|---|---|
| A message arrives from an **allowed** board | processed as before |
| A message arrives from a **blocked or unknown** board | dropped at once: no database write, no app update, no push. One log line per board per minute |
| The app sends a command (engine, fuel, lock, mirror, start, AC, arm, camera, WebRTC, GPS request) to a **blocked** board | nothing is sent. The app gets `409 {"detail": "This device is not available"}` |
| A user tries to attach a vehicle (`POST /api/vehicle/register`) to a board that is not allowed | `404 Unknown device`, the same answer as for a made-up id. No registry row is created. (Before, any typed id created a registry row with no certificate) |

Attaching a vehicle to a board is still done by typing its serial. Proving ownership with the claim
code arrives with the claim flow (plan step 2.5).

## 4. Speed and safety

* **Memory:** each board's answer is remembered for **15 seconds**, so thousands of boards do not
  hammer the database. The memory is capped at 50,000 entries.
* **Instant effect for your own actions:** when an administrator blocks a board, retires it or revokes
  its certificate, or the factory releases a board or registers a certificate, the backend forgets that
  board's answer at once. (This works because there is exactly one backend process. Never run two.)
* **If the database cannot answer:** the last answer keeps being used for up to 60 seconds, then the
  answer becomes **no**. When in doubt, refuse.
* **Hostile ids:** the board's name comes from the network. It is shortened before it is logged, so a
  crafted name cannot fill or fake log lines.

## 5. What this means for existing boards and tools

* **Prototype boards that used the shared password stop working** once the staging broker config is
  updated (and at the production release). To bring one back it needs a registry entry and
  certificates, the same as any new board (`docs/PROVISIONING.md`).
* **`backend/simulator.py`** still uses the old shared password and port, so it no longer connects.
  Step 1.9 replaces it with a simulator that behaves as a real device, with certificates.
* **The deploy smoke test** no longer registers a vehicle (it cannot invent a board). It checks that a
  made-up board is refused and that nothing is left behind.
* **Production** is not touched until its release. Its runbooks (`docs/server-setup.md`,
  `docs/NEW-SERVER-SETUP.md`) describe the old design and carry a note saying so.

## 6. Files

| File | What |
|---|---|
| `backend/app/services/board_gate.py` | the rule, the memory, `BoardNotAllowed` |
| `backend/app/services/mqtt_handlers.py` | checks the board before handling any message |
| `backend/app/services/mqtt_service.py` | every command goes through one `_send` that checks first |
| `backend/app/routes/vehicle.py` | attaching a vehicle needs an allowed board |
| `backend/app/main.py` | turns a refused command into `409` |
| `backend/tests/test_board_gate.py` | the tests, including the broker-agreement test |

## 7. Rolling back

The code change is one revert of this step's pull request. To bring back the old shared-password
door on staging temporarily, restore `/root/mosquitto-staging.conf.before-1.7` (made during the
rollout) and restart `mosquitto-staging`. That only restores the door; the backend still ignores
boards that are not in the registry.

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| A good board's messages are ignored | It is not allowed: check `GET /api/admin/devices/<serial>` for status and certificates | Release it, issue or fix its certificate |
| Log says `Blocked a 'gps' message from 'X': not in the registry` | A board or old prototype with no registry row | Register it in the factory, or turn it off |
| Log says `registry unavailable` | The database could not be reached for more than 60 s | Fix the database; boards resume within 15 s |
| App gets 409 `This device is not available` | The board is blocked, retired or has no live certificate | Same as above |
| A vehicle cannot be registered: 404 | The serial is not a released board | The factory must register and release it first |
