#!/usr/bin/env bash
# seed-connection.sh (taken out of the image) against PostgreSQL with the schema of the upstream Guacamole
# image: a first initialisation through /docker-entrypoint-initdb.d, a second run by hand, and the
# configuration errors. Every container is bounded. Usage: test/seed.sh <guacamole-tunnel image-ref>
set -euo pipefail
image="${1:?usage: seed.sh <image-ref>}"
postgres_image='postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325'
guacamole_image='guacamole/guacamole:1.6.0@sha256:f344085e618bb05e22b964b0208dbd06d3468275bac70206f93805245e067b40'
fail() { echo "guacamole-tunnel seed test failed: $*" >&2; exit 1; }

work="$(mktemp -d)"
db="" cid=""
cleanup() {
    [ -z "$db" ] || docker rm -f "$db" >/dev/null 2>&1 || true
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
mkdir "$work/initdb"
chmod 755 "$work" "$work/initdb"

timeout -k 10 300 docker run --rm "$guacamole_image" /opt/guacamole/bin/initdb.sh --postgresql > "$work/initdb/001-schema.sql"
cid="$(docker create "$image")"
docker cp "$cid:/opt/malrunar/guacamole-tunnel/seed-connection.sh" "$work/initdb/900-seed-connection.sh"
docker rm "$cid" >/dev/null; cid=""
test -x "$work/initdb/900-seed-connection.sh" || fail 'seed-connection.sh is not executable in the image'
printf 'pa ss'\''word$1\n' > "$work/rdp-password"
chmod 644 "$work/initdb/001-schema.sql" "$work/rdp-password"

db="$(docker run -d \
    -e POSTGRES_USER=guac -e POSTGRES_DB=guacdb -e POSTGRES_PASSWORD=test-only \
    -e MALRUNAR_GUAC_SEED_USER=viewer -e MALRUNAR_GUAC_SEED_RDP_HOST=desktop.example \
    -e MALRUNAR_GUAC_SEED_RDP_USER=desk -e MALRUNAR_GUAC_SEED_RDP_PASSWORD_FILE=/run/rdp-password \
    -v "$work/initdb:/docker-entrypoint-initdb.d:ro" -v "$work/rdp-password:/run/rdp-password:ro" \
    "$postgres_image")"
ready=0
for _ in $(seq 1 90); do
    # -h: the temporary server of the initialisation does not listen on TCP
    if docker exec "$db" pg_isready -h 127.0.0.1 -U guac -d guacdb >/dev/null 2>&1; then ready=1; break; fi
    docker inspect -f '{{.State.Running}}' "$db" | grep -q true || break
    sleep 1
done
[ "$ready" = 1 ] || { docker logs "$db" 2>&1 | tail -n 40; fail 'the database did not initialise'; }

q() { timeout -k 10 60 docker exec "$db" psql -U guac -d guacdb -At -c "$1"; }
default_password="password_hash = sha256(convert_to('guacadmin' || upper(encode(password_salt, 'hex')), 'UTF8'))"
users="SELECT string_agg(name, ',' ORDER BY name) FROM guacamole_entity WHERE type = 'USER'"
parameters="SELECT string_agg(parameter_name || '=' || parameter_value, ';' ORDER BY parameter_name COLLATE \"C\") FROM guacamole_connection_parameter"

echo '== first initialisation: the schema administrator becomes the user, without the default password'
test "$(q "$users")" = viewer || fail "users: $(q "$users")"
test "$(q "SELECT count(*) FROM guacamole_user WHERE $default_password")" = 0 || fail 'the default password still works'
test "$(q "SELECT count(*) FROM guacamole_system_permission")" -gt 0 || fail 'the administrator rights were lost'
test "$(q "$parameters")" = "color-depth=24;hostname=desktop.example;ignore-cert=false;password=pa ss'word\$1;port=3389;resize-method=reconnect;security=any;username=desk" \
    || fail "parameters: $(q "$parameters")"
test "$(q "SELECT count(*) FROM guacamole_connection_permission p JOIN guacamole_entity e USING (entity_id) WHERE e.name = 'viewer' AND p.permission = 'READ'")" = 1 \
    || fail 'no READ permission'

echo '== the check used above does recognise the default password of the upstream schema'
q "CREATE DATABASE pristine" >/dev/null
timeout -k 10 120 docker exec "$db" psql -q -U guac -d pristine -v ON_ERROR_STOP=1 -f /docker-entrypoint-initdb.d/001-schema.sql >/dev/null
test "$(timeout -k 10 60 docker exec "$db" psql -U guac -d pristine -At -c "SELECT count(*) FROM guacamole_user WHERE $default_password")" = 1 \
    || fail 'the upstream default password is not recognised'

echo '== run again: updated in place, nothing duplicated'
hash_before="$(q "SELECT encode(password_hash, 'hex') FROM guacamole_user")"
timeout -k 10 60 docker exec -e MALRUNAR_GUAC_SEED_RDP_PORT=3390 -e MALRUNAR_GUAC_SEED_IGNORE_CERT=true "$db" \
    /docker-entrypoint-initdb.d/900-seed-connection.sh
test "$(q "SELECT count(*) FROM guacamole_connection")" = 1 || fail 'a second connection was made'
test "$(q "SELECT count(*) FROM guacamole_connection_permission")" = 1 || fail 'a second permission was made'
q "$parameters" | grep -q 'ignore-cert=true;.*port=3390;' || fail "not updated: $(q "$parameters")"
test "$(q "SELECT encode(password_hash, 'hex') FROM guacamole_user")" = "$hash_before" || fail 'the password was changed again'

echo '== a second user is created as a plain user'
timeout -k 10 60 docker exec -e MALRUNAR_GUAC_SEED_USER=second "$db" /docker-entrypoint-initdb.d/900-seed-connection.sh
test "$(q "$users")" = second,viewer || fail "users: $(q "$users")"
test "$(q "SELECT count(*) FROM guacamole_system_permission p JOIN guacamole_entity e USING (entity_id) WHERE e.name = 'second'")" = 0 \
    || fail 'the second user got system permissions'

echo '== a missing setting is reported by name (exit status 78)'
for name in USER RDP_HOST RDP_USER RDP_PASSWORD_FILE; do
    status=0
    out="$(timeout -k 10 60 docker exec -e "MALRUNAR_GUAC_SEED_$name=" "$db" /docker-entrypoint-initdb.d/900-seed-connection.sh 2>&1)" || status=$?
    [ "$status" = 78 ] && grep -q "MALRUNAR_GUAC_SEED_$name" <<< "$out" || fail "without $name: exit $status: $out"
done

echo 'guacamole-tunnel seed test passed'
