#!/usr/bin/env bash
# Makes what deploy/compose.yaml needs: deploy/.env with random passwords, and the files
# in deploy/secrets/. It never writes over a file that exists, so it can be run again,
# also to give files you put there yourself the right permissions.
#
#   bash deploy/setup.sh --host <name> [--eval-ca] [--monitoring]
#
#   --eval-ca     make a private certificate authority and a certificate for <name>,
#                 for trying the stack out. Without it, put your own certificate in
#                 deploy/secrets/tls/: server.crt, server.key and ca.crt.
#   --monitoring  the passwords of Prometheus and Grafana (needs htpasswd)
set -euo pipefail

host=""
eval_ca=0
monitoring=0
usage() {
  echo "usage: bash deploy/setup.sh --host <name> [--eval-ca] [--monitoring]" >&2
  exit 2
}
fail() {
  echo "setup: $*" >&2
  exit 1
}
while [ $# -gt 0 ]; do
  case "$1" in
    --host) [ $# -ge 2 ] || usage; host="$2"; shift 2 ;;
    --eval-ca) eval_ca=1; shift ;;
    --monitoring) monitoring=1; shift ;;
    *) usage ;;
  esac
done

command -v openssl >/dev/null || fail "openssl is not installed"
# Git Bash on Windows would turn "/CN=..." into a path.
export MSYS2_ARG_CONV_EXCL='/CN='
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077

if [ -f .env ]; then
  saved=$(sed -n 's/^BROWSERFLEET_HOST=//p' .env | tr -d '\r' | tail -n 1)
  [ -z "$host" ] || [ "$host" = "$saved" ] ||
    fail "deploy/.env already names the host '$saved'; change it there if you mean to"
  host="$saved"
fi
[ -n "$host" ] || usage
# A name, not an address: it is in the certificate and in every signed link.
[[ "$host" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$ ]] ||
  fail "--host must be a host name in lower case"
[[ "$host" =~ [a-z] ]] || fail "--host must be a name, not an IP address"
case "$host" in
  localhost | proxy | api | dashboard | minio | postgres | rabbitmq | metrics | prometheus | grafana)
    fail "'$host' means something else inside the containers; use another name" ;;
esac

# The containers read the secrets through this group. Run as root, it is the group of
# the server image, so that no container is put into root's group.
if [ "$(id -u)" -eq 0 ]; then gid=10001; else gid=$(id -g); fi
if [ -f .env ]; then
  saved=$(sed -n 's/^BROWSERFLEET_SECRETS_GID=//p' .env | tr -d '\r' | tail -n 1)
  [ -z "$saved" ] || gid="$saved"
fi

# give <mode> <path>: if it exists, to the group with that mode.
give() {
  [ -e "$2" ] || return 0
  chgrp "$gid" "$2"
  chmod "$1" "$2"
}

mkdir -p secrets/tls secrets/ca secrets/api secrets/metrics secrets/monitoring
give 750 secrets
give 750 secrets/tls
# The admin CLI writes the key file of saved logins here.
give 770 secrets/api
give 750 secrets/metrics
give 750 secrets/monitoring
chmod 700 secrets/ca

if [ ! -f .env ]; then
  postgres_password=$(openssl rand -hex 24)
  rabbitmq_password=$(openssl rand -hex 24)
  minio_password=$(openssl rand -hex 24)
  {
    echo "# Made by deploy/setup.sh. deploy/.env.example describes these and the rest."
    echo "BROWSERFLEET_HOST=$host"
    echo "BROWSERFLEET_DASHBOARD_URL=https://$host"
    echo "POSTGRES_PASSWORD=$postgres_password"
    echo "RABBITMQ_PASSWORD=$rabbitmq_password"
    echo "MINIO_ROOT_PASSWORD=$minio_password"
    echo "BROWSERFLEET_SECRETS_GID=$gid"
  } > .env
  echo "made deploy/.env"
