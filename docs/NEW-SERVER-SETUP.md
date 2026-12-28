# vigilX: Build a new production server from scratch (and move to it)

> **Old design.** This runbook builds the broker with a shared device password on port 8883. That door is **removed** from staging (step 1.7) and from the production template (`deploy/production/mosquitto-vigilx.conf`). The production rebuild will use the certificate door only (`docs/BROKER.md`, plan items 5.5 and 5.6). Read this file as a record of how production works **today**.

> Use this when you move vigilX to a **new machine or a new provider** with a different size. It
> reflects the system as it is after Phase 0 (hash-locked packages, `ENVIRONMENT`, startup checks,
> Sentry). `docs/server-setup.md` is the history of the first AWS build; this file is the one to
> follow for a rebuild. **It contains no real secrets**, only placeholders like `<DB_PASSWORD>`.

Who this is for: you, doing it alone, months from now. Every step says what it does and how to
check it. Work top to bottom and do not skip a "Check".

---

## 0. The idea in one minute

We **build the new server next to the old one** while customers keep using the old one. We test
the new one with real data. Then we switch the domain name (a few minutes of downtime) and keep the
old server for a week as the undo button.

```
 Old server (serving customers) ──────────────────────────────► keep, then delete
 New server:  build → restore a COPY of the data → test → ── cutover (final data copy + DNS) ──► live
```

Because the domain `vigilx.duckdns.org` stays the same, **no app update and no firmware change is
needed**, as long as the secrets are also reused (section 3).

---

## 1. Decide first (10 minutes)

| Decision | Recommendation | Why |
|---|---|---|
| OS | Ubuntu 24.04 LTS (ARM or x86 both work) | Everything here was tested on it. The locked packages cover both CPU types. |
| Size | **4 GiB RAM / 2 vCPU / 40 GiB SSD** as a start for thousands of users | The current 2 GiB box runs with about 1.1 to 1.3 GB free while holding production **and** staging. Postgres, the app and Mosquitto grow with users. |
| Network | A **static public IP** and **no cap on outbound traffic**, or a generous one | Video that cannot go direct is relayed through your TURN server: the relay sends and receives the whole stream. Bandwidth, not CPU, is the limit that surprises people. |
| Region | Closest to your users (Pakistan: Mumbai, Singapore, the Gulf) | Lower delay for live video and commands. |
| Who runs the app | A normal user `vigilx`, **not root** (section 9) | If the app is ever attacked, it cannot take over the machine. |
| Staging | Same pattern as `docs/STAGING.md`, built **after** production works | Do not try to do both on day one. |
| Workers | **One** uvicorn worker. Never `--workers 2` | The MQTT client id is fixed. A second copy kicks the first off the broker, in a loop. To scale, make the machine bigger first. |

**Money check before you start:** the old provider's credit/free plan end date (AWS: about May 2027)
is your deadline. Aim to finish a month before it.

---

## 2. What has to be carried over

| Thing | Where it is on the old server | How it moves |
|---|---|---|
| Master secrets (DB password, `SECRET_KEY`, MQTT password, TURN secret) | `/root/vigilx-secrets.env` and your password manager | Reuse the **same** values (section 3) |
| Firebase key | `/root/anti_theft_app/backend/firebase_credentials.json` | Copy the file (private key, never git) |
| Database (users, vehicles, device keys, alerts) | Postgres db `smartguard` | `pg_dump` then `pg_restore` (section 11) |
| Photos and clips | `/var/vigilx-media` | tar copy (section 11) |
| TLS certificate | `/etc/letsencrypt` | Copy it (section 7), or issue a new one |
| DuckDNS token | `/root/duckdns/duck.sh` | Copy the token only |
| Sentry DSN | password manager | Re-enter with nano (never paste it in a one-line command) |

**Why reuse the secrets?** If `SECRET_KEY` changes, every user is logged out. If `MQTT_PASSWORD`
changes, every ESP32 device must be re-flashed. If `TURN_SECRET` changes, the app and the camera
need it too. Reusing them makes the move invisible to customers. Rotate them later, one at a time
(`docs/server-setup.md` section 18), not in the same week as the move.

---

