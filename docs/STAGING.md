# Staging server: first-time setup

Staging is a **practice copy** of vigilX that lives on the same server as production.
You deploy to it first, run the smoke test, and only then trust a change enough for production.

| | Production | Staging |
|---|---|---|
| URL | `vigilx.duckdns.org` | `vigilx-staging.duckdns.org` |
| Backend port | 8000 | 8001 (localhost only) |
| Database | `smartguard` | `vigilx_staging` (own user `vigilx_stg`) |
| Device HTTPS (step 1.8) | not used | 8444 operating certificate / 8445 birth certificate (nginx, `docs/DEVICE-API.md`) |
| MQTT broker | 1883 / 8883 (still the old shared-password design) | 1884 backend (this machine only) / 8894 devices with a certificate (own broker) |
| Runs as | root | `vigilx-stg` (no shell, limited memory) |
| Push notifications | on | **off** (`PUSH_ENABLED=False`) |
| Secrets | its own | **different** ones. Never reuse. |

**Golden rules while doing this:**
- Do it **after** the 0.8 pull request is merged to `main` (the files below come from the repo).
- Do it in a quiet hour. Step 8 stops production nginx for about 20 seconds.
- Paste **one block at a time** and check the result before the next block.
- Never paste a secret into chat or email. The blocks below write secrets to root-only files without printing them.
- Everything below runs as **root** on the server (`sudo -i` after you SSH in).
- Nothing here touches the production database `smartguard`, production's `.env`, or `vigilx.service`.

---

## 1. Take a snapshot (your safety net)

AWS Console -> EC2 -> Volumes -> select the server's volume -> Actions -> **Create snapshot**.
Description: `before staging setup`. Wait until it says *Completed*.

If anything goes badly wrong, you can restore from this.

## 2. DuckDNS name and AWS firewall

1. Log in at https://www.duckdns.org -> add the subdomain **vigilx-staging** -> set its IP to `16.178.147.129` -> *update ip*.
2. AWS Console -> EC2 -> Security Groups -> your server's group -> Inbound rules -> add **Custom TCP, port 8894, source 0.0.0.0/0** (staging's MQTT-over-TLS for boards with a certificate; the old port 8884 is no longer used since step 1.7).
3. On the server, make the existing DuckDNS cron job update both names:

```bash
cat /root/duckdns/duck.sh
```

Find the line starting with `domains=` (it says `domains=vigilx`). Change it to:

```bash
sed -i 's/^domains=vigilx$/domains=vigilx,vigilx-staging/' /root/duckdns/duck.sh
grep '^domains=' /root/duckdns/duck.sh
```

**Check** (DNS can take a minute):

```bash
getent hosts vigilx-staging.duckdns.org
```

It must print `16.178.147.129`. If it prints nothing, wait a minute and retry.

## 3. Create the staging user and folders

```bash
useradd --system --create-home --home-dir /opt/vigilx-staging --shell /usr/sbin/nologin vigilx-stg

mkdir -p /etc/vigilx-staging /var/vigilx-staging-media /var/lib/mosquitto-staging \
         /etc/mosquitto-staging/certs
chown root:vigilx-stg   /etc/vigilx-staging       && chmod 750 /etc/vigilx-staging
chown vigilx-stg:vigilx-stg /var/vigilx-staging-media
chown mosquitto:mosquitto   /var/lib/mosquitto-staging
chown root:mosquitto    /etc/mosquitto-staging /etc/mosquitto-staging/certs
chmod 750 /etc/mosquitto-staging /etc/mosquitto-staging/certs
```

**Check:**

```bash
id vigilx-stg && ls -ld /etc/vigilx-staging /var/vigilx-staging-media /var/lib/mosquitto-staging /etc/mosquitto-staging
```

## 4. Get the code and make the Python environment

```bash
apt-get install -y python3-venv
runuser -u vigilx-stg -- git clone https://github.com/Ibrah-N/anti_theft_app.git /opt/vigilx-staging/repo
runuser -u vigilx-stg -- python3 -m venv /opt/vigilx-staging/venv
```

