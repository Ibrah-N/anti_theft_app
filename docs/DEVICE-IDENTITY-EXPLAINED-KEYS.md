# Device identity in pictures

A plain-words guide to how a vigilX board proves who it is: how the certificates are **created**,
**used** and **renewed**. No cryptography knowledge needed.

Details and commands live in `docs/PKI.md` (the CAs), `docs/PROVISIONING.md` (the issuing tool),
`docs/FACTORY-API.md` (the server side) and `docs/BROKER.md` (the MQTT broker). Diagrams use
Mermaid: GitHub draws them automatically.

**Status:** steps 1.1 to 1.5 are built and tested on staging. Steps marked *(planned)* are not
built yet: revocation 1.6, backend checks 1.7, enrollment endpoint 1.8, simulator 1.9, renewal 1.10.

---

## 1. The idea: a passport office

| Real world | vigilX |
|---|---|
| A person | A board (the box in the car) |
| The person's secret signature, which never leaves them | The board's **private key**, made inside its chip |
| An application form: "here is a sample of my signature, my name is ..." | The **CSR** (certificate request): the public half of the key plus the board's name |
| The passport office stamping the form | A **CA** (certificate authority) signing the request |
| The stamped passport | The **certificate** |
| The government's master stamp, locked in a vault | The **Root CA**, kept offline |
| The border guard checking the stamp | The **broker** (Mosquitto) checking the certificate |

Two facts to remember:

1. **A certificate is not secret.** It is an ID card anyone may read. It is useless without the
   private key, which only the board has.
2. **Only keys and passphrases are secret.** They never go in git, chat or email.

---

## 2. Two separate trees

We run **two separate trees** of authority, in each environment (staging and production):

```mermaid
flowchart TD
    subgraph OPT["OPERATING TREE: the daily ID"]
        OR["Operating Root CA<br/>20 years, OFFLINE"] --> OC["Operating CA G1<br/>5 years"]
        OC --> OPER["Operating certificate<br/>1 year<br/>the broker and the device API accept this"]
    end
    subgraph ENT["ENROLLMENT TREE: the 'birth' ID"]
        ER["Enrollment Root CA<br/>20 years, OFFLINE"] --> EC["Enrollment CA G1<br/>10 years"]
        EC --> BIRTH["Birth certificate<br/>5 years<br/>only the enrollment endpoint accepts this"]
    end
```

| | Birth certificate | Operating certificate |
|---|---|---|
| Used for | Asking for a new operating certificate, nothing else | Connecting to the broker every day |
| Lives | 5 years | 1 year |
| Signed by | Enrollment CA | Operating CA |
| Accepted by | Enrollment endpoint (step 1.8) | Broker and device API |

**Why two trees and not one?** We tested it with a real Mosquitto broker. A broker can only trust a
*whole tree down from a root*, so with a single root it also accepted the birth certificate, which
must never connect. With two roots the broker is given only the operating tree's file and the birth
certificate simply does not exist for it. This is the same mechanism that keeps staging and
production apart: separate trees, not a rule somebody has to remember.

**Why a birth certificate at all?** A car can sit parked for months. Its daily certificate expires
and the broker refuses it. The board then uses its birth certificate to quietly ask for a new daily
one. Without it, every such car would need a service visit.

---

## 3. Where everything lives

```mermaid
flowchart LR
    subgraph MAC["Your Mac now, the provisioning station for production later"]
        KEYS["CA private keys: 4 files<br/>SECRET. Passphrases in your password manager"]
        CERTS["CA certificates and issued device certificates<br/>public"]
        TOOL["issue_cert.py"]
    end
    subgraph BOARD["The board"]
        CHIP["Board private keys: birth and operating<br/>SECRET. They never leave the chip"]
    end
    subgraph SERVER["The server on AWS"]
        API["Factory API"]
        DB[("Database<br/>boards and certificate fingerprints")]
        BRK["Broker<br/>holds operating-trust.pem, public only"]
    end

    CHIP -- "CSR: public half only" --> TOOL
    KEYS -. "signs, in memory only" .-> TOOL
    TOOL -- "fingerprint over HTTPS" --> API
    API --> DB
    TOOL -- "certificate file" --> CERTS
    CERTS -- "installed on" --> CHIP
    CERTS -. "operating-trust.pem copied once" .-> BRK
```

