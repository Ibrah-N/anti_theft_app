#!/usr/bin/env bash
# Deploy a git tag / branch / commit to the STAGING server.
#
#   sudo /opt/vigilx-staging/repo/deploy/deploy.sh v0.8.0
#
# What it does, in order (it stops at the first problem):
#   1. checks it is pointed at STAGING (never production)
#   2. fetches the code and switches to the requested version
#   3. installs the locked dependencies (hash-checked), with a memory cap so production is safe
#   4. checks the machine is ready (database, media folder)
#   5. migrates the staging database
#   6. restarts the staging service and waits for /health
#   7. runs the smoke test
# If step 3, 4, 5 or 6 fails, the previous version is put back automatically.
set -euo pipefail

ROOT="${STAGING_ROOT:-/opt/vigilx-staging}"
ENV_FILE="${STAGING_ENV_FILE:-/etc/vigilx-staging/backend.env}"
SERVICE="${STAGING_SERVICE:-vigilx-staging}"
RUN_AS="${STAGING_USER:-vigilx-stg}"
PORT="${STAGING_PORT:-8001}"
SMOKE_ARGS="${STAGING_SMOKE_ARGS---require-mqtt}"   # tests may set it to an empty string

REPO="$ROOT/repo"
BACKEND="$REPO/backend"
VENV="$ROOT/venv"
REF="${1:-}"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

# Run a command as the staging user (never as root) so code from git never runs with root rights.
as_user() { runuser -u "$RUN_AS" -- "$@"; }

# Run a command inside a memory-capped cgroup. A pip install on this 2 GiB machine can spike;
# if it overshoots, only pip is killed, not production.
guarded() {
  if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    systemd-run --quiet --scope -p MemoryMax=700M -p MemorySwapMax=0 -- runuser -u "$RUN_AS" -- "$@"
  else
    runuser -u "$RUN_AS" -- "$@"
  fi
}

in_backend() { ( cd "$BACKEND" && as_user env VIGILX_ENV_FILE="$ENV_FILE" PYTHONDONTWRITEBYTECODE=1 "$@" ); }

wait_healthy() {
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PORT/health" 2>/dev/null | grep -q '"environment":"staging"'; then
      return 0
    fi
    sleep 2
  done
  return 1
}

# ── 1. Safety checks: are we really about to touch STAGING? ──────────────────
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -n "$REF" ] || die "usage: deploy.sh <tag|branch|commit>"
[ -d "$REPO/.git" ] || die "no git checkout at $REPO"
[ -f "$ENV_FILE" ] || die "missing $ENV_FILE"
grep -q '^ENVIRONMENT=staging$' "$ENV_FILE" || die "$ENV_FILE does not say ENVIRONMENT=staging. Refusing."
DB_URL="$(grep '^DATABASE_URL=' "$ENV_FILE" | cut -d= -f2-)"
DB_NAME="${DB_URL##*/}"; DB_NAME="${DB_NAME%%\?*}"
[ "$DB_NAME" = "vigilx_staging" ] || die "DATABASE_URL points at database '$DB_NAME', not vigilx_staging. Refusing."

# ── 2. Get the code ──────────────────────────────────────────────────────────
PREV="$(as_user git -C "$REPO" rev-parse HEAD)"
say "Fetching code (currently on ${PREV:0:10})"
as_user git -C "$REPO" fetch --tags --prune --quiet origin
if as_user git -C "$REPO" rev-parse --verify --quiet "origin/$REF^{commit}" >/dev/null; then
  TARGET="origin/$REF"
elif as_user git -C "$REPO" rev-parse --verify --quiet "$REF^{commit}" >/dev/null; then
  TARGET="$REF"
else
  die "'$REF' is not a tag, branch or commit in the repository. Nothing was changed."
fi
as_user git -C "$REPO" checkout --detach --quiet "$TARGET"
NEW="$(as_user git -C "$REPO" rev-parse HEAD)"

rollback() {
  say "Putting the previous version back (${PREV:0:10})"
  as_user git -C "$REPO" checkout --detach --quiet "$PREV"
  systemctl restart "$SERVICE" || true
  if wait_healthy; then
    echo "Rolled back: staging is healthy again on ${PREV:0:10}."
  else
    echo "Rollback did not come up healthy either. Look at: journalctl -u $SERVICE -n 50" >&2
  fi
}

# ── 3. Dependencies ──────────────────────────────────────────────────────────
say "Installing locked dependencies"
guarded "$VENV/bin/pip" install --quiet --require-hashes -r "$BACKEND/requirements.txt" \
  || { rollback; die "dependency install failed"; }

# ── 4. Is the machine ready? ─────────────────────────────────────────────────
say "Startup checks"
in_backend "$VENV/bin/python" -m app.core.startup_checks || { rollback; die "startup checks failed"; }

# ── 5. Database ──────────────────────────────────────────────────────────────
say "Migrating the staging database"
in_backend "$VENV/bin/alembic" upgrade head || { rollback; die "migration failed"; }

# ── 6. Restart and wait ──────────────────────────────────────────────────────
say "Restarting $SERVICE"
systemctl restart "$SERVICE"
wait_healthy || { journalctl -u "$SERVICE" -n 30 --no-pager 2>/dev/null || true; rollback; die "service did not become healthy"; }

# ── 7. Smoke test ────────────────────────────────────────────────────────────
say "Smoke test"
# shellcheck disable=SC2086  # SMOKE_ARGS is deliberately split into words
if ! in_backend "$VENV/bin/python" scripts/smoke_test.py "http://127.0.0.1:$PORT" --expect-env staging $SMOKE_ARGS; then
  die "smoke test failed. Staging is left on ${NEW:0:10} so you can look at it.
       Logs: journalctl -u $SERVICE -n 100 --no-pager
       To go back: $0 ${PREV:0:10}"
fi

say "DONE: staging is running ${NEW:0:10} ($REF)"
in_backend "$VENV/bin/alembic" current 2>/dev/null | tail -1 || true