**Check:**

```bash
ls /opt/vigilx-staging/repo/deploy/staging /opt/vigilx-staging/venv/bin/pip
```

You should see the six staging files and a `pip`. (The packages are installed later by `deploy.sh`.)

## 5. Generate staging's own secrets

These are **new random values**. They are written to a root-only file and not printed.

```bash
(
  umask 077    # only inside these brackets, so it doesn't affect later steps
  {
    echo "DB_PASSWORD=$(openssl rand -hex 32)"
    echo "SECRET_KEY=$(openssl rand -hex 32)"
    echo "MQTT_PASSWORD=$(openssl rand -hex 24)"
    echo "TURN_SECRET=$(openssl rand -hex 32)"
  } > /root/vigilx-staging-secrets.env
)
ls -l /root/vigilx-staging-secrets.env
```

**Check:** the file is `-rw-------` owned by root, and `wc -l /root/vigilx-staging-secrets.env` says `4`.

Now copy these four lines into your **password manager** (open the file with `nano`, copy, close with Ctrl+X). Do not paste them anywhere else.

## 6. Create the staging database

```bash
set -a; . /root/vigilx-staging-secrets.env; set +a
sudo -u postgres psql -v ON_ERROR_STOP=1 -v pw="$DB_PASSWORD" <<'SQL'
CREATE ROLE vigilx_stg LOGIN PASSWORD :'pw';
CREATE DATABASE vigilx_staging OWNER vigilx_stg;
REVOKE ALL ON DATABASE vigilx_staging FROM PUBLIC;
SQL
```

You should see `CREATE ROLE`, `CREATE DATABASE`, `REVOKE`.

**Check** (logs in as the new user over the network, the way the app will):

```bash
PGPASSWORD="$DB_PASSWORD" psql -h 127.0.0.1 -U vigilx_stg -d vigilx_staging -Atc "select current_user, current_database()"
```

It must print `vigilx_stg|vigilx_staging`.

## 7. Replace the certificate hook

The old hook restarted production's coturn and Mosquitto after **any** renewal. The new one only touches what belongs to the certificate that was renewed.

```bash
H=/etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh
cp -a "$H" /root/vigilx-certs.sh.backup
cp /opt/vigilx-staging/repo/deploy/staging/letsencrypt-deploy-hook.sh "$H"
chmod +x "$H"
bash -n "$H" && echo "hook syntax ok"
```

**Check:** it prints `hook syntax ok`. (To undo: `cp /root/vigilx-certs.sh.backup "$H"`.)

## 8. Get the staging certificate (brief production nginx stop)

Let's Encrypt must reach port 80, so nginx is stopped for the few seconds this takes, then started again by the `--post-hook`. Pick a quiet hour.

```bash
certbot certonly --standalone -d vigilx-staging.duckdns.org \
  --pre-hook "systemctl stop nginx" --post-hook "systemctl start nginx"
```

**Check immediately** that production is back:

```bash
systemctl is-active nginx && curl -s https://vigilx.duckdns.org/health
```

It must print `active` and the production health JSON. If nginx is not active: `systemctl start nginx`.

Now copy the new certificate to staging Mosquitto's folder (the same hook certbot will run on each renewal) and test renewal safely:

```bash
/etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh /etc/letsencrypt/live/vigilx-staging.duckdns.org
ls -l /etc/mosquitto-staging/certs
certbot renew --dry-run --cert-name vigilx-staging.duckdns.org
systemctl is-active nginx
```

**Check:** three `.pem` files (`chain`, `fullchain`, `privkey`) owned by `mosquitto`; the dry run ends with `Congratulations, all simulated renewals succeeded`; nginx still `active`.

## 9. Staging Mosquitto broker