## 3. Move the secrets safely

Do this through your Mac, and delete every copy afterwards. Never paste these files in chat or email.

**Step 1: on the OLD server (root)**, pack the two files:

```bash
( umask 077
  tar czf /tmp/move-secrets.tgz -C /root vigilx-secrets.env \
      -C /root/anti_theft_app/backend firebase_credentials.json
  chown ubuntu /tmp/move-secrets.tgz )
```

The parentheses `( ... )` run in a subshell, so the safe `umask 077` does not stay active in your
terminal afterwards.

**Step 2: on your Mac**, download it, then upload it to the new server (adjust key names and users):

```bash
mkdir -p ~/vigilx-move && cd ~/vigilx-move
scp -i agies_aws.pem ubuntu@vigilx.duckdns.org:/tmp/move-secrets.tgz .
scp -i <NEW_SERVER_KEY> move-secrets.tgz <USER>@<NEW_IP>:/tmp/
```

**Step 3: clean up, but only at the end of section 13**, once everything works:

```bash
rm -P ~/vigilx-move/move-secrets.tgz            # Mac
shred -u /tmp/move-secrets.tgz                  # on BOTH servers
```

---

## 4. Create the machine and open the firewall

Create the VM (Ubuntu 24.04), attach a **static IP**, and add an SSH key. Then open **only** these
ports in the provider's firewall / security group:

| Port | Protocol | Open to | For |
|---|---|---|---|
| 22 | TCP | **only your own IP** | admin |
| 80 | TCP | everyone | certificate renewal and redirect |
| 443 | TCP | everyone | app API and WebSocket |
| 8883 | TCP | everyone | MQTT over TLS (ESP32, simulator) |
| 3478 | TCP and UDP | everyone | TURN / STUN |
| 5349 | TCP | everyone | TURN over TLS |
| 49160 to 49200 | UDP | everyone | TURN relay range |

**Never open:** 1883, 8000, 5432. These stay on the machine itself.

**Check:** SSH in as the provider's default user, then run `sudo -i` (the prompt ends in `#`).
Everything below in sections 5 to 10 is done as root.

---

## 5. Base system

```bash
apt update && apt upgrade -y
timedatectl set-timezone Asia/Karachi
apt install -y git curl dnsutils python3-venv python3-pip \
  postgresql nginx certbot mosquitto mosquitto-clients coturn ffmpeg
```

Swap (a safety net against a memory spike killing the app; useful even with 4 GiB):