fi
chmod 600 .env

if [ ! -f secrets/metrics/token ]; then
  token=$(openssl rand -hex 32)
  printf '%s' "$token" > secrets/metrics/token
fi
if [ ! -f secrets/metrics/cert.pem ] && [ ! -f secrets/metrics/key.pem ]; then
  # The exporter's own: it is only reached as "metrics", inside the stack.
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=metrics" \
    -addext "subjectAltName=DNS:metrics" \
    -keyout secrets/metrics/key.pem -out secrets/metrics/cert.pem 2>/dev/null
fi
give 640 secrets/metrics/token
give 644 secrets/metrics/cert.pem
give 640 secrets/metrics/key.pem

tls=secrets/tls
if [ "$eval_ca" -eq 1 ] && [ ! -f "$tls/server.crt" ] && [ ! -f "$tls/server.key" ]; then
  if [ ! -f secrets/ca/ca.key ]; then
    [ ! -f "$tls/ca.crt" ] || fail "$tls/ca.crt exists without secrets/ca/ca.key; move it away first"
    openssl req -x509 -newkey rsa:3072 -nodes -days 825 \
      -subj "/CN=BrowserFleet evaluation CA" \
      -addext "basicConstraints=critical,CA:TRUE" \
      -addext "keyUsage=critical,keyCertSign,cRLSign" \
      -keyout secrets/ca/ca.key -out "$tls/ca.crt" 2>/dev/null
  fi
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  printf '%s\n' \
    "basicConstraints=critical,CA:FALSE" \
    "keyUsage=critical,digitalSignature,keyEncipherment" \
    "extendedKeyUsage=serverAuth" \
    "subjectKeyIdentifier=hash" \
    "authorityKeyIdentifier=keyid" \
    "subjectAltName=DNS:$host" > "$work/extensions"
  openssl req -new -newkey rsa:2048 -nodes -subj "/CN=BrowserFleet server" \
    -keyout "$tls/server.key" -out "$work/request" 2>/dev/null
  openssl x509 -req -in "$work/request" -days 397 \
    -CA "$tls/ca.crt" -CAkey secrets/ca/ca.key -set_serial "0x$(openssl rand -hex 16)" \
    -extfile "$work/extensions" -out "$tls/server.crt" 2>/dev/null
  echo "made an evaluation CA and a certificate for $host (397 days)"
fi
give 644 "$tls/ca.crt"
give 644 "$tls/server.crt"
give 640 "$tls/server.key"
give 640 secrets/api/oidc-client-secret

if [ "$monitoring" -eq 1 ]; then
  folder=secrets/monitoring
  for name in prometheus-password grafana-password; do
    if [ ! -f "$folder/$name" ]; then
      password=$(openssl rand -hex 24)
      printf '%s' "$password" > "$folder/$name"
    fi
  done
  if [ ! -f "$folder/prometheus-password-hash" ]; then
    command -v htpasswd >/dev/null ||
      fail "htpasswd is not installed (Debian and Ubuntu: apt-get install apache2-utils); run again"
    hash=$(htpasswd -niBC 10 admin < "$folder/prometheus-password" | head -n 1)
    printf '%s' "${hash#admin:}" > "$folder/prometheus-password-hash"
  fi
fi
for name in prometheus-password grafana-password prometheus-password-hash; do
  give 640 "secrets/monitoring/$name"
done

missing=""
for name in server.crt server.key ca.crt; do
  [ -f "$tls/$name" ] || missing="$missing $name"
done
if [ -n "$missing" ]; then
  echo "Still needed in deploy/secrets/tls/:$missing"
  echo "server.crt: the certificate for $host with its chain; server.key: its key, without a"
  echo "password; ca.crt: the authority that signed it. Then run this again. Or use --eval-ca."
else
  echo "ready. Next: docker compose -f deploy/compose.yaml up -d --wait"
fi