| What | Where | Secret? |
|---|---|---|
| Four CA **keys** (`*.key`) | `~/vigilx-pki/staging/` on your Mac (production: offline, at the ceremony) | **Yes** |
| CA certificates (`*.crt`) and trust files (`*-trust.pem`) | same folder | No |
| Issued device certificates (`*.pem`) | `~/vigilx-pki/staging/issued/` | No |
| Board private keys | inside the board's chip | **Yes** |
| Certificate **fingerprints** | the server's database | No |
| `operating-trust.pem` | the broker, in `/etc/mosquitto-staging/` | No |
| **Any CA key on the server** | **never** | n/a |

If the server were hacked, the attacker would still not be able to make a certificate.

---

## 4. Part 1: setting up the CAs (once per environment)

This is the "ceremony". On staging it is practice. On production it is done offline, with two
people, and the tool makes you type `PRODUCTION`.

```mermaid
flowchart TD
    A["1. Create Operating Root CA<br/>new passphrase #1"] --> B["2. Create Operating CA G1<br/>needs passphrase #1, makes passphrase #2"]
    C["3. Create Enrollment Root CA<br/>new passphrase #3"] --> D["4. Create Enrollment CA G1<br/>needs passphrase #3, makes passphrase #4"]
    B --> E["5. verify_chain.py<br/>must say CHAIN OK"]
    D --> E
    E --> F["6. make_trust_bundle.py<br/>writes operating-trust.pem"]
    F --> G["7. Copy operating-trust.pem to the broker<br/>public file, safe to copy"]
    E --> H["8. Back up the 4 key files in 2 places<br/>and write down the 4 fingerprints"]
```

The commands, from the repo folder:

```bash
python tools/pki/create_root_ca.py --env staging --tree operating
python tools/pki/create_issuing_ca.py --env staging --purpose operating
python tools/pki/create_root_ca.py --env staging --tree enrollment
python tools/pki/create_issuing_ca.py --env staging --purpose enrollment
python tools/pki/verify_chain.py --root ~/vigilx-pki/staging/root-operating-ca.crt --issuing ~/vigilx-pki/staging/operating-ca-g1.crt
python tools/pki/make_trust_bundle.py --env staging --tree operating
```

What the tools do for you: each asks for a passphrase of at least 16 characters, typed hidden, and
refuses to overwrite a file or write inside a git folder. Each CA refuses to sign for the other
environment, and an enrollment CA refuses to hang under the operating root.

**Four passphrases, four different ones.** Name each in your password manager for what it opens:
Operating Root, Operating CA, Enrollment Root, Enrollment CA. A lost passphrase cannot be recovered.

Check your files any time with `ls ~/vigilx-pki/staging` (CA files) and `ls ~/vigilx-pki/staging/issued` (boards).

---

## 5. Part 2: making a board's certificates (the factory)

What happens when you run `issue_cert.py` for one certificate:

```mermaid
sequenceDiagram
    autonumber
    participant B as Board chip
    participant T as Tool on your Mac
    participant K as CA key file
    participant S as Server factory API

    B->>T: CSR: public key plus the name STG-900003
    T->>T: Is the CSR exactly what we accept?
    T->>T: Are the CA files right: environment, kind, not expired?
    T->>S: Which environment are you?
    S-->>T: staging, must match or STOP
    T->>S: Log in as the factory account
    T->>S: Does this board exist, is it still being manufactured, any live certificate of this kind?
    S-->>T: yes, yes, no
    T->>K: Open with the CA passphrase
    K-->>T: CA key, in memory only
    T->>T: Sign the certificate and write it as a .pending file
    T->>S: Register the fingerprint
    alt server accepts
        S-->>T: Registered
        T->>T: Rename .pending to the final .pem
        T-->>B: Certificate file, installed on the board
    else server refuses or is unreachable
        T->>T: Delete the .pending file. Nothing survives
    end
```

**Why register before the file becomes real?** The broker trusts anything our Operating CA signed
unless it is revoked. A certificate the server does not know about would be a hole. So the file
only becomes real after the server has recorded it.

The two passwords the tool asks for are different things:

| Prompt | What it is | Where it comes from |
|---|---|---|
| `Factory account password:` | Your login to the server's factory API | Set with `manage_users create --role factory` |
| `Enrollment CA passphrase:` or `Operating CA passphrase:` | Unlocks one CA key file | Set when that CA was created |

Mix-ups are normal and harmless: the tool stops before signing anything.

What the tool refuses (all on purpose): a request with a bad signature, a key that is not
ECDSA P-256, a name that is not exactly `CN=<serial>`, a request asking for extras such as CA powers,
the wrong CA for the kind, a CA or a server of another environment, an expired CA, a board that does
not exist or is no longer being manufactured, a second live certificate of the same kind, overwriting
a file, writing inside a git folder, a non-factory login, and `http://` addresses.

---

## 6. Part 3: how the broker uses them (step 1.5, live on staging)

The staging broker has three doors:

```mermaid
flowchart LR
    BE["Backend<br/>on the same server"] -->|"password, loopback only<br/>port 1884"| D1["Door 1<br/>sees sg/# everywhere"]
    OLD["Prototype boards<br/>shared password"] -->|"TLS plus password<br/>port 8884"| D2["Door 2: legacy<br/>stays until boards migrate"]
    NEW["Real boards<br/>operating certificate"] -->|"TLS plus certificate<br/>port 8894"| D3["Door 3: certificates<br/>sees only sg/their-serial/#"]
```

On door 3 the broker does four things on its own:

1. It checks the certificate leads back to the **operating root**. A birth certificate does not, so it is refused.
2. It takes the board's name from the certificate (`CN=STG-900003`) and uses it as the username.
3. It lets that board read and write only `sg/STG-900003/#`. Another board's topics are invisible.
4. It refuses anyone offering no certificate on that port, including the old shared password.

We tested all of this on staging with a fake board: own topic works, another board's topic does
not, birth certificate refused, shared password refused.

---

## 7. Part 4: renewing, and what happens on expiry *(planned, step 1.10)*

**Normal case: the board renews before the certificate expires.**

```mermaid
sequenceDiagram
    autonumber
    participant B as Board
    participant S as Server
    Note over B: About 60 days before expiry, at a random time
    B->>B: Make a NEW operating key inside the chip
    B->>S: New CSR, sent over the still-valid operating certificate
    S->>S: Check the board is active and the old certificate is not revoked
    S-->>B: New operating certificate
    B->>B: Switch to the new one and confirm
    B->>S: Reconnect with the new certificate
    Note over S: Old certificate is retired after the switch
```

**The car sat parked and the operating certificate has already expired.**

```mermaid
sequenceDiagram
    autonumber
    participant B as Board
    participant E as Enrollment endpoint, device.domain
    participant M as Broker
    B->>M: Connect with expired operating certificate
    M-->>B: Refused
    B->>B: Make a NEW operating key and CSR
    B->>E: HTTPS, presents the BIRTH certificate plus the CSR
    E->>E: Birth certificate valid? Board active and not stolen?
    E-->>B: New operating certificate
    B->>M: Connect with the new certificate
    M-->>B: Accepted
```

The enrollment endpoint trusts **only the enrollment tree**, the broker **only the operating tree**.
Each door needs its own ID, so a stolen daily certificate cannot be used to obtain new certificates.

**The birth certificate also ages.** About 12 months before its 5 years end, the board gets a new
birth **certificate** for the **same key**. The birth key never changes. If a board sits switched off
past the end of its birth certificate, it may need a service visit unless we allow a short grace
period. That decision is made in step 1.10.

**Stolen or suspect board:** its certificates are revoked (step 1.6) and the enrollment endpoint
refuses it. A revoked board that wants to re-enroll needs the owner's approval in the app.

---

## 8. Part 5: replacing a CA before it expires

A certificate never outlives its issuer, so the issuer is replaced early. Calendar reminders:

| CA | Lifetime | Replace by | Reminder |
|---|---|---|---|
| Both roots | 20 years | year 15 | year 14 |
| Enrollment CA | 10 years | year 5 | year 4 |
| Operating CA | 5 years | year 3 | year 2 |