```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

**Check:** `free -h` shows Swap 2.0Gi and `systemctl is-active postgresql nginx mosquitto` prints
three `active`.

Note: Ubuntu starts `mosquitto` and `nginx` right away with defaults. That is fine for now; we
configure them in the next sections.

---

## 6. Domain name (DuckDNS) and the secrets file

Do **not** point the real name at the new server yet. Only install the update script, so that it is
ready for cutover day.

```bash
mkdir -p /root/duckdns
cat > /root/duckdns/duck.sh <<'EOF'
#!/bin/bash
curl -s "https://www.duckdns.org/update?domains=vigilx&token=<DUCKDNS_TOKEN>&ip=" -o /root/duckdns/duck.log
EOF
chmod 700 /root/duckdns/duck.sh
```

Put the real token in with `nano /root/duckdns/duck.sh` (replace `<DUCKDNS_TOKEN>`). **Do not run it
and do not add the cron job yet.** Running it now would move the domain to the new server.

Unpack the secrets from section 3:

```bash
mkdir -p /root/move && tar xzf /tmp/move-secrets.tgz -C /root/move
mv /root/move/vigilx-secrets.env /root/vigilx-secrets.env
chmod 600 /root/vigilx-secrets.env
source /root/vigilx-secrets.env
echo ${#DB_PASSWORD} ${#SECRET_KEY} ${#MQTT_PASSWORD} ${#TURN_SECRET}     # 48 64 48 64
```

The Firebase key stays in `/root/move/` for now. In section 9 we move it to its permanent place.

**Check:** the four numbers are `48 64 48 64`.

---

## 7. TLS certificate (the one with a trick)

Let's Encrypt can only issue a certificate for `vigilx.duckdns.org` if the name points at the new
server, which we do not want yet. So we **copy the existing valid certificate** from the old server.
It is the same name, so it works on the new one. This lets you test the whole server before the
switch.

On the **old** server (root):

```bash
tar czpf /tmp/move-letsencrypt.tgz /etc/letsencrypt
chown ubuntu /tmp/move-letsencrypt.tgz
```

Move it to the new server through your Mac exactly like in section 3, then on the **new** server:

```bash
cd / && tar xzpf /tmp/move-letsencrypt.tgz
ls -l /etc/letsencrypt/live/vigilx.duckdns.org/
certbot certificates
```

**Check:** `certbot certificates` shows `vigilx.duckdns.org` with about 30 to 89 days left. The
`p` in `xzpf` keeps the symbolic links certbot needs.

Remove the staging pieces that came along if you are not building staging on this machine yet:

```bash
ls /etc/letsencrypt/live/            # if vigilx-staging.duckdns.org appears:
certbot delete --cert-name vigilx-staging.duckdns.org
```

Now the renewal hooks (certbot needs port 80 for renewal, and Mosquitto and coturn need their own
readable copy of the certificate). Use the repo's hook, which is the up-to-date one:

```bash
git clone https://github.com/Ibrah-N/anti_theft_app.git /root/vigilx-src      # temporary, removed in section 9
install -m 755 /root/vigilx-src/deploy/staging/letsencrypt-deploy-hook.sh \
   /etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh
echo -e '#!/bin/bash\nsystemctl stop nginx'  > /etc/letsencrypt/renewal-hooks/pre/stop-nginx.sh
echo -e '#!/bin/bash\nsystemctl start nginx' > /etc/letsencrypt/renewal-hooks/post/start-nginx.sh
chmod +x /etc/letsencrypt/renewal-hooks/pre/stop-nginx.sh /etc/letsencrypt/renewal-hooks/post/start-nginx.sh
/etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh        # seeds the copies for coturn + Mosquitto
ls /etc/mosquitto/certs /etc/turnserver/certs
```

**Check:** both folders list the `.pem` files. **Important:** `certbot renew --dry-run` only works
**after** cutover (it needs the name to point here). It is step 7 of section 12.

If you ever need a brand-new certificate instead: after the cutover, run
`systemctl stop nginx; certbot certonly --standalone -d vigilx.duckdns.org -m <YOUR_EMAIL> --agree-tos -n; systemctl start nginx`
and then the hook line above.

---

## 8. Database, Mosquitto, coturn

### 8.1 PostgreSQL

```bash
sudo -u postgres psql -c "CREATE USER smartguard WITH PASSWORD '$DB_PASSWORD';"
sudo -u postgres psql -c "CREATE DATABASE smartguard OWNER smartguard;"
psql "postgresql://smartguard:$DB_PASSWORD@localhost/smartguard" -c 'select current_user;'
```

Postgres listens on localhost only by default. Leave it that way. Check with
`ss -lntp | grep 5432` (it must show `127.0.0.1`, not `0.0.0.0`).

### 8.2 Mosquitto (MQTT)

```bash
cat > /etc/mosquitto/conf.d/vigilx.conf <<'EOF'
allow_anonymous false
password_file /etc/mosquitto/passwd

# Plain MQTT: only the backend on this machine uses it
listener 1883 127.0.0.1

# Encrypted MQTT: ESP32 and simulator connect here from the internet
listener 8883
cafile   /etc/mosquitto/certs/chain.pem
certfile /etc/mosquitto/certs/fullchain.pem
keyfile  /etc/mosquitto/certs/privkey.pem
EOF
mosquitto_passwd -c -b /etc/mosquitto/passwd smartguard "$MQTT_PASSWORD"
chown mosquitto:mosquitto /etc/mosquitto/passwd && chmod 600 /etc/mosquitto/passwd
systemctl enable mosquitto && systemctl restart mosquitto
systemctl is-active mosquitto
```

### 8.3 coturn (video relay)

The IP lines depend on **how the provider gives you the public IP**:

- **Public IP is behind NAT** (AWS, Oracle, Google: the machine only sees a private address):
  bind to the private IP and advertise the public one. This is what we run today.
- **Public IP is directly on the machine** (many VPS providers: `hostname -I` shows the public
  address): use that one address everywhere and **delete the `external-ip` line**.

```bash
PRIVATE_IP=$(hostname -I | awk '{print $1}')
PUBLIC_IP=<NEW_STATIC_IP>
mkdir -p /var/log/turnserver && chown turnserver:turnserver /var/log/turnserver
cat > /etc/turnserver.conf <<EOF
listening-port=3478
tls-listening-port=5349
listening-ip=$PRIVATE_IP
relay-ip=$PRIVATE_IP
external-ip=$PUBLIC_IP/$PRIVATE_IP
min-port=49160
max-port=49200
realm=vigilx.duckdns.org
server-name=vigilx.duckdns.org
use-auth-secret
static-auth-secret=$TURN_SECRET
cert=/etc/turnserver/certs/fullchain.pem
pkey=/etc/turnserver/certs/privkey.pem
no-tlsv1
no-tlsv1_1
denied-peer-ip=10.0.0.0-10.255.255.255
denied-peer-ip=172.16.0.0-172.31.255.255
denied-peer-ip=192.168.0.0-192.168.255.255
denied-peer-ip=127.0.0.0-127.255.255.255
denied-peer-ip=169.254.0.0-169.254.255.255
allowed-peer-ip=$PRIVATE_IP
no-multicast-peers
no-cli
fingerprint
log-file=/var/log/turnserver/turnserver.log
simple-log
EOF
chown root:turnserver /etc/turnserver.conf && chmod 640 /etc/turnserver.conf
systemctl enable coturn && systemctl restart coturn
```

If your private network is not inside `10.x`, `172.16-31.x` or `192.168.x` the `denied-peer-ip`
lines still protect you; the `allowed-peer-ip` line is what lets the relay talk to itself.

**Check:** `ss -lnup | grep 3478` and `ss -lntp | grep -E '3478|5349'` show coturn listening, and
`tail /var/log/turnserver/turnserver.log` has no errors. The real video test is in section 12.

---

## 9. The backend (running as a normal user)

The layout below is the same one staging uses (`deploy/staging/vigilx-staging.service`), which has
been running safely. Differences from today's production: the app is **not root**, and the settings
file lives outside the repo.

```
/opt/vigilx/repo      the code (git clone)
/opt/vigilx/venv      Python packages
/etc/vigilx/backend.env     settings + secrets (root-owned, group-readable by the app)
/var/vigilx-media     photos and clips
```

### 9.1 User, folders, code

```bash
useradd --system --home-dir /opt/vigilx --shell /usr/sbin/nologin vigilx
mkdir -p /opt/vigilx /etc/vigilx /var/vigilx-media
git clone https://github.com/Ibrah-N/anti_theft_app.git /opt/vigilx/repo
git -C /opt/vigilx/repo log --oneline -1            # note this commit
chown -R vigilx:vigilx /opt/vigilx /var/vigilx-media
chmod 750 /var/vigilx-media
chown root:vigilx /etc/vigilx && chmod 750 /etc/vigilx
```

### 9.2 Python packages (locked, so it installs exactly what CI tested)

```bash
runuser -u vigilx -- python3 -m venv /opt/vigilx/venv
systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 \
  runuser -u vigilx -- /opt/vigilx/venv/bin/pip install --require-hashes -r /opt/vigilx/repo/backend/requirements.txt
/opt/vigilx/venv/bin/pip check
```

`--require-hashes` refuses any package whose fingerprint does not match the lock file. The
`systemd-run` part caps memory so a big install cannot freeze the machine; on a 4 GiB machine you
can drop it. Takes a few minutes on ARM.

**Check:** `pip check` prints `No broken requirements found.`

### 9.3 Settings file

```bash
( umask 027
  cat > /etc/vigilx/backend.env <<EOF
ENVIRONMENT=production
DEBUG=False
APP_NAME=vigilX
DATABASE_URL=postgresql+psycopg2://smartguard:$DB_PASSWORD@127.0.0.1:5432/smartguard
SECRET_KEY=$SECRET_KEY
MQTT_HOST=127.0.0.1
MQTT_PORT=1883
MQTT_USERNAME=smartguard
MQTT_PASSWORD=$MQTT_PASSWORD
MQTT_CLIENT_ID=vigilx_backend
TURN_HOST=vigilx.duckdns.org
TURN_SECRET=$TURN_SECRET
MEDIA_ROOT=/var/vigilx-media
SENTRY_DSN=
EOF
)
chown root:vigilx /etc/vigilx/backend.env && chmod 640 /etc/vigilx/backend.env
grep -c '=$' /etc/vigilx/backend.env       # expected: 1 (only SENTRY_DSN is empty for now)
ls -l /etc/vigilx/backend.env              # -rw-r----- root vigilx
```

Add the **production** Sentry DSN with nano, never with a one-line command:
`nano /etc/vigilx/backend.env`, put it after `SENTRY_DSN=`, save, then `clear`. Check without
showing it: `grep '^SENTRY_DSN=' /etc/vigilx/backend.env | cut -c1-19` should show
`SENTRY_DSN=https://`.

`MQTT_PORT=1883` must be written explicitly: the code's default is 8883.

### 9.4 Firebase key

```bash
mv /root/move/firebase_credentials.json /opt/vigilx/repo/backend/
chown root:vigilx /opt/vigilx/repo/backend/firebase_credentials.json
chmod 640 /opt/vigilx/repo/backend/firebase_credentials.json
rmdir /root/move && rm -rf /root/vigilx-src       # temporary folders from sections 6 and 7
```

The app reads this file by a **relative** path, which is why the service's `WorkingDirectory` below
must be the `backend` folder.

### 9.5 Preflight, database tables, service

The preflight checks the real settings, database, Firebase key and media folder **without starting
the app**. Run it before every first start and every update.

```bash
cd /opt/vigilx/repo/backend
runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/python -m app.core.startup_checks
echo "preflight exit code: $?"
```

**Check:** `All startup checks passed` and `0`. If not, it prints the exact problems (no secrets).

Create the tables (a no-op if you restore a dump first in section 11):

```bash
runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/alembic upgrade head
```

The service file:

```bash
cat > /etc/systemd/system/vigilx.service <<'EOF'
[Unit]
Description=vigilX FastAPI Backend
After=network.target postgresql.service mosquitto.service

[Service]
User=vigilx
Group=vigilx
WorkingDirectory=/opt/vigilx/repo/backend
Environment=VIGILX_ENV_FILE=/etc/vigilx/backend.env
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/vigilx/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers
Restart=always
RestartSec=5

# Limits on what this process may touch
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/vigilx-media
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now vigilx
sleep 5
systemctl is-active vigilx
journalctl -u vigilx -n 30 --no-pager
curl -s localhost:8000/health; echo
```

**Check:** `active`; the log shows `Error tracking is on (environment=production)`, MQTT connected
and Firebase initialized, with no `Traceback`; health shows `"mqtt_connected":true` and
`"environment":"production"`.

> **Honest note:** this non-root layout is proven on staging, but staging never loads the Firebase
> key (push is switched off there). So the first time you see `Firebase Admin initialized` on the
> new production is also the first proof that the hardened service can read it. If it fails with a
> permission error, check `ls -l` on the key (`root:vigilx`, `640`). Do not loosen the other limits
> to fix it. If you want the old behaviour, change `User=` to `root` and remove the protection lines,
> as today's server does, and revisit later.

**Important:** at this point the new backend uses the **new** server's own Mosquitto, which has no
devices. It does not interfere with the old server, which has its own broker.

---

## 10. nginx (the public front door)

```bash
cat > /etc/nginx/sites-available/vigilx <<'EOF'
server {
    listen 80;
    server_name vigilx.duckdns.org;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name vigilx.duckdns.org;

    ssl_certificate     /etc/letsencrypt/live/vigilx.duckdns.org/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/vigilx.duckdns.org/privkey.pem;

    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    location /api/device/ {                 # camera event-clip segments
        proxy_pass http://127.0.0.1:8000;
        client_max_body_size 32m;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
        proxy_request_buffering off;
    }

    location /api/ {                        # app API, recordings up to 200 MB
        proxy_pass http://127.0.0.1:8000;
        client_max_body_size 210m;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    location /ws {                          # live WebSocket
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 86400;
    }

    location / {                            # /health, /docs, everything else
        proxy_pass http://127.0.0.1:8000;
    }
}
EOF
ln -sf /etc/nginx/sites-available/vigilx /etc/nginx/sites-enabled/vigilx
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
```

Two things to remember: `proxy_pass` has **no trailing slash** (a slash would strip `/api` and make
every route return 404), and the `/ws` block repeats the `proxy_set_header` lines because a block
that sets any header of its own does not inherit the ones above it.

**Check:** `nginx -t` says `syntax is ok`.

---

## 11. Test the new server before anyone uses it

Your laptop still resolves the domain to the OLD server, so tell `curl` to go to the new one:

```bash
NEW=<NEW_STATIC_IP>
curl -s --resolve vigilx.duckdns.org:443:$NEW https://vigilx.duckdns.org/health; echo
curl -sI --resolve vigilx.duckdns.org:80:$NEW  http://vigilx.duckdns.org | head -3
```

**Check:** the first prints `{"status":"online",...,"mqtt_connected":true,...}` with
`"environment":"production"`; the second shows `301`.

### Practice restore with a copy of the real data (does not touch the old server's data)

On the **old** server:

```bash
( umask 077
  mkdir -p /root/backups && cd /root/backups
  sudo -u postgres pg_dump -Fc smartguard > smartguard-move-test.dump
  tar czf media-move-test.tgz /var/vigilx-media
  chown ubuntu *.dump *.tgz )
```

Copy both files to the new server (through your Mac, as in section 3). On the **new** server:

```bash
systemctl stop vigilx
sudo -u postgres dropdb smartguard
sudo -u postgres createdb -O smartguard smartguard
sudo -u postgres pg_restore -d smartguard --no-owner --role=smartguard /tmp/smartguard-move-test.dump
runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/alembic upgrade head
tar xzf /tmp/media-move-test.tgz -C /
chown -R vigilx:vigilx /var/vigilx-media
systemctl start vigilx
sudo -u postgres psql smartguard -c "select count(*) as users from users;"
```

**Check:** the user count equals the old server's. Run the same count on the old one to compare:
`sudo -u postgres psql smartguard -c "select count(*) from users;"`. Also check
`alembic current` shows `a3c91e7d5b42 (head)`.

If the dump came from a newer or older schema than the code, `alembic upgrade head` brings it up to
date. Never restore a dump into a database that the old app is still writing to.

### Run the smoke test and the real test

From your Mac (inside `backend/` with your venv):

```bash
python scripts/smoke_test.py https://vigilx.duckdns.org --expect-env production
```

The smoke test is **read-only against production** (it creates no accounts) and refuses to run if
`/health` says another environment. Note it goes to whichever server the domain points to today, so
it tests the **old** one until cutover. To test the new one before cutover, temporarily add a line
to your Mac's `/etc/hosts`: `<NEW_STATIC_IP> vigilx.duckdns.org` (remove it afterwards), then run
it. Then test the TURN relay with the Trickle ICE page (`docs/server-setup.md` section 14, test 4)
using a generated login, expecting a `relay` candidate at the **new** IP.

**Checklist, all must pass:** health OK, smoke test passes, TURN relay candidate at the new IP,
and MQTT over TLS connects (`mosquitto_sub -d -h vigilx.duckdns.org -p 8883 --cafile /etc/ssl/cert.pem -u smartguard -P '<MQTT_PASSWORD>' -t 'sg/#' -v` on the Mac, with the hosts line in place; expect `CONNACK (0)`).
Phones cannot use a hosts line, so the real app test is step 8 of the cutover.

---

## 12. Cutover day (a quiet hour, 20 to 30 minutes)

Announce a short maintenance window. Have both servers open in two terminals, labelled OLD and NEW.
Take a provider snapshot of the old server first.

1. **OLD:** `systemctl stop vigilx` (the app stops accepting changes; devices keep buffering or
   retrying).
2. **OLD:** final backup:
   ```bash
   ( umask 077; cd /root/backups
     sudo -u postgres pg_dump -Fc smartguard > smartguard-final.dump
     tar czf media-final.tgz /var/vigilx-media
     chown ubuntu *.dump *.tgz )
   ```
3. Copy both files to **NEW**, and restore them exactly like the practice restore in section 11.
   Check the user count again and `systemctl is-active vigilx`.
4. **OLD:** stop the other public services so every device is forced to reconnect to the new
   address: `systemctl stop mosquitto coturn nginx`. Also stop its DuckDNS cron job
   (`crontab -e`, put `#` before the line), otherwise it moves the name **back** to the old IP
   within 5 minutes.
5. **NEW:** point the name here and keep it here:
   ```bash
   /root/duckdns/duck.sh && cat /root/duckdns/duck.log        # must print OK
   (crontab -l 2>/dev/null; echo "*/5 * * * * /root/duckdns/duck.sh >/dev/null 2>&1") | crontab -
   ```
6. Check the name moved (DuckDNS answers within about a minute):
   `dig +short vigilx.duckdns.org @1.1.1.1` must print the **new** IP. Remove the `/etc/hosts` line
   on your Mac if you added one.
7. **NEW:** `curl -s https://vigilx.duckdns.org/health`, run the smoke test, and run
   `certbot renew --dry-run` (expect "all simulated renewals succeeded").
8. On your phone, force-close the app, reopen it, log in, open a vehicle, start a live stream on
   mobile data (this proves TURN). Watch the new server: `journalctl -u vigilx -f` shows your
   device and requests arriving.
9. Within a few minutes the real ESP32 devices reconnect. Confirm with
   `mosquitto_sub`, or look for their messages in `journalctl -u vigilx -f`.
10. Send the Sentry test error and confirm it arrives tagged `production`:
    `cd /opt/vigilx/repo/backend && runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/python -m app.core.error_tracking`

### If something goes wrong: undo (takes about 5 minutes)

Because we only **stopped** services on the old server, going back is quick:

```bash
# NEW: stop the new one and stop it grabbing the name
crontab -e                      # put # before the duck.sh line
systemctl stop vigilx

# OLD:
crontab -e                      # remove the # before duck.sh
/root/duckdns/duck.sh && cat /root/duckdns/duck.log
systemctl start nginx mosquitto coturn vigilx
curl -s https://vigilx.duckdns.org/health
```

Note: any data written on the new server between steps 5 and the undo is not on the old one. This
is why cutover day is a quiet hour and why the check in step 8 comes right after it.

---

## 13. After cutover

**First hour:** watch `journalctl -u vigilx -f`, `free -h`, and the Sentry `vigilx-production`
project for new issues.

**First week:** keep the old server **stopped but not deleted** (take a snapshot, then stop it from
the provider console to stop the billing for compute). If nothing needed it, delete it and the
snapshots after one to two weeks of normal running.

**Immediately:**

- Delete the temporary transfer files (section 3, step 3), including the `move-letsencrypt.tgz` and the dump files in `/tmp` on both servers and on your Mac.
- Run a backup (below) and copy it **off** the server.
- Turn on the provider's automatic daily disk snapshots, if available.
- Update `docs/server-setup.md`: new provider, IP, size, the `vigilx` user, `/opt/vigilx` paths, and
  the **Deploy new code** block (below), in a normal docs PR.

**Backups** (daily; the dump is small, but copy it off the machine, since a backup on the same disk
dies with the disk):

```bash
cat > /usr/local/bin/vigilx-backup.sh <<'EOF'
#!/bin/bash
set -euo pipefail
umask 077
D=/var/backups/vigilx
mkdir -p "$D"
sudo -u postgres pg_dump -Fc smartguard > "$D/smartguard-$(date +%F).dump"
find "$D" -name 'smartguard-*.dump' -mtime +14 -delete
EOF
chmod 700 /usr/local/bin/vigilx-backup.sh
echo '30 3 * * * root /usr/local/bin/vigilx-backup.sh' > /etc/cron.d/vigilx-backup   # every night at 03:30
/usr/local/bin/vigilx-backup.sh && ls -l /var/backups/vigilx
```

A dump of the database
holds user data: keep copies private. Test a restore (section 11) at least once a quarter; a backup
you have never restored is only a hope.

**Deploy new code on this server** (replaces the old `git pull` block). Always pull the same commit
that staging has already run:

```bash
cd /opt/vigilx/repo
git fetch --tags --prune origin && git checkout --detach origin/main      # or a tag/commit staging ran
cd backend
systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 \
  runuser -u vigilx -- /opt/vigilx/venv/bin/pip install --require-hashes -r requirements.txt
runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/python -m app.core.startup_checks
runuser -u vigilx -- env VIGILX_ENV_FILE=/etc/vigilx/backend.env /opt/vigilx/venv/bin/alembic upgrade head
systemctl restart vigilx && sleep 5 && journalctl -u vigilx -n 30 --no-pager
curl -s https://vigilx.duckdns.org/health; echo
```

Run the preflight **before** the restart: if it fails, the old version is still serving customers.
The git folder is owned by `vigilx`, so if git complains about "dubious ownership", run the git
commands through `runuser -u vigilx --`.

**Staging on the new server:** build it by `docs/STAGING.md`, adjusting the paths and using the
**same** machine rules (own user, own database, own broker, memory limits). On a 4 GiB machine the
memory limits there can be relaxed. Staging must never share a secret with production.

---

## 14. Final checklist (print it)

Before cutover:
- [ ] New machine size and static IP chosen; firewall has only the ports in section 4
- [ ] Secrets moved with scp through your Mac; temporary copies deleted at the end of section 13
- [ ] Certificate copied; `certbot certificates` OK
- [ ] Postgres, Mosquitto, coturn running; Postgres on `127.0.0.1` only
- [ ] `/etc/vigilx/backend.env` is `640 root:vigilx`; one empty value only (or none, once the DSN is in)
- [ ] Preflight says `All startup checks passed`
- [ ] Service `active`; `Firebase Admin initialized`; health `mqtt_connected:true`, `environment:production`
- [ ] Practice restore done; user counts match; `alembic current` is `a3c91e7d5b42 (head)`
- [ ] Smoke test passes; TURN relay candidate at the new IP

Cutover:
- [ ] Snapshot of the old server; final dump + media copied and restored
- [ ] Old DuckDNS cron disabled; new one enabled; `dig` shows the new IP
- [ ] `certbot renew --dry-run` succeeds; phone login + live video on mobile data work
- [ ] Devices reconnect; Sentry test error arrives tagged `production`

After:
- [ ] Backup script runs; one copy stored **off** the server
- [ ] Docs updated; old server kept stopped for 1 to 2 weeks, then deleted

---

## 15. Things that commonly go wrong

| Symptom | Likely cause and fix |
|---|---|
| Preflight prints a list of problems | Read it: it names the exact setting, file or permission. Nothing was started. |
| `Permission denied` on the Firebase file or `.env` | Owner/mode wrong. Expected `root:vigilx` and `640`. |
| `/health` shows `mqtt_connected:false` | `MQTT_PASSWORD` differs from the one in `/etc/mosquitto/passwd`, or `MQTT_PORT` is not `1883`. |
| App logs in but everyone was logged out | `SECRET_KEY` is not the old one. |
| Devices do not come back after cutover | Old Mosquitto still running (stop it), or the DuckDNS cron on the old server moved the name back. Check `dig`. |
| Video works on Wi-Fi but not on mobile data | TURN: wrong `external-ip` / private IP lines, UDP 49160 to 49200 closed in the provider firewall, or the TURN secret differs. See the log `/var/log/turnserver/turnserver.log`. |
| `certbot renew --dry-run` fails on port 80 | The pre/post nginx hooks are missing, or port 80 is closed in the firewall. |
| All `/api/*` routes return 404 | A trailing slash after `proxy_pass http://127.0.0.1:8000`. |
| Two copies of the backend fight (MQTT disconnect loops) | A second process uses the same `MQTT_CLIENT_ID`. Never run `--workers 2`, and stop the old backend after cutover. |
| `pip` says a hash does not match | Do not bypass it. The lock file and the package disagree; re-run the lock (`backend/scripts/lock.sh`) on your Mac and open a PR. |
