#!/bin/sh
# Create (or update) one RDP connection in a Guacamole PostgreSQL database and let one user open it, for a
# Guacamole that gets the user name from an authenticating proxy (header authentication).
#
# Runs where `psql` is: as a script in /docker-entrypoint-initdb.d of the postgres image, ordered after the
# Guacamole schema files, or by hand with the usual PG* variables. It can be run again: it updates the
# connection it made. An account that still has the password Guacamole's schema ships with
# (guacadmin/guacadmin) gets a random one, so database login with that password stops working.
#
# Settings are MALRUNAR_GUAC_SEED_* variables (README.md); a missing or invalid one ends with status 78.
# The body is a subshell, so that `set -eu` stays here if the script is sourced.
(
    set -eu

    die() { echo "seed-connection: configuration error: $*" >&2; exit 78; }
    required() {
        eval "value=\${MALRUNAR_GUAC_SEED_$1:-}"
        [ -n "$value" ] || die "MALRUNAR_GUAC_SEED_$1 is required but not set"
    }
    required USER
    required RDP_HOST
    required RDP_USER
    required RDP_PASSWORD_FILE
    [ -r "$MALRUNAR_GUAC_SEED_RDP_PASSWORD_FILE" ] || die 'MALRUNAR_GUAC_SEED_RDP_PASSWORD_FILE cannot be read'

    port="${MALRUNAR_GUAC_SEED_RDP_PORT:-3389}"
    case "$port" in *[!0-9]*) die 'MALRUNAR_GUAC_SEED_RDP_PORT must be a number' ;; esac
    ignore_cert="${MALRUNAR_GUAC_SEED_IGNORE_CERT:-false}"
    case "$ignore_cert" in true | false) ;; *) die 'MALRUNAR_GUAC_SEED_IGNORE_CERT must be true or false' ;; esac

    # The postgres image names the database in POSTGRES_USER / POSTGRES_DB; elsewhere psql reads PG*.
    [ -z "${POSTGRES_USER:-}" ] || export PGUSER="${PGUSER:-$POSTGRES_USER}"
    [ -z "${POSTGRES_DB:-}" ] || export PGDATABASE="${PGDATABASE:-$POSTGRES_DB}"

    export MALRUNAR_GUAC_SEED_RDP_PASSWORD_FILE
    # The password is read by psql itself, so it is never a command line argument.
    psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 \
        --set seed_user="$MALRUNAR_GUAC_SEED_USER" \
        --set connection_name="${MALRUNAR_GUAC_SEED_CONNECTION_NAME:-Desktop}" \
        --set rdp_host="$MALRUNAR_GUAC_SEED_RDP_HOST" \
        --set rdp_port="$port" \
        --set rdp_user="$MALRUNAR_GUAC_SEED_RDP_USER" \
        --set security="${MALRUNAR_GUAC_SEED_SECURITY:-any}" \
        --set ignore_cert="$ignore_cert" \
        --set resize_method="${MALRUNAR_GUAC_SEED_RESIZE_METHOD:-reconnect}" \
        --set color_depth="${MALRUNAR_GUAC_SEED_COLOR_DEPTH:-24}" <<'SQL'
\set rdp_password `cat "$MALRUNAR_GUAC_SEED_RDP_PASSWORD_FILE"`
BEGIN;

-- Take over the schema's administrator when the user does not exist yet; otherwise create a plain user.
UPDATE guacamole_entity SET name = :'seed_user'
WHERE type = 'USER' AND name = 'guacadmin'
  AND NOT EXISTS (SELECT 1 FROM guacamole_entity WHERE type = 'USER' AND name = :'seed_user');

INSERT INTO guacamole_entity (name, type)
SELECT :'seed_user', 'USER'
WHERE NOT EXISTS (SELECT 1 FROM guacamole_entity WHERE type = 'USER' AND name = :'seed_user');

INSERT INTO guacamole_user (entity_id, password_hash, password_salt, password_date)
SELECT entity_id,
       sha256(convert_to(gen_random_uuid()::text, 'UTF8')),
       sha256(convert_to(gen_random_uuid()::text, 'UTF8')),
       CURRENT_TIMESTAMP
FROM guacamole_entity AS entity
WHERE type = 'USER' AND name = :'seed_user'
  AND NOT EXISTS (SELECT 1 FROM guacamole_user AS account WHERE account.entity_id = entity.entity_id);

-- Guacamole hashes SHA-256(password + upper-case hex of the salt).
UPDATE guacamole_user AS account
SET password_hash = sha256(convert_to(gen_random_uuid()::text, 'UTF8')),
    password_salt = sha256(convert_to(gen_random_uuid()::text, 'UTF8')),
    password_date = CURRENT_TIMESTAMP
FROM guacamole_entity AS entity
WHERE account.entity_id = entity.entity_id
  AND entity.type = 'USER' AND entity.name IN (:'seed_user', 'guacadmin')
  AND account.password_hash
      = sha256(convert_to('guacadmin' || upper(encode(coalesce(account.password_salt, ''::bytea), 'hex')), 'UTF8'));

INSERT INTO guacamole_connection (connection_name, protocol)
SELECT :'connection_name', 'rdp'
WHERE NOT EXISTS (SELECT 1 FROM guacamole_connection
                  WHERE connection_name = :'connection_name' AND parent_id IS NULL);

INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
SELECT connection_id, parameter_name, parameter_value
FROM guacamole_connection
CROSS JOIN (VALUES
    ('hostname', :'rdp_host'),
    ('port', :'rdp_port'),
    ('username', :'rdp_user'),
    ('password', :'rdp_password'),
    ('security', :'security'),
    ('ignore-cert', :'ignore_cert'),
    ('resize-method', :'resize_method'),
    ('color-depth', :'color_depth')
) AS parameters (parameter_name, parameter_value)
WHERE connection_name = :'connection_name' AND parent_id IS NULL
ON CONFLICT (connection_id, parameter_name) DO UPDATE SET parameter_value = EXCLUDED.parameter_value;

INSERT INTO guacamole_connection_permission (entity_id, connection_id, permission)
SELECT entity.entity_id, connection.connection_id, 'READ'
FROM guacamole_entity AS entity
CROSS JOIN guacamole_connection AS connection
WHERE entity.type = 'USER' AND entity.name = :'seed_user'
  AND connection.connection_name = :'connection_name' AND connection.parent_id IS NULL
ON CONFLICT DO NOTHING;

COMMIT;
SQL
)
