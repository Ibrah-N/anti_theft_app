# Device identity in pictures

A plain-words guide to how a vigilX board proves who it is. No cryptography knowledge needed.
Details and commands live in `docs/PKI.md` (the CAs), `docs/FACTORY-API.md` (the server side) and
`docs/PROVISIONING.md` (the tool). Diagrams use Mermaid: GitHub draws them automatically.

**Status:** steps 1.1 to 1.4 are built. Steps marked *(planned)* are not built yet.

---

## 1. The idea: a passport office

| Real world | vigilX |
|---|---|
| A person | A board (the box in the car) |
| The person's secret signature, which never leaves them | The board's **private key**, kept inside its chip |
| An application form: "here is my signature sample, my name is ..." | The **CSR** (certificate request): the public half of the key plus the board's name |
| The passport office stamping the form | A **CA** (certificate authority) signing the request |
| The stamped passport | The **certificate** |
| The government's master stamp, locked in a vault | The **Root CA**, offline |
| The border guard checking the stamp | The **broker** (Mosquitto) checking the certificate *(planned, step 1.5)* |

Two facts to remember:

1. **A certificate is not secret.** It is an ID card anyone may read. It is useless without the private key, which only the board has.
2. **Only keys and passphrases are secret.** They never go in git, chat or email.

---

## 2. The chain of trust

Trust flows downward. The broker will trust only certificates that lead back to our Root.

```mermaid
flowchart TD
    ROOT["Root CA - 20 years<br/>OFFLINE, signs only the two CAs below"]
    ENR["Enrollment CA - 10 years<br/>signs BIRTH certificates"]
    OPE["Operating CA - 5 years<br/>signs OPERATING certificates"]
    BIRTH["Birth certificate - 5 years<br/>can only ask for a new operating certificate"]
    OPER["Operating certificate - 1 year<br/>what the broker accepts every day"]

    ROOT --> ENR
    ROOT --> OPE
    ENR --> BIRTH
    OPE --> OPER
```

Why two kinds of board certificate? If a car sits parked for months, its daily certificate
expires and the broker would refuse it. The board then uses its **birth certificate** to quietly
ask for a new daily one. Without a birth certificate, every such car would need a service visit.

Staging and production have **completely separate** chains. A staging CA can never sign for
production, and the tool refuses to try.

---

## 3. Where everything lives

```mermaid
flowchart LR
    subgraph MAC["Your Mac (staging) / the provisioning station (production, later)"]
        KEYS["CA private keys<br/>root, enrollment, operating<br/>SECRET - passphrases in your password manager"]
        CERTS["CA certificates and issued certificates<br/>public"]
        TOOL["issue_cert.py<br/>the tool"]
    end
    subgraph BOARD["The board"]
        CHIP["Board private key<br/>SECRET - never leaves the chip"]
    end
    subgraph SERVER["The server (AWS)"]
        API["Factory API"]
        DB[("Database:<br/>board list + certificate fingerprints")]
    end

    CHIP -- "CSR (public half only)" --> TOOL
    KEYS -. "signs, in memory only" .-> TOOL
    TOOL -- "fingerprint over HTTPS" --> API
    API --> DB
    TOOL -- "certificate file" --> CERTS
    CERTS -- "installed onto" --> CHIP
```

| What | Where | Secret? |
|---|---|---|
| Root, Enrollment, Operating **CA keys** | `~/vigilx-pki/staging/*.key` on your Mac | **Yes** |
| CA certificates (`*.crt`) | same folder | No |
| Issued device certificates (`*.pem`) | `~/vigilx-pki/staging/issued/` | No |
| Board private key | inside the board's chip | **Yes** |
| Certificate **fingerprints** (short ID numbers) | the staging database | No |
| CA keys on the server | **never** | n/a |

The server never holds a CA key. If the server were hacked, the attacker still could not make a certificate.

---

## 4. The factory flow, step by step

What happens when you run `issue_cert.py` for one certificate:

```mermaid
sequenceDiagram
    autonumber
    participant B as Board (chip)
    participant T as Tool (your Mac)
    participant K as CA key file
    participant S as Server (factory API)

    B->>T: CSR (public key + name STG-900002)
    T->>T: Check the CSR is exactly what we accept
    T->>T: Check the CA files (right environment, right kind, not expired)
    T->>S: Which environment are you?
    S-->>T: staging (must match, else STOP)
    T->>S: Log in as the factory account
    T->>S: Does STG-900002 exist, is it still being manufactured, any live certificate of this kind?
    S-->>T: Yes, yes, no
    T->>K: Open with the CA passphrase
    K-->>T: CA key (in memory only)
    T->>T: Sign the certificate, write it as a .pending file
    T->>S: Register the fingerprint
    alt server accepts
        S-->>T: Registered
        T->>T: Rename .pending to the final .pem file
        T-->>B: Certificate file (installed onto the board)
    else server refuses or is unreachable
        T->>T: DELETE the .pending file, nothing survives
    end
```

