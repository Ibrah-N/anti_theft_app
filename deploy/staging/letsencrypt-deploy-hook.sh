#!/bin/bash
# /etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh   (REPLACES the production-only version)
#
# Certbot runs this after each successful renewal and sets RENEWED_LINEAGE to the certificate
# that was renewed. The old version ignored that and restarted production's coturn and
# Mosquitto no matter which certificate was renewed. This one only touches what belongs to the
# renewed certificate, so renewing staging's certificate never disturbs production.
#
# Run by hand to (re)copy a certificate:
#   /etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh                                  # production
#   /etc/letsencrypt/renewal-hooks/deploy/vigilx-certs.sh /etc/letsencrypt/live/vigilx-staging.duckdns.org
set -u

LINEAGE="${RENEWED_LINEAGE:-${1:-/etc/letsencrypt/live/vigilx.duckdns.org}}"

case "$LINEAGE" in
  /etc/letsencrypt/live/vigilx.duckdns.org)
    mkdir -p /etc/turnserver/certs /etc/mosquitto/certs
    cp "$LINEAGE/fullchain.pem" "$LINEAGE/privkey.pem" /etc/turnserver/certs/
    cp "$LINEAGE/fullchain.pem" "$LINEAGE/privkey.pem" "$LINEAGE/chain.pem" /etc/mosquitto/certs/
    chown turnserver:turnserver /etc/turnserver/certs/*.pem
    chown mosquitto:mosquitto /etc/mosquitto/certs/*.pem
    chmod 600 /etc/turnserver/certs/*.pem /etc/mosquitto/certs/*.pem
    systemctl restart coturn mosquitto 2>/dev/null || true
    ;;
  /etc/letsencrypt/live/vigilx-staging.duckdns.org)
    mkdir -p /etc/mosquitto-staging/certs
    cp "$LINEAGE/fullchain.pem" "$LINEAGE/privkey.pem" "$LINEAGE/chain.pem" /etc/mosquitto-staging/certs/
    chown mosquitto:mosquitto /etc/mosquitto-staging/certs/*.pem
    chmod 600 /etc/mosquitto-staging/certs/*.pem
    systemctl restart mosquitto-staging 2>/dev/null || true
    ;;
  *)
    echo "vigilx-certs.sh: unknown certificate $LINEAGE, nothing to do" >&2
    ;;
esac