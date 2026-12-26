#!/usr/bin/env bash
# First-time setup: writes .env with random secrets, starts NetWatch, and creates
# the poller's key and an admin login. Safe to run again: it only adds what is missing.
set -euo pipefail
cd "$(dirname "$0")"

die() { echo "setup: $*" >&2; exit 1; }
ask() { [ -t 0 ] || return 0; read -r -p "$1" REPLY; }
random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }

get() { sed -n "s/^$1=//p" .env | tail -1 | tr -d "\r'"; }

# Replaces the line in place, or adds it. Quoted so compose takes the value literally.
put() {
  case $2 in *"'"*) die "$1 cannot contain a single quote; edit .env by hand" ;; esac
  KEY=$1 VALUE=$2 awk '
    BEGIN { line = ENVIRON["KEY"] "=" (ENVIRON["VALUE"] == "" ? "" : "\047" ENVIRON["VALUE"] "\047") }
    index($0, ENVIRON["KEY"] "=") == 1 { print line; found = 1; next }
    { print }
    END { if (!found) print line }' .env > .env.tmp
  # Not mv: that would drop the permissions set below.
  cat .env.tmp > .env && rm .env.tmp
}

docker compose version >/dev/null 2>&1 || die "Docker with the compose plugin is required"
docker info >/dev/null 2>&1 || die "Docker is not running, or you may not use it"

if [ ! -f .env ]; then
  (umask 077 && cp .env.example .env)
  put POSTGRES_PASSWORD "$(random_hex 24)"
  put JWT_SECRET "$(random_hex 32)"

  REPLY=
  ask "Run Nautobot as the source of truth? Needs about 2 GB more memory. [y/N] "
  if [[ $REPLY == [yY]* ]]; then
    put COMPOSE_PROFILES nautobot
    put NAUTOBOT_DB_PASSWORD "$(random_hex 24)"
    put NAUTOBOT_SECRET_KEY "$(random_hex 32)"
    put NAUTOBOT_SUPERUSER_PASSWORD "$(random_hex 12)"
    put NAUTOBOT_TOKEN "$(random_hex 20)"
    put NAUTOBOT_WEBHOOK_SECRET "$(random_hex 24)"
  else
    put NAUTOBOT_TOKEN ""
    put NAUTOBOT_WEBHOOK_SECRET ""
  fi

  REPLY=
  ask "Username NetWatch should log in to your switches with (Enter to set later): "
  put NETMIKO_USERNAME "$REPLY"
  if [ -n "$REPLY" ]; then
    read -r -s -p "Password: " REPLY && echo
    put NETMIKO_PASSWORD "$REPLY"
  else
    put NETMIKO_PASSWORD ""
  fi
  echo "Wrote .env with new random secrets."
elif [ -z "$(get JWT_SECRET)" ]; then
  put JWT_SECRET "$(random_hex 32)"
  echo "Added a JWT_SECRET to .env."
fi

echo "Building and starting NetWatch. The first time takes a few minutes."
docker compose up -d --build --wait db redis api worker || die \
  "NetWatch did not start; see: docker compose logs api
If this is a new .env with an old database, the database still has the old password."

if [ -z "$(get NETWATCH_API_KEY)" ]; then
  # A fresh name, because an earlier key may exist and cannot be shown again.
  key=$(docker compose exec -T api python -m app.create_api_key \
    "poller-$(random_hex 3)" "metrics:write sot:sync" | grep -o 'nwk_[A-Za-z0-9_-]*')
  put NETWATCH_API_KEY "$key"
  echo "Created the poller's API key."
fi
docker compose up -d

has_admin='from app.database import SessionLocal; from app.models.user import User
with SessionLocal() as db: print(db.query(User).filter_by(role="admin", is_active=True).count())'
if [ "$(docker compose exec -T api python -c "$has_admin")" = 0 ]; then
  if [ -t 0 ]; then
    while true; do
      ask "Username for the first admin [admin]: "
      docker compose exec api python -m app.create_user "${REPLY:-admin}" admin && break
    done
  else
    echo "Create an admin with: docker compose exec api python -m app.create_user admin admin"
  fi
fi

port=$(get API_PORT)
echo
echo "NetWatch is running at http://localhost:${port:-8000} (docs at /docs)."
echo "Open dashboard/index.html in a browser to watch it."