### Why register before writing the file

The broker will trust **anything** our Operating CA signed, unless it is revoked. A certificate
that exists but that the server does not know about would be a hole. So the file only becomes real
after the server has recorded it.

```mermaid
flowchart LR
    A["Sign in memory"] --> B[".pending file"] --> C{"Server registers<br/>the fingerprint?"}
    C -- "yes" --> D["Final .pem file<br/>certificate exists"]
    C -- "no" --> E["Pending file deleted<br/>nothing exists"]
```

---

## 5. What the tool refuses

| It refuses | Because |
|---|---|
| A request with a bad signature | The sender does not hold the key |
| A key that is not ECDSA P-256, or a request not signed with SHA-256 | Only what our chips support |
| A name that is not exactly `CN=<serial>` in the right format | No hidden extra identities |
| A request asking for extras (CA powers, alternative names) | We build the certificate ourselves and copy only the public key and the serial |
| The wrong CA for the kind | Birth must come from the Enrollment CA, operating from the Operating CA |
| A CA from another environment, or a server of another environment | Staging and production never mix |
| An expired or broken CA chain | It would make certificates nobody can trust |
| A board that does not exist or is no longer being manufactured | Certificates are only made at the factory |
| A second live certificate of the same kind | Renewal is a separate, later step (1.10) |
| Overwriting a file, or writing inside a git repository | Never lose or leak a file |
| A non-factory login, or `http://` addresses | Only the factory role may issue, and passwords are never sent unencrypted |

---

## 6. A board's life

```mermaid
stateDiagram-v2
    [*] --> manufactured: factory registers the board (1.3)
    manufactured --> manufactured: certificates issued (1.4)
    manufactured --> unclaimed: released, needs BOTH certificates
    manufactured --> retired: failed test, certificates revoked
    unclaimed --> retired: recalled
    unclaimed --> active: a customer claims it (Phase 2, planned)
    active --> stolen: owner reports it (planned)
    stolen --> active: recovered (planned)
    retired --> [*]
```

And a certificate's life (renewal and revocation are *planned*, steps 1.6 and 1.10):

```mermaid
flowchart LR
    I["Issued<br/>1.4"] --> L["Live: broker accepts it"]
    L --> R["Renewed automatically<br/>about 60 days before expiry<br/>1.10 planned"]
    L --> X["Revoked<br/>stolen or compromised<br/>1.6 planned"]
    L --> E["Expired: board falls back to its birth certificate<br/>1.10 planned"]
```

---

## 7. What comes next

```mermaid
flowchart LR
    S1["1.4 Issue certificates<br/>DONE"] --> S5["1.5 Broker checks certificates<br/>one login per board"]
    S5 --> S6["1.6 Revocation<br/>block a board within about a minute"]
    S5 --> S7["1.7 Backend checks board status"]
    S5 --> S8["1.8 Device HTTP API with certificates"]
    S8 --> S9["1.9 Simulator as a real board"]
    S9 --> S10["1.10 Renewal and re-enrollment"]
```

Today nothing in the running system uses these certificates yet. Step 1.5 is the moment the
broker starts requiring them.

---

## 8. Quick test recap

Full commands: `docs/PROVISIONING.md`. In short:

1. Make a fake board's key and CSR with `openssl`.
2. Register the board through the factory API.
3. Run `issue_cert.py --purpose birth`, then `--purpose operating`. It asks for the factory password and the CA passphrase.
4. `openssl verify` each certificate against the root.
5. Ask the server which certificates it recorded, then release the board.

---

## 9. Glossary

| Word | Meaning |
|---|---|
| **Private key** | The secret. Proves "this really is me". Never shared. |
| **Public key** | The matching half that can be shared. It checks what the private key signed. |
| **CSR** | Certificate request: a public key plus a name, signed by the private key. |
| **Certificate** | A public key plus a name, stamped by a CA. An ID card. |
| **CA** | Certificate authority: the one that stamps certificates. |
| **Fingerprint** | A short ID number (SHA-256) of a certificate. How we find one in the database. |
| **Revoke** | Cancel a certificate before it expires. |
| **mTLS** | Both sides show a certificate when connecting: the board proves itself to the broker, and the broker to the board. |
| **Passphrase** | The password that unlocks an encrypted key file. Lost passphrase = lost key. |
