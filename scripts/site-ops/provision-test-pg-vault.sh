#!/usr/bin/env bash
# #3905 Saha koordinasyon — TEST only. Creates what site-ops-service and its
# WhatsApp gateway need before their first start, and is safe to run again:
#
#   PostgreSQL : login role site_ops_app (no admin attributes) + database
#                site_ops owned by it. The service creates its own schema.
#   Vault      : kv/platform/site-ops-service
#                  db_username, db_password   database login
#                  waha_api_key               site-ops-service -> gateway API
#                  waha_hmac_key              gateway -> site-ops-service signature
#                  assist_token               site-ops-service -> AI bridge (kept as it
#                                             is; the bridge's installer creates it and
#                                             scripts/ops/vault-kv-patch-field.sh stores it)
#
# Run on the TEST host. Values are generated here and never printed; only key
# names and yes/no facts are.
#
#   provision-test-pg-vault.sh                 create or repair
#   provision-test-pg-vault.sh --rotate-keys   also replace the two gateway keys
#
# A re-run always sets a new database password (the role is single-purpose, so
# that is the repair for a lost or drifted one) and keeps the two gateway keys,
# because replacing them is only safe when both pods are restarted afterwards.
# After any run: wait for the ExternalSecret to refresh (or annotate it to
# force), then restart both Deployments.
set -euo pipefail

VAULT_INIT_FILE="${VAULT_INIT_FILE:-/srv/platform/secrets/backup-auth/vault-init-test.json}"
PG_CONTAINER="${PG_CONTAINER:-platform-pg-test}"
VAULT_CONTAINER="${VAULT_CONTAINER:-platform-vault-test}"
KV_PATH="kv/platform/site-ops-service"
ROTATE_KEYS=0
case "${1:-}" in
  "") ;;
  --rotate-keys) ROTATE_KEYS=1 ;;
  *) echo "usage: $0 [--rotate-keys]" >&2; exit 2 ;;
esac

[ -r "$VAULT_INIT_FILE" ] || { echo "FATAL: $VAULT_INIT_FILE is not readable" >&2; exit 1; }

vault_exec() {
  # Token goes in on stdin, never on a command line.
  python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["root_token"],end="")' "$VAULT_INIT_FILE" \
    | docker exec -i "$VAULT_CONTAINER" env VAULT_ADDR=http://127.0.0.1:8200 \
        sh -c 'VAULT_TOKEN=$(cat); export VAULT_TOKEN; '"$1"
}

existing_field() {
  vault_exec "vault kv get -field=$1 $KV_PATH 2>/dev/null" || true
}

DB_PASSWORD=$(openssl rand -hex 24)
API_KEY=$(existing_field waha_api_key)
HMAC_KEY=$(existing_field waha_hmac_key)
# Not ours to create: written once from the bridge's own file. It only has to
# survive this script's full rewrite of the secret, or the ExternalSecret
# (which requires it) stops syncing.
ASSIST_TOKEN=$(existing_field assist_token)
if [ -n "$ASSIST_TOKEN" ]; then echo "bridge secret: kept"; else echo "bridge secret: none stored"; fi
if [ "$ROTATE_KEYS" = 1 ] || [ -z "$API_KEY" ]; then API_KEY=$(openssl rand -hex 32); echo "gateway api key: new"; else echo "gateway api key: kept"; fi
if [ "$ROTATE_KEYS" = 1 ] || [ -z "$HMAC_KEY" ]; then HMAC_KEY=$(openssl rand -hex 32); echo "gateway hmac key: new"; else echo "gateway hmac key: kept"; fi

# --- PostgreSQL: role (password set from stdin-fed script, not argv) + database ---
docker exec -i "$PG_CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 >/dev/null <<SQL
DO \$\$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'site_ops_app') THEN
    IF EXISTS (
      SELECT FROM pg_roles
      WHERE rolname = 'site_ops_app'
        AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
      RAISE EXCEPTION 'site_ops_app carries an admin attribute';
    END IF;
    ALTER ROLE site_ops_app WITH LOGIN PASSWORD '${DB_PASSWORD}';
  ELSE
    CREATE ROLE site_ops_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
      NOREPLICATION NOBYPASSRLS PASSWORD '${DB_PASSWORD}';
  END IF;
END
\$\$;
SQL
ROLE_STATE=$(docker exec "$PG_CONTAINER" psql -U postgres -At -F '|' -c \
  "SELECT rolcanlogin,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname='site_ops_app'")
[ "$ROLE_STATE" = "t|f|f|f|f|f" ] || { echo "FATAL: site_ops_app is not login-only" >&2; exit 1; }
if ! docker exec "$PG_CONTAINER" psql -U postgres -tAc "SELECT 1 FROM pg_database WHERE datname='site_ops'" | grep -q 1; then
  docker exec "$PG_CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE site_ops OWNER site_ops_app" >/dev/null
fi
# Nobody but the owner connects to this database.
docker exec "$PG_CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "REVOKE ALL ON DATABASE site_ops FROM PUBLIC" >/dev/null
echo "PG: role site_ops_app (login only) + database site_ops OK"

# --- Vault: values travel on stdin as JSON, never as arguments ---
PAYLOAD=$(DB_PASSWORD="$DB_PASSWORD" API_KEY="$API_KEY" HMAC_KEY="$HMAC_KEY" ASSIST_TOKEN="$ASSIST_TOKEN" python3 -c '
import json, os
secret = {
    "db_username": "site_ops_app",
    "db_password": os.environ["DB_PASSWORD"],
    "waha_api_key": os.environ["API_KEY"],
    "waha_hmac_key": os.environ["HMAC_KEY"],
}
if os.environ["ASSIST_TOKEN"]:
    secret["assist_token"] = os.environ["ASSIST_TOKEN"]
print(json.dumps(secret))')
TOKEN=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["root_token"],end="")' "$VAULT_INIT_FILE")
printf '%s\n%s' "$TOKEN" "$PAYLOAD" | docker exec -i "$VAULT_CONTAINER" env VAULT_ADDR=http://127.0.0.1:8200 \
  sh -c 'IFS= read -r VAULT_TOKEN; export VAULT_TOKEN; vault kv put '"$KV_PATH"' - >/dev/null'
unset TOKEN PAYLOAD ASSIST_TOKEN
echo "VAULT: $KV_PATH written"

# --- Read-back: key names only ---
vault_exec "vault kv get -format=json $KV_PATH" \
  | python3 -c 'import json,sys; print("VAULT keys:", sorted(json.load(sys.stdin)["data"]["data"].keys()))'

# --- The stored login really works ---
RES=$(docker exec -e PGPASSWORD="$DB_PASSWORD" "$PG_CONTAINER" \
  psql -U site_ops_app -d site_ops -h 127.0.0.1 -tAc "SELECT current_user || '@' || current_database()")
echo "PG login test: $RES"
[ "$RES" = "site_ops_app@site_ops" ] || { echo "FATAL: login test failed" >&2; exit 1; }