```mermaid
flowchart LR
    G1["Operating CA G1<br/>still signing"] --> MAKE["Create G2:<br/>create_issuing_ca.py --generation 2"]
    MAKE --> BUNDLE["Rebuild operating-trust.pem<br/>now holds G1 and G2"]
    BUNDLE --> COPY["Put it on the broker<br/>both generations are trusted"]
    COPY --> SIGN["New certificates are signed by G2<br/>old boards keep working on G1"]
    SIGN --> END["As boards renew, G1 disappears naturally"]
```

The order matters: the broker must trust G2 **before** any certificate signed by G2 appears.

---

## 9. A board's life

```mermaid
stateDiagram-v2
    [*] --> manufactured: factory registers the board
    manufactured --> manufactured: certificates issued
    manufactured --> unclaimed: released, needs BOTH certificates
    manufactured --> retired: failed test, certificates revoked
    unclaimed --> retired: recalled
    unclaimed --> active: a customer claims it, Phase 2 planned
    active --> stolen: owner reports it, planned
    stolen --> active: recovered, planned
    retired --> [*]
```

---

## 10. What comes next

```mermaid
flowchart LR
    S5["1.5 Broker checks certificates<br/>DONE on staging"] --> S6["1.6 Revocation<br/>block a board within about a minute"]
    S5 --> S7["1.7 Backend checks board status"]
    S5 --> S8["1.8 Device HTTP API and enrollment endpoint"]
    S8 --> S9["1.9 Simulator as a real board"]
    S9 --> S10["1.10 Renewal and re-enrollment"]
```

---

## 11. Cheat sheet: the commands, in the order you use them

| Goal | Command, run from the repo folder |
|---|---|
| Create the four CAs | the four `create_*` commands in section 4 |
| Check the chain | `python tools/pki/verify_chain.py --root ... --issuing ...` |
| Make the broker's trust file | `python tools/pki/make_trust_bundle.py --env staging --tree operating` |
| Register a board | factory API, `POST /api/factory/devices` (`docs/FACTORY-API.md`) |
| Issue a certificate | `python3 tools/provision/issue_cert.py --env staging --purpose birth\|operating --csr FILE --api https://vigilx-staging.duckdns.org --email FACTORY_EMAIL` |
| Check a certificate | `openssl verify -purpose sslclient -CAfile root-operating-ca.crt -untrusted operating-ca-g1.crt issued/STG-xxxxxx-operating.pem` |
| Test a passphrase | `openssl pkey -in ~/vigilx-pki/staging/<name>.key -noout` |
| Test the broker door | `mosquitto_pub ... -p 8894 --cafile /etc/ssl/cert.pem --cert X-operating.pem --key operating.key` (`docs/BROKER.md`) |

---

## 12. Common mix-ups

| Symptom | Cause | Fix |
|---|---|---|
| `wrong passphrase, or not a private key` | Typed another CA's passphrase | Test with `openssl pkey`, try the entry for that CA |
| Factory login `401` then `429` | Wrong password, then the login throttle (3 tries per 15 minutes for privileged accounts) | Wait, or create a new factory account |
| `read: -p: no coprocess` | A bash `read -rsp` was run in zsh (Mac) | In zsh: `read -rs "PW?Prompt: "` |
| `mosquitto_pub: connection was lost` on port 8894 | The broker refused the TLS handshake: wrong, expired or unknown-tree certificate | Expected for a birth certificate |
| Hangs on port 8894 | AWS security group lacks TCP 8894 | Open it |

---

## 13. Glossary

| Word | Meaning |
|---|---|
| **Private key** | The secret. Proves "this really is me". Never shared. |
| **Public key** | The matching half that can be shared. It checks what the private key signed. |
| **CSR** | Certificate request: a public key plus a name, signed by the private key. |
| **Certificate** | A public key plus a name, stamped by a CA. An ID card. |
| **CA** | Certificate authority: the one that stamps certificates. |
| **Root CA** | The top of a tree. Offline. Signs only the issuing CA below it. |
| **Issuing CA** | The CA that signs device certificates. |
| **Trust file** | A public file listing the root and issuing CAs a server accepts. |
| **Fingerprint** | A short ID number (SHA-256) of a certificate. How we find one in the database. |
| **Revoke** | Cancel a certificate before it expires. |
| **mTLS** | Both sides show a certificate when connecting: the board proves itself to the broker and the broker to the board. |
| **Passphrase** | The password that unlocks an encrypted key file. Lost passphrase = lost key. |