> **Since steps 1.5 and 1.7** the broker config has two doors (the backend's and the certificate door; the old shared-password door on 8884 is gone) and needs more files than the commands below
> create (`passwd-backend`, `acl-backend`, `acl-devices`, `operating-trust.pem`) and the backend uses its
> own login `vigilx_backend`. The commands in this section build the broker as it was **before** 1.5 and are kept only as history.
> To set up or update the broker today, follow `docs/BROKER.md` section 5.

```bash
set -a; . /root/vigilx-staging-secrets.env; set +a
S=/opt/vigilx-staging/repo/deploy/staging

cp $S/mosquitto-staging.conf /etc/mosquitto-staging/mosquitto.conf
mosquitto_passwd -c -b /etc/mosquitto-staging/passwd smartguard_staging "$MQTT_PASSWORD"
chown mosquitto:mosquitto /etc/mosquitto-staging/passwd && chmod 600 /etc/mosquitto-staging/passwd

cp $S/mosquitto-staging.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now mosquitto-staging
sleep 2
systemctl is-active mosquitto-staging mosquitto
```

(The password is briefly visible in the process list while `mosquitto_passwd` runs. On a server only you log into, that is acceptable.)

**Check:** both say `active`, and the two brokers are separate:

```bash
ss -ltn | grep -E ':(1883|1884|8883|8884)\b'
```

You should see 1883, 1884, 8883 and 8884 all listening. Then prove staging's password works and production's does not:

```bash
mosquitto_pub -h 127.0.0.1 -p 1884 -u smartguard_staging -P "$MQTT_PASSWORD" -t test/staging -m hi && echo "staging login OK"
mosquitto_pub -h 127.0.0.1 -p 1884 -u smartguard_staging -P wrong -t test/staging -m hi 2>&1 | tail -1
```

The first prints `staging login OK`; the second must say the connection was refused / not authorised.

## 10. Staging backend settings file

```bash
set -a; . /root/vigilx-staging-secrets.env; set +a
sed -e "s|PUT_DB_PASSWORD_HERE|$DB_PASSWORD|" \
    -e "s|^SECRET_KEY=.*|SECRET_KEY=$SECRET_KEY|" \
    -e "s|^MQTT_PASSWORD=.*|MQTT_PASSWORD=$MQTT_PASSWORD|" \
    -e "s|^TURN_SECRET=.*|TURN_SECRET=$TURN_SECRET|" \
    /opt/vigilx-staging/repo/deploy/staging/staging.env.example > /etc/vigilx-staging/backend.env
chown root:vigilx-stg /etc/vigilx-staging/backend.env
chmod 640 /etc/vigilx-staging/backend.env
```

**Check** (shows the file with secrets hidden):

```bash
sed -E 's/(PASSWORD|SECRET|SECRET_KEY)=.*/\1=<hidden>/; s#(://[^:]+):[^@]+@#\1:<hidden>@#' /etc/vigilx-staging/backend.env | grep -v '^#' | grep -v '^$'
ls -l /etc/vigilx-staging/backend.env
```

You should see `ENVIRONMENT=staging`, `PUSH_ENABLED=False`, port `1884`, database `vigilx_staging`, and no empty values. The file must be `-rw-r-----  root vigilx-stg`.

## 11. Service and website

```bash
S=/opt/vigilx-staging/repo/deploy/staging
cp $S/vigilx-staging.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable vigilx-staging      # starts at boot; deploy.sh starts it now

cp $S/nginx-vigilx-staging.conf /etc/nginx/sites-available/vigilx-staging
ln -sf /etc/nginx/sites-available/vigilx-staging /etc/nginx/sites-enabled/vigilx-staging
nginx -t && systemctl reload nginx
```

**Check:** `nginx -t` says `syntax is ok` and `test is successful`. We use `reload` (not `restart`) so production sees no downtime. If `nginx -t` complains, **do not reload**; remove the link (`rm /etc/nginx/sites-enabled/vigilx-staging`) and send me the message.

## 12. First deploy

```bash
/opt/vigilx-staging/repo/deploy/deploy.sh main
```

It installs packages (a minute or two), runs the startup checks and migrations, starts staging, waits for `/health`, and runs the smoke test.

**Success looks like:** `ALL CHECKS PASSED` then `DONE: staging is running ...`.

**Check from outside the server (your Mac):**

```bash
curl -s https://vigilx-staging.duckdns.org/health
```

It must show `"environment":"staging"`. Also check production is unaffected:

```bash
curl -s https://vigilx.duckdns.org/health
```

...and `free -m` on the server (there should be some free memory and little swap).

## 13. Optional: let staging relay video (TURN)

Staging has its own `TURN_SECRET`, so credentials are issued (the smoke test checks this), but production's coturn does not know this secret yet, so a real relayed video call on staging would fail. To allow it, add the staging secret as a **second** `static-auth-secret` line:

```bash
cp -a /etc/turnserver.conf /root/turnserver.conf.backup
set -a; . /root/vigilx-staging-secrets.env; set +a
echo "static-auth-secret=$TURN_SECRET" >> /etc/turnserver.conf
systemctl restart coturn && sleep 2 && systemctl is-active coturn
```

I'm fairly (not 100%) sure coturn accepts several of these lines. **Verify both secrets** with the `turnutils_uclient -v -y ...` test from `docs/turn-server-setup.md`, once with production's credentials and once with staging's. If either fails, undo at once:

```bash
cp /root/turnserver.conf.backup /etc/turnserver.conf && systemctl restart coturn
```

You can skip this step. Staging then just cannot do real video relay.

---

## Everyday use

```bash
/opt/vigilx-staging/repo/deploy/deploy.sh <tag|branch|commit>   # deploy something
journalctl -u vigilx-staging -n 100 --no-pager                  # staging logs
systemctl status vigilx-staging mosquitto-staging               # are they running?
```

Staging's data is **disposable**. The smoke test creates users named `smoke-...@example.com`. To clear them:

```bash
sudo -u postgres psql -d vigilx_staging -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
CREATE TEMP TABLE smoke_users    AS SELECT id FROM users    WHERE email LIKE 'smoke-%@example.com';
CREATE TEMP TABLE smoke_vehicles AS SELECT id FROM vehicles WHERE owner_id IN (SELECT id FROM smoke_users);
DELETE FROM clip_uploads  WHERE vehicle_id IN (SELECT id FROM smoke_vehicles);
DELETE FROM camera_media  WHERE vehicle_id IN (SELECT id FROM smoke_vehicles);
DELETE FROM gps_readings  WHERE vehicle_id IN (SELECT id FROM smoke_vehicles);
DELETE FROM alerts        WHERE vehicle_id IN (SELECT id FROM smoke_vehicles);
DELETE FROM vehicles      WHERE id IN (SELECT id FROM smoke_vehicles);
DELETE FROM device_tokens WHERE user_id IN (SELECT id FROM smoke_users);
DELETE FROM users         WHERE id IN (SELECT id FROM smoke_users);
COMMIT;
SQL
```

(Children are deleted before parents because the database has no automatic cascade. The `BEGIN`/`COMMIT` makes it all-or-nothing. If you ever add a table that points at users or vehicles, add its line here.)

## If something goes wrong

| Symptom | Look here |
|---|---|
| `deploy.sh` says STOPPED | Read the line after `STOPPED:`. Most steps roll back by themselves. |
| Staging won't start | `journalctl -u vigilx-staging -n 50 --no-pager` (config errors are listed in plain words) |
| Staging eating memory | `systemctl status vigilx-staging` (limited to 450 MB; it is restarted if it goes over) |
| Production seems affected | `systemctl restart nginx` only if nginx is down. Otherwise stop staging first: `systemctl stop vigilx-staging mosquitto-staging` |

## Taking staging away completely

```bash
systemctl disable --now vigilx-staging mosquitto-staging
rm /etc/nginx/sites-enabled/vigilx-staging && nginx -t && systemctl reload nginx
sudo -u postgres psql -c "DROP DATABASE vigilx_staging;" -c "DROP ROLE vigilx_stg;"
```

(The users, folders and certificate can stay; they are harmless.)
